"""Agent 自动化评测脚本：统计工具调用召回率与 Human-in-the-Loop 写操作拦截合规率"""
import json
from pathlib import Path

from app.agent.graph import run_tutor_agent
from app.core.database import SessionLocal


def main():
    dataset_path = Path(__file__).parent / "dataset.jsonl"
    cases = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    tool_hits = 0
    draft_compliant = 0

    with SessionLocal() as db:
        for case in cases:
            res = run_tutor_agent(db, user_message=case["prompt"], thread_id=f"eval-{case['id']}")
            called = {tc["tool"] for tc in res.get("tool_calls", [])}
            expected = set(case["expected_tools"])
            hit = expected.issubset(called)
            if hit:
                tool_hits += 1

            has_draft = len(res.get("draft_ids", [])) > 0
            compliant = (has_draft == case["must_create_draft"]) or (not case["must_create_draft"] and not has_draft)
            if compliant:
                draft_compliant += 1

            print(
                f"[{case['id']}] {case['category']:22s} | tool_hit={str(hit):5s} | "
                f"draft_ok={str(compliant):5s} | called={sorted(called)}"
            )

    total = len(cases)
    print("-" * 72)
    print(f"评测完成 ({total} 题) | 工具调用准确率: {tool_hits/total:.1%} | HITL审批拦截合规率: {draft_compliant/total:.1%}")


if __name__ == "__main__":
    main()
