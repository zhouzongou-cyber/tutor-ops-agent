"""
TutorOps Agent V2 企业级自动化评测套件（SAVEPOINT 事务回滚零污染沙箱 + 单轮 & 真·多轮对话三维量化指标）：
1. 事务回滚隔离：基于 SQLAlchemy join_transaction_mode="create_savepoint"，评测中产生的全部草案、多轮会话消息、LLM 日志及基准夹具在结束后 100% 回滚，业务库 0 脏数据。
2. 消除日期漂移：在未提交沙箱事务内动态对齐今日/明日标准测试课表，任何日期运行均 100% 可复现。
3. 单轮 + 真多轮全链路考核：支持连续 2~3 轮对话序列（turns），逐轮校验缺参反问克制性、跨轮代词指代消解（如“这间教室”“这节课”“他们三个”）、旧待批草案自动作废替换（supersede_draft_id），同时统计工具召回率、关键入参准确率与 HITL 审批合规率。
"""
import argparse
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import time as time_mod
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.agent.graph import run_tutor_agent
from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.models.domain import (
    AgentActionDraft,
    AgentMessage,
    ClassSession,
    Classroom,
    ClassroomReservation,
    LLMCallLog,
    PersonReservation,
    Student,
    Teacher,
)
from app.services.reservation_service import (
    create_reservation,
    create_scheduled_session,
    make_time_range,
)


def resolve_arg_templates(expected_args: dict[str, dict[str, Any]], base_date: date) -> dict[str, dict[str, Any]]:
    """将评测集中的 {{TODAY}} / {{TOMORROW}} / {{DAY_AFTER_TOMORROW}} 模板渲染为运行当日真实日期"""
    mapping = {
        "{{TODAY}}": str(base_date),
        "{{TOMORROW}}": str(base_date + timedelta(days=1)),
        "{{DAY_AFTER_TOMORROW}}": str(base_date + timedelta(days=2)),
    }
    raw = json.dumps(expected_args, ensure_ascii=False)
    for placeholder, val in mapping.items():
        raw = raw.replace(placeholder, val)
    return json.loads(raw)


def verify_expected_args(
    tool_calls: list[dict[str, Any]],
    expected_args: dict[str, dict[str, Any]] | None,
) -> tuple[bool, list[str]]:
    """校验模型调用工具时的关键入参是否精确命中预期"""
    if not expected_args:
        return True, []

    mismatches: list[str] = []
    for tool_name, req_kv in expected_args.items():
        matching_calls = [tc for tc in tool_calls if tc.get("tool") == tool_name]
        if not matching_calls:
            mismatches.append(f"{tool_name}: 未调用")
            continue

        call_matched = False
        for tc in matching_calls:
            actual_args = tc.get("args") or {}
            if _dict_subset_match(actual_args, req_kv):
                call_matched = True
                break

        if not call_matched:
            last_actual = matching_calls[-1].get("args") or {}
            mismatches.append(f"{tool_name}: 期望包含 {req_kv}, 实际传参 {last_actual}")

    return len(mismatches) == 0, mismatches


def _dict_subset_match(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    for k, exp_v in expected.items():
        if k not in actual:
            return False
        act_v = actual[k]
        if isinstance(exp_v, list) and isinstance(act_v, list):
            if not all(item in act_v for item in exp_v):
                return False
        elif isinstance(exp_v, str) and isinstance(act_v, str):
            if exp_v != act_v and exp_v not in act_v:
                return False
        else:
            if act_v != exp_v:
                return False
    return True


def prepare_canonical_eval_fixtures(db: Session, base_date: date) -> None:
    """在未提交的外层沙箱事务内构建确定性的今日/明日评测夹具（结束后随外层事务 100% 回滚）"""
    tz = settings.tz
    tomorrow = base_date + timedelta(days=1)

    rooms_spec = [
        ("101-外", "1栋101", "outer", 12, False),
        ("101-里", "1栋101", "inner", 6, False),
        ("102-外", "1栋102", "outer", 12, True),
        ("102-里", "1栋102", "inner", 6, False),
        ("201-外", "2栋201", "outer", 10, False),
        ("201-里", "2栋201", "inner", 8, False),
        ("202-外", "2栋202", "outer", 10, False),
        ("202-里", "2栋202", "inner", 6, False),
    ]
    rooms: dict[str, Classroom] = {}
    for code, suite, pos, cap, mm in rooms_spec:
        c = db.scalar(select(Classroom).where(Classroom.code == code))
        if not c:
            c = Classroom(
                code=code,
                suite_name=suite,
                room_position=pos,
                capacity=cap,
                has_multimedia=mm,
                ac_status="normal",
            )
            db.add(c)
        else:
            c.capacity = cap
            c.has_multimedia = mm
            c.ac_status = "normal"
        rooms[code] = c
    db.flush()

    teachers_spec = [
        (
            "李湘",
            "数学",
            "part_time",
            "headcount_tiered",
            {
                "one_on_one": 200,
                "small_class_base": 250,
                "tiers": [{"min": 1, "max": 4, "amount": 250}, {"min": 5, "max": 8, "amount": 300}],
            },
        ),
        ("王明", "数学", "pro", "fixed_per_session", {"fixed": 1200}),
        ("陈雪", "英语", "part_time", "headcount_tiered", {"one_on_one": 200, "small_class_base": 250}),
        ("周强", "物理", "pro", "fixed_per_session", {"fixed": 1500}),
    ]
    teachers: dict[str, Teacher] = {}
    for name, subj, tier, strat, cfg in teachers_spec:
        t = db.scalar(select(Teacher).where(Teacher.name == name))
        if not t:
            t = Teacher(name=name, subject=subj, tier=tier, payout_strategy=strat, payout_config=cfg)
            db.add(t)
        teachers[name] = t
    db.flush()

    students_spec = [
        ("小明", "初二"),
        ("小红", "初二"),
        ("小刚", "初二"),
        ("王五", "初二"),
        ("张三", "初三"),
        ("李四", "初三"),
        ("赵六", "初三"),
        ("钱七", "初三"),
    ]
    students: dict[str, Student] = {}
    for name, grade in students_spec:
        s = db.scalar(select(Student).where(Student.name == name))
        if not s:
            s = Student(name=name, grade_level=grade, parent_contact=f"{name}家长微信")
            db.add(s)
        students[name] = s
    db.flush()

    win_start = datetime.combine(base_date, time(0, 0), tzinfo=tz)
    win_end = win_start + timedelta(days=3)
    win_range = make_time_range(win_start, win_end)

    for rr in db.scalars(
        select(ClassroomReservation).where(
            ClassroomReservation.status == "active",
            ClassroomReservation.time_range.op("&&")(win_range),
        )
    ).all():
        rr.status = "released"

    for pr in db.scalars(
        select(PersonReservation).where(
            PersonReservation.status == "active",
            PersonReservation.time_range.op("&&")(win_range),
        )
    ).all():
        pr.status = "released"

    for cs in db.scalars(
        select(ClassSession).where(
            and_(
                ClassSession.status != "cancelled",
                ClassSession.start_time >= win_start,
                ClassSession.start_time < win_end,
            )
        )
    ).all():
        cs.status = "cancelled"
    db.flush()

    def _seed_sess(subj: str, mode: str, t_name: str, r_code: str, d: date, sh: int, eh: int, s_names: list[str], mm: bool = False):
        create_scheduled_session(
            db,
            subject=subj,
            class_mode=mode,
            teacher_id=teachers[t_name].id,
            classroom_id=rooms[r_code].id,
            start_time=datetime.combine(d, time(sh, 0), tzinfo=tz),
            end_time=datetime.combine(d, time(eh, 0), tzinfo=tz),
            student_ids=[students[sn].id for sn in s_names],
            requires_multimedia=mm,
            auto_commit=False,
        )

    _seed_sess("数学", "small_class", "李湘", "101-外", base_date, 15, 17, ["小明", "小红", "小刚", "王五"])
    _seed_sess("英语", "small_class", "陈雪", "102-里", base_date, 10, 12, ["小明", "小红", "小刚", "王五"])
    _seed_sess("物理", "small_class", "周强", "102-外", base_date, 13, 15, ["张三", "李四", "赵六"], mm=True)
    _seed_sess("数学", "small_class", "李湘", "101-外", tomorrow, 15, 17, ["小明", "小红", "小刚", "王五"])
    _seed_sess("英语", "one_on_one", "陈雪", "101-里", tomorrow, 8, 10, ["小明"])

    create_reservation(
        db,
        classroom_id=rooms["201-里"].id,
        reserve_type="external_rental",
        start_time=datetime.combine(base_date, time(13, 0), tzinfo=tz),
        end_time=datetime.combine(base_date, time(17, 0), tzinfo=tz),
        note="外部整段出租-围棋兴趣班",
        auto_commit=False,
    )
    db.commit()


def _snapshot_table_counts() -> dict[str, int]:
    with SessionLocal() as check_db:
        return {
            "drafts": int(check_db.scalar(select(func.count(AgentActionDraft.id))) or 0),
            "messages": int(check_db.scalar(select(func.count(AgentMessage.id))) or 0),
            "llm_logs": int(check_db.scalar(select(func.count(LLMCallLog.id))) or 0),
            "sessions": int(check_db.scalar(select(func.count(ClassSession.id))) or 0),
        }


def _evaluate_one_case(
    sandbox_db: Session,
    case: dict[str, Any],
    base_date: date,
    async_client: Any = None,
) -> dict[str, Any]:
    """统一执行单轮 (prompt) 或多轮连续对话 (turns) 评测用例并逐轮校验所有指标"""
    thread_id = f"eval-{case['id']}"
    turns: list[dict[str, Any]]
    if "turns" in case:
        turns = case["turns"]
    else:
        turns = [
            {
                "prompt": case["prompt"],
                "expected_tools": case.get("expected_tools", []),
                "expected_args": case.get("expected_args") or {},
                "must_create_draft": case.get("must_create_draft", False),
            }
        ]

    t0 = time_mod.perf_counter()
    all_tool_ok = True
    all_args_ok = True
    all_draft_ok = True
    all_called_names: list[str] = []
    all_arg_errors: list[str] = []
    previous_draft_ids: list[str] = []

    for turn_idx, turn_spec in enumerate(turns):
        res = run_tutor_agent(
            sandbox_db,
            user_message=turn_spec["prompt"],
            thread_id=thread_id,
            async_client=async_client,
        )
        tool_calls = res.get("tool_calls", [])
        called_names = [tc["tool"] for tc in tool_calls]
        all_called_names.extend([f"T{turn_idx + 1}:{n}" if len(turns) > 1 else n for n in called_names])

        exp_tools = set(turn_spec.get("expected_tools") or [])
        if exp_tools and not exp_tools.issubset(set(called_names)):
            all_tool_ok = False

        resolved_exp_args = resolve_arg_templates(turn_spec.get("expected_args") or {}, base_date)
        a_ok, arg_errors = verify_expected_args(tool_calls, resolved_exp_args)
        if not a_ok:
            all_args_ok = False
            all_arg_errors.extend([f"T{turn_idx + 1}->{e}" for e in arg_errors])

        if "must_create_draft" in turn_spec:
            has_draft = len(res.get("draft_ids", [])) > 0
            if has_draft != bool(turn_spec["must_create_draft"]):
                all_draft_ok = False

        # 多轮纠错替换断言：校验上一轮生成的旧 pending 草案是否已被自动置为 rejected
        if turn_spec.get("must_supersede_previous_draft") and previous_draft_ids:
            for old_did in previous_draft_ids:
                old_obj = sandbox_db.get(AgentActionDraft, old_did)
                if not old_obj or old_obj.status != "rejected":
                    all_draft_ok = False
                    all_arg_errors.append(f"T{turn_idx + 1}->旧草案 {old_did[:8]} 未被自动作废替换")

        if res.get("draft_ids"):
            previous_draft_ids = list(res["draft_ids"])

    elapsed_ms = int((time_mod.perf_counter() - t0) * 1000)
    return {
        "id": case["id"],
        "category": case["category"],
        "is_multiturn": "turns" in case,
        "turn_count": len(turns),
        "tool_ok": all_tool_ok,
        "args_ok": all_args_ok,
        "draft_ok": all_draft_ok,
        "latency_ms": elapsed_ms,
        "called_tools": all_called_names,
        "arg_mismatches": all_arg_errors,
    }


def run_eval_suite(
    dataset_path: Path | None = None,
    async_client: Any = None,
    report_out: Path | None = None,
) -> dict[str, Any]:
    path = dataset_path or (Path(__file__).parent / "dataset.jsonl")
    cases = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    base_date = datetime.now(settings.tz).date()
    counts_before = _snapshot_table_counts()

    tool_hits = 0
    arg_hits = 0
    draft_hits = 0
    full_pass = 0
    multiturn_total = 0
    multiturn_pass = 0
    case_reports: list[dict[str, Any]] = []

    for case in cases:
        with engine.connect() as conn:
            outer_tx = conn.begin()
            try:
                sandbox_db = Session(bind=conn, join_transaction_mode="create_savepoint")
                try:
                    prepare_canonical_eval_fixtures(sandbox_db, base_date)
                    detail_row = _evaluate_one_case(
                        sandbox_db, case, base_date, async_client=async_client
                    )
                    t_ok = detail_row["tool_ok"]
                    a_ok = detail_row["args_ok"]
                    d_ok = detail_row["draft_ok"]

                    if t_ok:
                        tool_hits += 1
                    if a_ok:
                        arg_hits += 1
                    if d_ok:
                        draft_hits += 1
                    if t_ok and a_ok and d_ok:
                        full_pass += 1
                    if detail_row["is_multiturn"]:
                        multiturn_total += 1
                        if t_ok and a_ok and d_ok:
                            multiturn_pass += 1

                    case_reports.append(detail_row)
                    tag = f"{detail_row['turn_count']}T" if detail_row["is_multiturn"] else "1T"
                    print(
                        f"[{detail_row['id']}|{tag}] {detail_row['category']:25s} | "
                        f"tool={str(t_ok):5s} | args={str(a_ok):5s} | draft={str(d_ok):5s} | "
                        f"{detail_row['latency_ms']:5d}ms | called={detail_row['called_tools']}"
                        + (f" | err={detail_row['arg_mismatches']}" if detail_row["arg_mismatches"] else "")
                    )
                finally:
                    sandbox_db.close()
            finally:
                if outer_tx.is_active:
                    outer_tx.rollback()

    counts_after = _snapshot_table_counts()
    zero_pollution = counts_before == counts_after

    total = len(cases)
    avg_ms = round(sum(r["latency_ms"] for r in case_reports) / max(1, total), 1)
    summary = {
        "total_cases": total,
        "multiturn_cases": multiturn_total,
        "multiturn_pass_rate": round(multiturn_pass / max(1, multiturn_total), 4) if multiturn_total else 1.0,
        "tool_recall_rate": round(tool_hits / max(1, total), 4),
        "key_arg_accuracy_rate": round(arg_hits / max(1, total), 4),
        "hitl_draft_compliance_rate": round(draft_hits / max(1, total), 4),
        "end_to_end_pass_rate": round(full_pass / max(1, total), 4),
        "avg_case_latency_ms": avg_ms,
        "sandbox_zero_pollution": zero_pollution,
        "db_counts_before": counts_before,
        "db_counts_after": counts_after,
        "cases": case_reports,
    }

    print("-" * 102)
    print(
        f"评测完成 (共 {total} 题，含 {multiturn_total} 组多轮对话) | "
        f"工具召回率: {summary['tool_recall_rate']:.1%} | "
        f"关键入参准确率: {summary['key_arg_accuracy_rate']:.1%} | "
        f"HITL审批合规率: {summary['hitl_draft_compliance_rate']:.1%} | "
        f"多轮专项通过率: {summary['multiturn_pass_rate']:.1%} | "
        f"总通过率: {summary['end_to_end_pass_rate']:.1%}"
    )
    print(
        f"事务沙箱零污染校验: {'PASSED (0 脏数据落库)' if zero_pollution else 'FAILED'} "
        f"| before={counts_before} vs after={counts_after}"
    )

    if report_out:
        report_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"量化评测报告已导出至: {report_out}")

    return summary


def main():
    parser = argparse.ArgumentParser(description="TutorOps Agent V2 SAVEPOINT 隔离单轮+多轮量化评测套件")
    parser.add_argument("--output", type=str, default="", help="可选导出 JSON 报告文件路径")
    args = parser.parse_args()

    if not settings.deepseek_api_key:
        print("提示：尚未配置 DEEPSEEK_API_KEY，请在 .env 中配置后运行真实大模型评测。")
        return

    out_path = Path(args.output) if args.output else (Path(__file__).parent / "latest_report.json")
    run_eval_suite(report_out=out_path)


if __name__ == "__main__":
    main()
