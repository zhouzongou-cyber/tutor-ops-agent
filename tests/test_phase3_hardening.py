"""
Phase 3 严苛边界与架构加固专项测试：
1. 同毫秒多线程携带完全相同 idempotency_key 并发提交考勤 -> 双检锁 + UniqueViolation 回读保证 0 个 500 报错
2. 单节课固定 2 小时硬约束与无时区 (naive datetime) 标准化防御
3. 已完课 (completed) 或已取消 (cancelled) 课次禁止再发起调课或换老师，防止财务账实错配
4. 生产模式配置 ADMIN_API_TOKEN 后，伪造 X-User-Role: admin 请求头但缺少正确 X-Admin-Token 时被 403 拦截
5. LangGraph MemorySaver LRU 容量上限淘汰验证
6. Eval 评测引擎 SAVEPOINT 嵌套事务回滚零污染校验与关键入参匹配校验
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select, text

import app.agent.graph as graph_mod
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.exceptions import ValidationError
from app.main import app
from app.models.domain import (
    AuditLog,
    ClassSession,
    Classroom,
    ClassroomReservation,
    IdempotencyRecord,
    PersonReservation,
    SessionRecord,
    Student,
    Teacher,
)
from app.services.attendance_service import submit_session_attendance
from app.services.disruption_service import generate_reschedule_options
from app.services.reservation_service import create_scheduled_session
from app.services.scheduling_solver import (
    ensure_aware_datetime,
    validate_meal_and_operating_hours,
)
from evals.run_eval import run_eval_suite, verify_expected_args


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


def test_two_hour_fixed_duration_and_naive_datetime_defense():
    """验证非 2 小时非法排课时长被拒绝，且无时区时间自动按机构标准时区解释"""
    naive_st = datetime(2027, 10, 1, 8, 0)
    naive_et = datetime(2027, 10, 1, 10, 0)
    aware = ensure_aware_datetime(naive_st)
    assert aware.tzinfo is not None
    assert aware.hour == 8
    validate_meal_and_operating_hours(naive_st, naive_et)

    # 5 分钟畸形排课 -> 拒绝
    with pytest.raises(ValidationError, match="2 小时"):
        validate_meal_and_operating_hours(
            datetime(2027, 10, 1, 8, 5, tzinfo=settings.tz),
            datetime(2027, 10, 1, 8, 10, tzinfo=settings.tz),
        )

    # 4 小时单节排课 -> 拒绝
    with pytest.raises(ValidationError, match="2 小时"):
        validate_meal_and_operating_hours(
            datetime(2027, 10, 1, 13, 0, tzinfo=settings.tz),
            datetime(2027, 10, 1, 17, 0, tzinfo=settings.tz),
        )


def test_memory_saver_lru_capacity_eviction(monkeypatch):
    """验证 LangGraph MemorySaver 检查点 LRU 容量上限淘汰不会无限泄漏内存"""
    monkeypatch.setattr(graph_mod, "MAX_CHECKPOINT_THREADS", 3)
    graph_mod._CHECKPOINT_LRU.clear()

    for idx in range(6):
        graph_mod._touch_checkpoint_thread(f"lru-thread-{idx}")

    assert len(graph_mod._CHECKPOINT_LRU) == 3
    assert list(graph_mod._CHECKPOINT_LRU.keys()) == [
        "lru-thread-3",
        "lru-thread-4",
        "lru-thread-5",
    ]


def test_eval_key_argument_matcher_logic():
    tool_calls = [
        {
            "tool": "query_daily_classroom_availability",
            "args": {
                "target_date": "2026-12-24",
                "match_mode": "or",
                "min_capacity": 10,
                "requires_multimedia": True,
            },
        }
    ]
    ok, errs = verify_expected_args(
        tool_calls,
        {"query_daily_classroom_availability": {"match_mode": "or", "min_capacity": 10}},
    )
    assert ok is True and errs == []

    bad_ok, bad_errs = verify_expected_args(
        tool_calls,
        {"query_daily_classroom_availability": {"match_mode": "and"}},
    )
    assert bad_ok is False and len(bad_errs) == 1


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_concurrent_same_idempotency_key_no_500_race():
    """4 个线程在同一毫秒携带完全相同的 idempotency_key 并发提交考勤，必须全部正常返回且无一抛出 UniqueViolation"""
    tz = settings.tz
    shared_key = f"race-idem-{uuid.uuid4().hex}"
    sess_id = None

    try:
        with SessionLocal() as db:
            room = db.scalar(select(Classroom).where(Classroom.code == "201-外"))
            teacher = db.scalar(select(Teacher).order_by(Teacher.id).limit(1))
            stu = db.scalar(select(Student).order_by(Student.id).limit(1))
            assert room and teacher and stu
            sess = create_scheduled_session(
                db,
                subject="并发幂等测试",
                class_mode="one_on_one",
                teacher_id=teacher.id,
                classroom_id=room.id,
                start_time=datetime(2027, 10, 12, 8, 0, tzinfo=tz),
                end_time=datetime(2027, 10, 12, 10, 0, tzinfo=tz),
                student_ids=[stu.id],
            )
            sess_id = sess.id
            stu_id = stu.id

        def worker():
            with SessionLocal() as db:
                return submit_session_attendance(
                    db,
                    session_id=sess_id,
                    topic_taught="幂等竞态压测",
                    entries=[{"student_id": stu_id, "status": "present"}],
                    idempotency_key=shared_key,
                )

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(worker) for _ in range(4)]
            results = [f.result() for f in futures]

        assert len(results) == 4
        replays = sum(1 for r in results if r.get("status") == "idempotent_replay")
        assert replays == 3
    finally:
        with SessionLocal() as db:
            db.execute(
                delete(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == shared_key)
            )
            if sess_id:
                _cleanup_sessions(db, [sess_id])


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_completed_session_cannot_be_rescheduled_and_admin_token_guard(monkeypatch):
    """验证已完课课次禁止被调课/换老师，以及配置 ADMIN_API_TOKEN 后伪造管理员 Header 被 403 拦截"""
    client = TestClient(app)
    tz = settings.tz
    sess_id = None

    try:
        with SessionLocal() as db:
            room = db.scalar(select(Classroom).where(Classroom.code == "202-外"))
            teacher = db.scalar(select(Teacher).order_by(Teacher.id).limit(1))
            stu = db.scalar(select(Student).order_by(Student.id).limit(1))
            assert room and teacher and stu
            sess = create_scheduled_session(
                db,
                subject="状态机防篡改课",
                class_mode="one_on_one",
                teacher_id=teacher.id,
                classroom_id=room.id,
                start_time=datetime(2027, 10, 14, 10, 0, tzinfo=tz),
                end_time=datetime(2027, 10, 14, 12, 0, tzinfo=tz),
                student_ids=[stu.id],
            )
            sess_id = sess.id
            submit_session_attendance(
                db,
                session_id=sess_id,
                topic_taught="已完课知识点",
                entries=[{"student_id": stu.id, "status": "present"}],
            )
            with pytest.raises(ValidationError, match="completed"):
                generate_reschedule_options(db, session_id=sess_id, reason="试图对已完课调课")

        # 验证配置 ADMIN_API_TOKEN 后，仅传 X-User-Role: admin 而无正确 X-Admin-Token 将被 403 拒绝
        monkeypatch.setattr(settings, "admin_api_token", "prod-secret-9981")
        forged_resp = client.post(
            "/api/v1/classrooms",
            headers={"X-User-Role": "admin"},
            json={
                "code": "999-伪",
                "suite_name": "测试栋",
                "room_position": "outer",
                "capacity": 6,
            },
        )
        assert forged_resp.status_code == 403
    finally:
        with SessionLocal() as db:
            if sess_id:
                _cleanup_sessions(db, [sess_id])
            db.execute(delete(AuditLog).where(AuditLog.resource_id == "POST /api/v1/classrooms"))
            db.commit()


class _EvalSandboxMockStream:
    def __init__(self, chunks):
        self._chunks = chunks
        self._i = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._i >= len(self._chunks):
            raise StopAsyncIteration
        val = self._chunks[self._i]
        self._i += 1
        return val


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_eval_savepoint_sandbox_leaves_zero_dirty_rows(tmp_path: Path):
    """验证 evals/run_eval.py 的 SAVEPOINT 沙箱即使在生成写操作草案与会话消息后，也能 100% 回滚不留任何脏数据"""
    mini_dataset = tmp_path / "mini_eval.jsonl"
    mini_dataset.write_text(
        json.dumps(
            {
                "id": "T01",
                "category": "sandbox_draft_rollback",
                "prompt": "帮我把明天上午8点到12点的202-里教室登记外租",
                "expected_tools": ["propose_external_rental"],
                "expected_args": {
                    "propose_external_rental": {
                        "classroom_code": "202-里",
                        "target_date": "{{TOMORROW}}",
                    }
                },
                "must_create_draft": True,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    tomorrow_str = str(datetime.now(settings.tz).date().fromordinal(datetime.now(settings.tz).date().toordinal() + 1))

    async def _mock_create(**kwargs):
        last_msg = kwargs["messages"][-1]
        if last_msg["role"] == "user":
            args_str = json.dumps(
                {
                    "classroom_code": "202-里",
                    "target_date": tomorrow_str,
                    "start_hour": 8,
                    "end_hour": 12,
                },
                ensure_ascii=False,
            )
            return _EvalSandboxMockStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_sb_1",
                                            function=SimpleNamespace(
                                                name="propose_external_rental",
                                                arguments=args_str,
                                            ),
                                        )
                                    ],
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=50, completion_tokens=20, total_tokens=70),
                    )
                ]
            )
        return _EvalSandboxMockStream(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="已生成草案等待审批。", tool_calls=None)
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=80, completion_tokens=10, total_tokens=90),
                )
            ]
        )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_mock_create)),
        close=lambda: asyncio.sleep(0),
    )

    summary = run_eval_suite(dataset_path=mini_dataset, async_client=mock_client)
    assert summary["end_to_end_pass_rate"] == 1.0
    assert summary["sandbox_zero_pollution"] is True
    assert summary["db_counts_before"] == summary["db_counts_after"]


@pytest.mark.skipif(not _pg_available(), reason="需要本地 PostgreSQL 16")
def test_tool_json_error_self_correction_and_multiturn_draft_supersede():
    """
    验证多轮核心可靠性机制：
    1. Step 1 大模型生成损坏的 Tool JSON 参数 -> tool_node 返回显式 json_parse_error 触发下一跳自我纠错成功生成草案 #1
    2. Turn 2 用户口头修改外租时段并传入 supersede_draft_id -> 旧草案 #1 自动变为 rejected，新草案 #2 生效，且历史会话完整还原两轮 Tool 调用追踪链
    """
    from app.models.domain import AgentActionDraft, AgentMessage, LLMCallLog

    thread_id = f"selfheal-{uuid.uuid4().hex[:8]}"
    created_drafts: list[str] = []
    call_counter = {"n": 0}

    async def _mock_create(**kwargs):
        call_counter["n"] += 1
        n = call_counter["n"]

        # Turn 1 Step 1: 故意返回语法损坏的 JSON 字符串
        if n == 1:
            return _EvalSandboxMockStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_bad_json",
                                            function=SimpleNamespace(
                                                name="propose_external_rental",
                                                arguments='{"classroom_code": "202-里", BAD_JSON',
                                            ),
                                        )
                                    ],
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=40, completion_tokens=15, total_tokens=55),
                    )
                ]
            )

        # Turn 1 Step 2: 收到 tool_node 的 json_parse_error 诊断后，自我修复为合法 JSON
        if n == 2:
            last_tool_msg = kwargs["messages"][-1]
            assert last_tool_msg["role"] == "tool"
            assert "json_parse_error" in last_tool_msg["content"]
            good_args = json.dumps(
                {
                    "classroom_code": "202-里",
                    "target_date": "2027-11-01",
                    "start_hour": 8,
                    "end_hour": 10,
                },
                ensure_ascii=False,
            )
            return _EvalSandboxMockStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_fixed_json",
                                            function=SimpleNamespace(
                                                name="propose_external_rental",
                                                arguments=good_args,
                                            ),
                                        )
                                    ],
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=70, completion_tokens=20, total_tokens=90),
                    )
                ]
            )

        # Turn 1 Step 3: 输出第一轮草案回复
        if n == 3:
            t_res = json.loads(kwargs["messages"][-1]["content"])
            created_drafts.append(t_res["draft_id"])
            return _EvalSandboxMockStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=f"已生成 08:00-10:00 草案 {t_res['draft_id']}",
                                    tool_calls=None,
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=90, completion_tokens=15, total_tokens=105),
                    )
                ]
            )

        # Turn 2 Step 1: 验证系统提示词已注入第一轮 pending 草案状态，并传入 supersede_draft_id 替换为 10:00-12:00
        if n == 4:
            sys_prompt = kwargs["messages"][0]["content"]
            assert created_drafts[0] in sys_prompt
            rev_args = json.dumps(
                {
                    "classroom_code": "202-里",
                    "target_date": "2027-11-01",
                    "start_hour": 10,
                    "end_hour": 12,
                    "supersede_draft_id": created_drafts[0],
                },
                ensure_ascii=False,
            )
            return _EvalSandboxMockStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_supersede",
                                            function=SimpleNamespace(
                                                name="propose_external_rental",
                                                arguments=rev_args,
                                            ),
                                        )
                                    ],
                                )
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=25, total_tokens=145),
                    )
                ]
            )

        t_res2 = json.loads(kwargs["messages"][-1]["content"])
        created_drafts.append(t_res2["draft_id"])
        return _EvalSandboxMockStream(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=f"已作废旧方案并更新为 10:00-12:00 草案 {t_res2['draft_id']}",
                                tool_calls=None,
                            )
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=140, completion_tokens=18, total_tokens=158),
                )
            ]
        )

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_mock_create)),
        close=lambda: asyncio.sleep(0),
    )

    try:
        with SessionLocal() as db:
            r1 = graph_mod.run_tutor_agent(
                db,
                user_message="租 202-里 2027-11-01 8点到10点",
                thread_id=thread_id,
                async_client=mock_client,
            )
            assert len(r1["draft_ids"]) == 1

            r2 = graph_mod.run_tutor_agent(
                db,
                user_message="改成 10点到12点",
                thread_id=thread_id,
                async_client=mock_client,
            )
            assert len(r2["draft_ids"]) == 1

            old_d = db.get(AgentActionDraft, created_drafts[0])
            new_d = db.get(AgentActionDraft, created_drafts[1])
            assert old_d is not None and old_d.status == "rejected"
            assert old_d.validation_report_json.get("superseded_by_new_request") is True
            assert new_d is not None and new_d.status == "pending"

            # 验证刷新历史会话可完整还原每一轮的 tool_calls 追踪链
            conv = graph_mod.get_thread_conversation(db, thread_id)
            assistant_msgs = [m for m in conv if m["role"] == "assistant"]
            assert len(assistant_msgs) == 2
            assert len(assistant_msgs[0]["tool_calls"]) == 2  # 1次自愈前 + 1次自愈后
            assert len(assistant_msgs[1]["tool_calls"]) == 1
    finally:
        with SessionLocal() as db:
            if created_drafts:
                db.execute(delete(AgentActionDraft).where(AgentActionDraft.id.in_(created_drafts)))
            db.execute(delete(AgentMessage).where(AgentMessage.thread_id == thread_id))
            db.execute(delete(LLMCallLog).where(LLMCallLog.thread_id == thread_id))
            db.commit()


def test_agent_sliding_window_rate_limiter_429(monkeypatch):
    """验证高频并发刷 /api/v1/agent/chat 接口时触发 429 滑动窗口限流保护"""
    from app.core.rate_limit import agent_rate_limiter

    agent_rate_limiter.reset()
    monkeypatch.setattr(settings, "agent_rate_limit_per_minute", 2)
    monkeypatch.setattr(settings, "deepseek_api_key", "")

    client = TestClient(app)
    try:
        r1 = client.post("/api/v1/agent/chat", json={"message": "ping 1", "thread_id": "rl-1"})
        r2 = client.post("/api/v1/agent/chat", json={"message": "ping 2", "thread_id": "rl-1"})
        r3 = client.post("/api/v1/agent/chat", json={"message": "ping 3", "thread_id": "rl-1"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
        assert "retry_after_seconds" in r3.json()["detail"]
    finally:
        agent_rate_limiter.reset()

