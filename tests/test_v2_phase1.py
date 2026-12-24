"""
TutorOps Agent V2 Phase 1 全链路集成与并发测试套件：
1. 室 + 师 + 生 三维 PostgreSQL GiST ExcludeConstraint 并发防分身测试
2. 专业老师小班 1 分钱均摊尾差 rounding_variance 落库与独立 idempotency_records 幂等测试
3. 财务红线：已出账单/课酬单禁止静默篡改考勤，必须先 void 红冲释放明细后重算重出账
4. Google OR-Tools CP-SAT 批量排课接口 (POST /api/v1/schedules/optimize) 与套房里外间对齐打分测试
5. 5 标准槽位空教室查询 query_daily_classroom_availability 严格区分 match_mode="or" 与 "and"
6. 基础资料 CRUD、X-User-Role RBAC 越权拦截 (403) 与 audit_logs 审计日志验证
7. 真·多轮记忆 (agent_messages) + LangGraph interrupt()/Command(resume=...) + Async SSE 流式 + llm_call_logs 测试
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select, text

from app.agent.graph import (
    aresume_tutor_agent_approval,
    arun_tutor_agent,
    get_thread_conversation,
    stream_tutor_agent_sse,
)
from app.agent.tools import execute_tool
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import ClassroomConflictError, PersonConflictError
from app.main import app
from app.models.domain import (
    AgentActionDraft,
    AgentMessage,
    AuditLog,
    ClassSession,
    Classroom,
    ClassroomReservation,
    IdempotencyRecord,
    LLMCallLog,
    PersonReservation,
    SessionRecord,
    SettlementBill,
    Student,
    Teacher,
    TeacherPayout,
)
from app.services.disruption_service import generate_reschedule_options
from app.services.reservation_service import create_reservation, create_scheduled_session


def _pg_available() -> bool:
    if os.getenv("SKIP_PG_TESTS") == "1":
        return False
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
            return db.scalar(select(Classroom).limit(1)) is not None
    except Exception:
        return False


def _cleanup_sessions(db, session_ids: list[int]) -> None:
    if not session_ids:
        return
    db.execute(delete(PersonReservation).where(PersonReservation.session_id.in_(session_ids)))
    db.execute(delete(ClassroomReservation).where(ClassroomReservation.session_id.in_(session_ids)))
    db.execute(delete(SessionRecord).where(SessionRecord.session_id.in_(session_ids)))
    db.execute(delete(ClassSession).where(ClassSession.id.in_(session_ids)))
    db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16 且已执行 alembic upgrade head + seed_data")
def test_concurrent_teacher_and_student_gist_anti_clone():
    """验证两个并发线程使用不同空教室争抢同一老师、或不同老师不同教室争抢同一学生时，PG GiST 锁保证仅 1 个成功"""
    tz = settings.tz
    with SessionLocal() as db:
        rooms = db.scalars(
            select(Classroom).where(Classroom.code.in_(["201-外", "202-外"])).order_by(Classroom.code)
        ).all()
        assert len(rooms) == 2
        r1_id, r2_id = rooms[0].id, rooms[1].id
        teachers = db.scalars(select(Teacher).order_by(Teacher.id).limit(2)).all()
        assert len(teachers) == 2
        t1_id, t2_id = teachers[0].id, teachers[1].id
        students = db.scalars(select(Student).order_by(Student.id).limit(2)).all()
        assert len(students) == 2
        s1_id, s2_id = students[0].id, students[1].id

    created_sessions: list[int] = []

    # Case A: 不同教室、不同学生，但同一位老师在同一时段并发建课 -> 恰好 1 成功 1 冲突
    st_a = datetime(2027, 4, 10, 8, 0, tzinfo=tz)
    et_a = datetime(2027, 4, 10, 10, 0, tzinfo=tz)

    def attempt_same_teacher(room_id: int, stu_id: int):
        with SessionLocal() as db:
            try:
                sess = create_scheduled_session(
                    db,
                    subject="并发防分身-师",
                    class_mode="one_on_one",
                    teacher_id=t1_id,
                    classroom_id=room_id,
                    start_time=st_a,
                    end_time=et_a,
                    student_ids=[stu_id],
                )
                return ("ok", sess.id)
            except (PersonConflictError, ClassroomConflictError):
                return ("conflict", None)

    # Case B: 不同教室、不同老师，但同一名学生在同一时段并发建课 -> 恰好 1 成功 1 冲突
    st_b = datetime(2027, 4, 10, 10, 0, tzinfo=tz)
    et_b = datetime(2027, 4, 10, 12, 0, tzinfo=tz)

    def attempt_same_student(room_id: int, teacher_id: int):
        with SessionLocal() as db:
            try:
                sess = create_scheduled_session(
                    db,
                    subject="并发防分身-生",
                    class_mode="one_on_one",
                    teacher_id=teacher_id,
                    classroom_id=room_id,
                    start_time=st_b,
                    end_time=et_b,
                    student_ids=[s1_id],
                )
                return ("ok", sess.id)
            except (PersonConflictError, ClassroomConflictError):
                return ("conflict", None)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            res_a = [
                pool.submit(attempt_same_teacher, r1_id, s1_id).result(),
                pool.submit(attempt_same_teacher, r2_id, s2_id).result(),
            ]
        for st_code, sid in res_a:
            if sid:
                created_sessions.append(sid)
        assert sorted(r[0] for r in res_a) == ["conflict", "ok"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            res_b = [
                pool.submit(attempt_same_student, r1_id, t1_id).result(),
                pool.submit(attempt_same_student, r2_id, t2_id).result(),
            ]
        for st_code, sid in res_b:
            if sid:
                created_sessions.append(sid)
        assert sorted(r[0] for r in res_b) == ["conflict", "ok"]
    finally:
        with SessionLocal() as db:
            _cleanup_sessions(db, created_sessions)


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_financial_redline_rounding_variance_void_and_idempotency():
    """
    验证：
    1. 专业老师 1000 元固定课酬小班实到 3 人时：每人 333.33 元，class_sessions.rounding_variance 精确落库 0.01 元
    2. 独立 idempotency_records 表幂等重放不重入
    3. 生成学生账单或老师课酬单后，强行修改考勤返回 422 拦截；执行 pay 与 void 红冲释放明细后，可合法修正考勤并重出新账单
    """
    client = TestClient(app)
    tz = settings.tz
    idem_key = f"idem-test-{uuid.uuid4()}"
    temp_teacher_id = None
    sess_id = None
    created_bill_ids: list[int] = []
    created_payout_ids: list[int] = []

    try:
        # 1. 新建 1000 元固定课酬专业老师
        t_resp = client.post(
            "/api/v1/teachers",
            json={
                "name": "测试王老师1000",
                "subject": "数学",
                "tier": "pro",
                "payout_strategy": "fixed_per_session",
                "payout_config": {"fixed": 1000},
            },
        )
        assert t_resp.status_code == 200
        temp_teacher_id = t_resp.json()["id"]

        with SessionLocal() as db:
            room = db.scalar(select(Classroom).where(Classroom.code == "201-外"))
            students = db.scalars(select(Student).order_by(Student.id).limit(3)).all()
            assert room is not None and len(students) == 3
            s_ids = [s.id for s in students]
            room_id = room.id

        # 2. 创建 3 人专业老师小班课次（选远期无干扰日期 2027-05-15）
        target_d = date(2027, 5, 15)
        s_resp = client.post(
            "/api/v1/sessions",
            json={
                "subject": "数学",
                "class_mode": "small_class",
                "teacher_id": temp_teacher_id,
                "classroom_id": room_id,
                "start_time": datetime(2027, 5, 15, 8, 0, tzinfo=tz).isoformat(),
                "end_time": datetime(2027, 5, 15, 10, 0, tzinfo=tz).isoformat(),
                "student_ids": s_ids,
            },
        )
        assert s_resp.status_code == 200
        sess_id = s_resp.json()["session_id"]

        # 3. 提交 3 人全勤考勤 -> 验证 333.33 均摊与 0.01 尾差落库
        att_payload = {
            "topic_taught": "二次函数压轴题",
            "entries": [{"student_id": sid, "status": "present"} for sid in s_ids],
            "idempotency_key": idem_key,
        }
        a1 = client.post(f"/api/v1/sessions/{sess_id}/attendance", json=att_payload)
        assert a1.status_code == 200
        a1_data = a1.json()
        assert a1_data["student_unit_fee"] == "333.33"
        assert a1_data["total_student_revenue"] == "999.99"
        assert a1_data["teacher_payout"] == "1000.00"
        assert a1_data["rounding_variance"] == "0.01"

        with SessionLocal() as db:
            sess_orm = db.get(ClassSession, sess_id)
            assert sess_orm is not None
            assert sess_orm.rounding_variance == Decimal("0.01")
            idem_orm = db.scalar(
                select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idem_key)
            )
            assert idem_orm is not None

        # 4. 相同 idempotency_key 重试应触发幂等重放
        a_replay = client.post(f"/api/v1/sessions/{sess_id}/attendance", json=att_payload)
        assert a_replay.status_code == 200
        assert a_replay.json()["status"] == "idempotent_replay"

        # 5. 生成第 1 名学生的结算账单 + 老师的课酬单
        b1 = client.post(
            f"/api/v1/students/{s_ids[0]}/settlement",
            json={"period_start": str(target_d), "period_end": str(target_d)},
        )
        assert b1.status_code == 200
        bill_1_id = b1.json()["bill_id"]
        created_bill_ids.append(bill_1_id)
        assert b1.json()["total_amount"] == "333.33"

        p1 = client.post(
            f"/api/v1/teachers/{temp_teacher_id}/payout",
            json={"period_start": str(target_d), "period_end": str(target_d)},
        )
        assert p1.status_code == 200
        payout_1_id = p1.json()["payout_id"]
        created_payout_ids.append(payout_1_id)

        # 6. 红线校验：账单和课酬单存在时，试图修改考勤必须被 422 拦截！
        tamper = client.post(
            f"/api/v1/sessions/{sess_id}/attendance",
            json={
                "topic_taught": "二次函数压轴题",
                "entries": [
                    {"student_id": s_ids[0], "status": "present"},
                    {"student_id": s_ids[1], "status": "present"},
                    {"student_id": s_ids[2], "status": "leave"},
                ],
            },
        )
        assert tamper.status_code == 422

        # 7. 测试标记已收款 (pay) -> 红冲作废 (void) 释放明细
        pay_res = client.post(f"/api/v1/bills/{bill_1_id}/pay")
        assert pay_res.status_code == 200
        assert pay_res.json()["status"] == "paid"

        void_bill_res = client.post(f"/api/v1/bills/{bill_1_id}/void")
        assert void_bill_res.status_code == 200
        assert void_bill_res.json()["status"] == "void"

        # 仅作废学生账单但未作废老师课酬单时，依然拦截！
        still_blocked = client.post(
            f"/api/v1/sessions/{sess_id}/attendance",
            json={
                "topic_taught": "二次函数压轴题",
                "entries": [
                    {"student_id": s_ids[0], "status": "present"},
                    {"student_id": s_ids[1], "status": "present"},
                    {"student_id": s_ids[2], "status": "leave"},
                ],
            },
        )
        assert still_blocked.status_code == 422

        # 再将老师课酬单红冲作废
        void_payout_res = client.post(f"/api/v1/payouts/{payout_1_id}/void")
        assert void_payout_res.status_code == 200
        assert void_payout_res.json()["status"] == "void"

        # 8. 双边单据均已红冲释放，现在修正考勤（第 3 人改为请假 -> 2 人均摊 1000/2 = 500.00，尾差 0.00）成功！
        amended = client.post(
            f"/api/v1/sessions/{sess_id}/attendance",
            json={
                "topic_taught": "二次函数压轴题",
                "entries": [
                    {"student_id": s_ids[0], "status": "present"},
                    {"student_id": s_ids[1], "status": "present"},
                    {"student_id": s_ids[2], "status": "leave"},
                ],
            },
        )
        assert amended.status_code == 200
        assert amended.json()["student_unit_fee"] == "500.00"
        assert amended.json()["rounding_variance"] == "0.00"

        # 9. 重新生成第 1 名学生的新结算账单 -> 金额更新为 500.00
        b2 = client.post(
            f"/api/v1/students/{s_ids[0]}/settlement",
            json={"period_start": str(target_d), "period_end": str(target_d)},
        )
        assert b2.status_code == 200
        created_bill_ids.append(b2.json()["bill_id"])
        assert b2.json()["total_amount"] == "500.00"

    finally:
        with SessionLocal() as db:
            db.execute(delete(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == idem_key))
            if sess_id:
                for rec in db.scalars(select(SessionRecord).where(SessionRecord.session_id == sess_id)).all():
                    rec.bill_id = None
                s_obj = db.get(ClassSession, sess_id)
                if s_obj:
                    s_obj.payout_id = None
                db.commit()
                _cleanup_sessions(db, [sess_id])
            if created_bill_ids:
                db.execute(delete(SettlementBill).where(SettlementBill.id.in_(created_bill_ids)))
            if created_payout_ids:
                db.execute(delete(TeacherPayout).where(TeacherPayout.id.in_(created_payout_ids)))
            if temp_teacher_id:
                db.execute(delete(Teacher).where(Teacher.id == temp_teacher_id))
            db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_ortools_optimize_api_and_suite_neighbor_scoring():
    """验证 POST /api/v1/schedules/optimize 批量排课接口与套房里外间对齐打分接线"""
    client = TestClient(app)
    tz = settings.tz
    committed_ids: list[int] = []
    extra_res_id = None

    try:
        with SessionLocal() as db:
            teachers = db.scalars(select(Teacher).order_by(Teacher.id).limit(2)).all()
            students = db.scalars(select(Student).order_by(Student.id).limit(2)).all()
            room_202_outer = db.scalar(select(Classroom).where(Classroom.code == "202-外"))
            room_101_inner = db.scalar(select(Classroom).where(Classroom.code == "101-里"))
            assert len(teachers) == 2 and len(students) == 2 and room_202_outer and room_101_inner
            t1_id, t2_id = teachers[0].id, teachers[1].id
            s_ids = [s.id for s in students]
            r202_outer_id = room_202_outer.id
            r101_inner_id = room_101_inner.id

        # 1. 调用 OR-Tools 批量排课接口并原子落库
        opt_resp = client.post(
            "/api/v1/schedules/optimize",
            json={
                "target_date": "2027-06-20",
                "commit": True,
                "tasks": [
                    {
                        "subject": "物理投屏课",
                        "teacher_id": t1_id,
                        "student_ids": s_ids,
                        "requires_multimedia": True,
                    },
                    {
                        "subject": "数学连排课",
                        "teacher_id": t2_id,
                        "student_ids": s_ids,
                        "requires_multimedia": False,
                    },
                ],
            },
        )
        assert opt_resp.status_code == 200
        opt_data = opt_resp.json()
        assert opt_data["feasible"] is True
        assert len(opt_data["assignments"]) == 2
        assert len(opt_data["committed_session_ids"]) == 2
        committed_ids.extend(opt_data["committed_session_ids"])

        mm_assign = next(a for a in opt_data["assignments"] if a["requires_multimedia"])
        assert mm_assign["classroom_code"] == "102-外"
        slots = sorted(a["slot_index"] for a in opt_data["assignments"])
        assert slots[1] - slots[0] == 1  # 同半天/相邻槽位紧凑连排

        # 2. 验证 disruption_service.py 套房里外间起止对齐打分接线
        with SessionLocal() as db:
            # 在 2027-06-21 08:00-10:00 给 202-外 放置一条外租占用，测试改期至该槽位时自动优选同套房邻居 202-里 并获得 +10 对齐加分
            res_neighbor = create_reservation(
                db,
                classroom_id=r202_outer_id,
                reserve_type="external_rental",
                start_time=datetime(2027, 6, 21, 8, 0, tzinfo=tz),
                end_time=datetime(2027, 6, 21, 10, 0, tzinfo=tz),
                note="suite-align-test",
            )
            extra_res_id = res_neighbor.id

            sess_to_move = create_scheduled_session(
                db,
                subject="英语",
                class_mode="one_on_one",
                teacher_id=t1_id,
                classroom_id=r101_inner_id,
                start_time=datetime(2027, 6, 21, 15, 0, tzinfo=tz),
                end_time=datetime(2027, 6, 21, 17, 0, tzinfo=tz),
                student_ids=[s_ids[0]],
            )
            committed_ids.append(sess_to_move.id)

            report = generate_reschedule_options(
                db,
                session_id=sess_to_move.id,
                reason="老师下午看病改到上午",
                preferred_period="morning",
                target_date=date(2027, 6, 21),
                now_override=datetime(2027, 6, 20, 18, 0, tzinfo=tz),
            )
            slot_8_10 = next(
                o
                for o in report["options"]
                if o["tier"] == "B_RESCHEDULE_ALL" and "08:00-10:00" in o["title"]
            )
            assert slot_8_10["new_classroom_code"] == "202-里"
            assert any("套房里外间起止对齐" in n for n in slot_8_10["notes"])
    finally:
        with SessionLocal() as db:
            _cleanup_sessions(db, committed_ids)
            if extra_res_id:
                db.execute(
                    delete(ClassroomReservation).where(ClassroomReservation.id == extra_res_id)
                )
                db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_daily_classroom_availability_or_vs_and_bad_case_fix():
    """验证 query_daily_classroom_availability 严格区分 match_mode='or' 与 'and' 且按 5 个标准槽位返回可用性"""
    with SessionLocal() as db:
        and_res = json.loads(
            execute_tool(
                db,
                "query_daily_classroom_availability",
                {
                    "target_date": "2027-07-01",
                    "min_capacity": 10,
                    "requires_multimedia": True,
                    "match_mode": "and",
                },
            )
        )
        or_res = json.loads(
            execute_tool(
                db,
                "query_daily_classroom_availability",
                {
                    "target_date": "2027-07-01",
                    "min_capacity": 10,
                    "requires_multimedia": True,
                    "match_mode": "or",
                },
            )
        )

    assert and_res["ok"] is True
    and_codes = {c["code"] for c in and_res["classrooms"]}
    # 同时满足 投屏 AND 容量>=10 的只有 102-外
    assert "102-外" in and_codes
    assert "101-外" not in and_codes

    assert or_res["ok"] is True
    or_codes = {c["code"] for c in or_res["classrooms"]}
    # 满足 投屏 OR 容量>=10 的包含 101-外、102-外、201-外、202-外 共 4 间
    assert {"101-外", "102-外", "201-外", "202-外"}.issubset(or_codes)
    assert len(or_res["by_slot"]) == 5


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_crud_rbac_and_audit_logs():
    """验证基础资料完整 CRUD、X-User-Role=teacher 越权拦截(403)及审计日志落库"""
    client = TestClient(app)
    unique_code = f"301-测{uuid.uuid4().hex[:4]}"

    # 1. teacher 角色试图新增教室 -> 403 Forbidden 并记入审计日志
    forbidden = client.post(
        "/api/v1/classrooms",
        headers={"X-User-Role": "teacher"},
        json={
            "code": unique_code,
            "suite_name": "3栋301",
            "room_position": "outer",
            "capacity": 8,
            "has_multimedia": False,
        },
    )
    assert forbidden.status_code == 403

    # 2. admin 角色执行完整教室 Create -> Patch -> Delete 生命周期
    created = client.post(
        "/api/v1/classrooms",
        headers={"X-User-Role": "admin"},
        json={
            "code": unique_code,
            "suite_name": "3栋301",
            "room_position": "outer",
            "capacity": 8,
            "has_multimedia": False,
        },
    )
    assert created.status_code == 200
    cid = created.json()["id"]

    patched = client.patch(
        f"/api/v1/classrooms/{cid}",
        headers={"X-User-Role": "admin"},
        json={"capacity": 12, "has_multimedia": True},
    )
    assert patched.status_code == 200
    assert patched.json()["capacity"] == 12
    assert patched.json()["has_multimedia"] is True

    deleted = client.delete(f"/api/v1/classrooms/{cid}", headers={"X-User-Role": "admin"})
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    logs_resp = client.get("/api/v1/audit-logs?limit=15")
    assert logs_resp.status_code == 200
    actions = [item["action"] for item in logs_resp.json()["logs"]]
    assert "rbac.denied" in actions
    assert "classroom.create" in actions
    assert "classroom.delete" in actions


class _MockAsyncStream:
    def __init__(self, chunks: list):
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._idx]
        self._idx += 1
        return item


class _MockCompletions:
    """确定性离线 AsyncOpenAI 流式模拟器：同时校验多轮历史传入与 Tool Calling 流式分片拼接"""

    def __init__(self):
        self.received_messages_per_call: list[list[dict]] = []

    async def create(self, **kwargs):
        msgs = kwargs["messages"]
        self.received_messages_per_call.append(list(msgs))
        last_msg = msgs[-1]

        # Turn 1: 用户模糊提问 -> 反问澄清
        if last_msg["role"] == "user" and "外租" in last_msg["content"] and "202-里" not in last_msg["content"]:
            chunks = [
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="请问您想外租", tool_calls=None))],
                    usage=None,
                ),
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="哪间教室、具体哪个时段？", tool_calls=None))],
                    usage=SimpleNamespace(prompt_tokens=120, completion_tokens=18, total_tokens=138),
                ),
            ]
            return _MockAsyncStream(chunks)

        # Turn 2 Step 1: 用户补充“202-里，2027-08-01 上午 8 点到 10 点” -> 触发 propose_external_rental
        if last_msg["role"] == "user" and "202-里" in last_msg["content"]:
            tc_args = json.dumps(
                {
                    "classroom_code": "202-里",
                    "target_date": "2027-08-01",
                    "start_hour": 8,
                    "end_hour": 10,
                    "note": "多轮测试外租",
                },
                ensure_ascii=False,
            )
            chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id="call_mock_rental_1",
                                        function=SimpleNamespace(
                                            name="propose_external_rental",
                                            arguments=tc_args[:20],
                                        ),
                                    )
                                ],
                            )
                        )
                    ],
                    usage=None,
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=0,
                                        id=None,
                                        function=SimpleNamespace(
                                            name=None,
                                            arguments=tc_args[20:],
                                        ),
                                    )
                                ],
                            )
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=200, completion_tokens=35, total_tokens=235),
                ),
            ]
            return _MockAsyncStream(chunks)

        # Turn 2 Step 2: 收到 tool 返回草案结果 -> 生成自然语言总结
        tool_res = json.loads(last_msg["content"])
        reply_text = f"已为您生成 202-里 外部出租待审批草案（Draft ID: {tool_res.get('draft_id')}），请确认。"
        return _MockAsyncStream(
            [
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=reply_text, tool_calls=None))],
                    usage=SimpleNamespace(prompt_tokens=260, completion_tokens=28, total_tokens=288),
                )
            ]
        )


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_langgraph_multiturn_memory_interrupt_resume_and_sse_stream():
    """
    验证：
    1. 第一轮反问澄清后写入 agent_messages；第二轮同 thread_id 自动加载第一轮历史上下文（彻底告别失忆）
    2. 生成写操作草案后 LangGraph 原生停在 human_approval interrupt() 检查点 (interrupted=True)
    3. 调用 Command(resume=...) 恢复检查点后原子落库外部出租占用并追加审批消息
    4. SSE 流式生成器按序推送 status / token / done 事件，且 llm_call_logs 准确记录调用指标
    """
    thread_id = f"test-thread-{uuid.uuid4().hex[:8]}"
    mock_completions = _MockCompletions()
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(completions=mock_completions),
        close=lambda: asyncio.sleep(0),
    )
    created_draft_ids: list[str] = []

    async def _run_flow():
        with SessionLocal() as db:
            # Turn 1: SSE 流式反问澄清
            sse_frames: list[str] = []
            async for frame in stream_tutor_agent_sse(
                db,
                user_message="帮我登记一下教室外租",
                thread_id=thread_id,
                async_client=mock_client,  # type: ignore[arg-type]
            ):
                sse_frames.append(frame)

            joined_sse = "".join(sse_frames)
            assert "event: status" in joined_sse
            assert "event: token" in joined_sse
            assert "event: done" in joined_sse

            # Turn 2: 用户在同一 thread_id 补充信息 -> 验证第一轮消息已出现在上下文中
            res2 = await arun_tutor_agent(
                db,
                user_message="租 202-里，2027-08-01 上午8点到10点",
                thread_id=thread_id,
                async_client=mock_client,  # type: ignore[arg-type]
            )
            assert len(mock_completions.received_messages_per_call) >= 2
            turn2_input_msgs = mock_completions.received_messages_per_call[1]
            assert any(
                m["role"] == "user" and "帮我登记一下教室外租" in m["content"]
                for m in turn2_input_msgs
            )

            assert len(res2["draft_ids"]) == 1
            assert res2["interrupted"] is True
            d_id = res2["draft_ids"][0]
            created_draft_ids.append(d_id)

            # Resume: 通过原生 LangGraph Command(resume=...) 审批通过
            resumed = await aresume_tutor_agent_approval(
                db,
                thread_id=thread_id,
                action="confirm",
                draft_id=d_id,
            )
            assert resumed["resumed_from_checkpoint"] is True
            assert resumed["approval_result"]["status"] == "confirmed"

            conv = get_thread_conversation(db, thread_id)
            assert len(conv) >= 5
            assert any("草案已审批生效" in m["content"] for m in conv if m["role"] == "assistant")

            llm_logs = db.scalars(
                select(LLMCallLog).where(LLMCallLog.thread_id == thread_id)
            ).all()
            assert len(llm_logs) == 3
            assert all(log.total_tokens > 0 for log in llm_logs)

    try:
        asyncio.run(_run_flow())
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(ClassroomReservation).where(ClassroomReservation.note == "多轮测试外租")
            )
            if created_draft_ids:
                db.execute(
                    delete(AgentActionDraft).where(AgentActionDraft.id.in_(created_draft_ids))
                )
            db.execute(delete(AgentMessage).where(AgentMessage.thread_id == thread_id))
            db.execute(delete(LLMCallLog).where(LLMCallLog.thread_id == thread_id))
            db.execute(delete(AuditLog).where(AuditLog.resource_id == thread_id))
            db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_concurrent_drop_in_student_anti_clone():
    """验证同一名学生并发临时插班进两节同时段不同教室的课程时，person_reservations GiST 锁保证仅 1 个成功"""
    from app.services.attendance_service import enroll_drop_in_student

    tz = settings.tz
    created_sessions: list[int] = []
    try:
        with SessionLocal() as db:
            rooms = db.scalars(
                select(Classroom).where(Classroom.code.in_(["201-外", "202-外"])).order_by(Classroom.code)
            ).all()
            teachers = db.scalars(select(Teacher).order_by(Teacher.id).limit(2)).all()
            students = db.scalars(select(Student).order_by(Student.id).limit(3)).all()
            assert len(rooms) == 2 and len(teachers) == 2 and len(students) == 3

            st = datetime(2027, 4, 18, 13, 0, tzinfo=tz)
            et = datetime(2027, 4, 18, 15, 0, tzinfo=tz)
            sess1 = create_scheduled_session(
                db,
                subject="数学A班",
                class_mode="small_class",
                teacher_id=teachers[0].id,
                classroom_id=rooms[0].id,
                start_time=st,
                end_time=et,
                student_ids=[students[0].id],
            )
            sess2 = create_scheduled_session(
                db,
                subject="英语B班",
                class_mode="small_class",
                teacher_id=teachers[1].id,
                classroom_id=rooms[1].id,
                start_time=st,
                end_time=et,
                student_ids=[students[1].id],
            )
            created_sessions.extend([sess1.id, sess2.id])
            drop_in_sid = students[2].id

        def try_drop_in(target_session_id: int):
            with SessionLocal() as db:
                try:
                    rec = enroll_drop_in_student(db, target_session_id, drop_in_sid)
                    return ("ok", rec.id)
                except (PersonConflictError, ClassroomConflictError):
                    return ("conflict", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                pool.submit(try_drop_in, created_sessions[0]).result(),
                pool.submit(try_drop_in, created_sessions[1]).result(),
            ]
        assert sorted(o[0] for o in outcomes) == ["conflict", "ok"]
    finally:
        with SessionLocal() as db:
            _cleanup_sessions(db, created_sessions)


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_http_sse_stream_threads_and_observability_endpoints(monkeypatch):
    """验证 FastAPI HTTP 层 POST /api/v1/agent/chat/stream SSE 流式响应、会话列表与 LLM 监控指标接口"""
    import app.agent.graph as graph_mod

    mock_completions = _MockCompletions()
    monkeypatch.setattr(
        graph_mod,
        "AsyncOpenAI",
        lambda **kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=mock_completions),
            close=lambda: asyncio.sleep(0),
        ),
    )

    client = TestClient(app)
    thread_id = f"sse-http-{uuid.uuid4().hex[:8]}"
    try:
        with client.stream(
            "POST",
            "/api/v1/agent/chat/stream",
            json={"message": "帮我登记一下教室外租", "thread_id": thread_id},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            body = "".join(resp.iter_text())
            assert "event: status" in body
            assert "event: token" in body
            assert "event: done" in body

        threads_resp = client.get("/api/v1/agent/threads")
        assert threads_resp.status_code == 200
        assert any(t["thread_id"] == thread_id for t in threads_resp.json()["threads"])

        msgs_resp = client.get(f"/api/v1/agent/threads/{thread_id}/messages")
        assert msgs_resp.status_code == 200
        assert len(msgs_resp.json()["messages"]) == 2

        metrics_resp = client.get("/api/v1/observability/llm-metrics")
        assert metrics_resp.status_code == 200
        m_data = metrics_resp.json()
        assert m_data["total_calls"] >= 1
        assert m_data["total_tokens"] > 0

        del_resp = client.delete(f"/api/v1/agent/threads/{thread_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted_messages"] >= 2
    finally:
        with SessionLocal() as db:
            db.execute(delete(AgentMessage).where(AgentMessage.thread_id == thread_id))
            db.execute(delete(LLMCallLog).where(LLMCallLog.thread_id == thread_id))
            db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_conversational_auto_onboarding_new_teacher_and_students_in_draft():
    """
    验证对话中直接携新老师+新学生排课（auto_create_missing_entities=True）：
    生成单张待审批草案，管理员确认后在同一事务内原子完成新师生建档 + 排课 + GiST 时间锁落库。
    """
    client = TestClient(app)
    suffix = uuid.uuid4().hex[:4]
    new_t_name = f"林新师{suffix}"
    new_s_names = [f"周宗欧{suffix}", f"郭川{suffix}", f"胡可{suffix}"]
    draft_id = None
    sess_id = None

    try:
        with SessionLocal() as db:
            res_json = json.loads(
                execute_tool(
                    db,
                    "propose_new_session",
                    {
                        "subject": "数学",
                        "teacher_name": new_t_name,
                        "student_names": new_s_names,
                        "target_date": "2027-09-12",
                        "start_hour": 13,
                        "end_hour": 15,
                        "classroom_code": "102-外",
                        "auto_create_missing_entities": True,
                        "default_student_grade": "初二",
                    },
                )
            )
        assert res_json["ok"] is True
        draft_id = res_json["draft_id"]
        assert res_json["proposal"]["auto_onboard_teacher"]["name"] == new_t_name
        assert len(res_json["proposal"]["auto_onboard_students"]) == 3

        confirm_resp = client.post(
            f"/api/v1/drafts/{draft_id}/confirm",
            headers={"X-User-Role": "admin"},
            json={"selected_option_index": 0},
        )
        assert confirm_resp.status_code == 200
        sess_id = confirm_resp.json()["session_id"]

        with SessionLocal() as db:
            t_orm = db.scalar(select(Teacher).where(Teacher.name == new_t_name))
            s_orms = db.scalars(select(Student).where(Student.name.in_(new_s_names))).all()
            p_locks = db.scalars(
                select(PersonReservation).where(
                    PersonReservation.session_id == sess_id,
                    PersonReservation.status == "active",
                )
            ).all()
            assert t_orm is not None
            assert len(s_orms) == 3
            assert len(p_locks) == 4  # 1 位新老师 + 3 位新学生均已自动上 GiST 时间锁
    finally:
        with SessionLocal() as db:
            if sess_id:
                _cleanup_sessions(db, [sess_id])
            if draft_id:
                db.execute(delete(AgentActionDraft).where(AgentActionDraft.id == draft_id))
            db.execute(delete(Student).where(Student.name.in_(new_s_names)))
            db.execute(delete(Teacher).where(Teacher.name == new_t_name))
            db.commit()


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_targeted_room_swap_request_places_requested_room_at_option_zero():
    """
    验证任课老师申请将课次换至指定空闲且容量足够的教室（如 201-里）时：
    1. 201-里 作为 [方案 0] 最高优先级置顶生成草案，且不会误混入无关代课涨价方案
    2. 老师角色自行审批会被 403 拦截，管理员确认 [方案 0] 后平滑迁移至 201-里
    """
    client = TestClient(app)
    tz = settings.tz
    sess_id = None
    draft_id = None

    try:
        with SessionLocal() as db:
            room_101_outer = db.scalar(select(Classroom).where(Classroom.code == "101-外"))
            room_201_inner = db.scalar(select(Classroom).where(Classroom.code == "201-里"))
            teacher = db.scalar(select(Teacher).order_by(Teacher.id).limit(1))
            students = db.scalars(select(Student).order_by(Student.id).limit(4)).all()
            assert room_101_outer and room_201_inner and teacher and len(students) == 4

            sess = create_scheduled_session(
                db,
                subject="数学",
                class_mode="small_class",
                teacher_id=teacher.id,
                classroom_id=room_101_outer.id,
                start_time=datetime(2027, 9, 15, 15, 0, tzinfo=tz),
                end_time=datetime(2027, 9, 15, 17, 0, tzinfo=tz),
                student_ids=[s.id for s in students],
            )
            sess_id = sess.id

        # 任课老师视角发起指定换教室至 201-里 的申请草案
        prop_resp = client.post(
            "/api/v1/disruptions/propose",
            headers={"X-User-Role": "teacher"},
            json={
                "session_id": sess_id,
                "reason": "老师申请换教室：由 101-外 换至 201-里（时间 15:00-17:00 不变）",
                "preferred_classroom_code": "201-里",
            },
        )
        assert prop_resp.status_code == 200
        prop_data = prop_resp.json()
        draft_id = prop_data["draft_id"]
        options = prop_data["report"]["options"]
        assert len(options) >= 2
        assert options[0]["new_classroom_code"] == "201-里"
        assert all(o["tier"] != "A_TEACHER_SWAP" for o in options)

        # 老师自己点确认 -> 403 Forbidden（必须由管理员决定是否同意）
        teacher_confirm = client.post(
            f"/api/v1/drafts/{draft_id}/confirm",
            headers={"X-User-Role": "teacher"},
            json={"selected_option_index": 0},
        )
        assert teacher_confirm.status_code == 403

        # 管理员拍板同意方案 0 -> 课次成功迁移至 201-里
        admin_confirm = client.post(
            f"/api/v1/drafts/{draft_id}/confirm",
            headers={"X-User-Role": "admin"},
            json={"selected_option_index": 0},
        )
        assert admin_confirm.status_code == 200
        assert admin_confirm.json()["chosen_option"]["new_classroom_code"] == "201-里"

        with SessionLocal() as db:
            updated_sess = db.get(ClassSession, sess_id)
            assert updated_sess is not None
            assert updated_sess.classroom.code == "201-里"
    finally:
        with SessionLocal() as db:
            if sess_id:
                _cleanup_sessions(db, [sess_id])
            if draft_id:
                db.execute(delete(AgentActionDraft).where(AgentActionDraft.id == draft_id))
                db.commit()


