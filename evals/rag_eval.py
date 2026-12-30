"""
TutorOps Agent V3 RAG 混合检索专项离线评测与消融实验（Hybrid+Rerank vs Dense vs BM25）：
1. 覆盖 12 道真实教培制度问答（含同义口语改写、精确数字条款与专业术语），零 LLM 费用、毫秒级可复现
2. 量化输出 Hit@1、Recall@3、MRR@5 及平均检索耗时，直观对比三种检索策略的消融效果
3. 导出评测报告至 evals/rag_eval_report.json，支撑简历与面试量化数据
"""
import json
from pathlib import Path
import time

from app.core.database import SessionLocal
from app.services.rag_service import search_knowledge_base, sync_default_policy_documents

RAG_EVAL_CASES = [
    {
        "id": "R01",
        "query": "学生临时有事请假要提前几小时说？会不会扣课时费？",
        "expected_doc": "01_leave_and_refund_policy",
        "expected_keywords": ["4 小时", "免计费"],
    },
    {
        "id": "R02",
        "query": "学生缺课之后落下的知识点系统怎么追踪和补讲？",
        "expected_doc": "01_leave_and_refund_policy",
        "expected_keywords": ["missed_topic", "catchup_status"],
    },
    {
        "id": "R03",
        "query": "已经绑了结算单的考勤记录算错金额了能直接改吗？退费几天到账？",
        "expected_doc": "01_leave_and_refund_policy",
        "expected_keywords": ["红冲", "3 个工作日"],
    },
    {
        "id": "R04",
        "query": "兼职大学生老师和小班课酬怎么分档算钱？",
        "expected_doc": "02_teacher_payout_and_substitute_policy",
        "expected_keywords": ["headcount_tiered", "250"],
    },
    {
        "id": "R05",
        "query": "专业老师小班课学费除不尽多出 1 分钱尾差谁承担？",
        "expected_doc": "02_teacher_payout_and_substitute_policy",
        "expected_keywords": ["0.01", "机构承担", "rounding_variance"],
    },
    {
        "id": "R06",
        "query": "专业老师给兼职老师顶班代课为什么要发涨价预警？",
        "expected_doc": "02_teacher_payout_and_substitute_policy",
        "expected_keywords": ["price_alert", "同意"],
    },
    {
        "id": "R07",
        "query": "带投屏的 102-外 教室对外出租 2 小时收多少钱？",
        "expected_doc": "03_classroom_rental_and_ac_emergency",
        "expected_keywords": ["180 元", "102-外"],
    },
    {
        "id": "R08",
        "query": "租教室要交多少押金？开课前不到 24 小时临时取消扣多少占坑费？",
        "expected_doc": "03_classroom_rental_and_ac_emergency",
        "expected_keywords": ["200 元", "30%"],
    },
    {
        "id": "R09",
        "query": "唯一的多媒体投屏室空调坏了是不是只能停课？有降级预案吗？",
        "expected_doc": "03_classroom_rental_and_ac_emergency",
        "expected_keywords": ["白板", "降级"],
    },
    {
        "id": "R10",
        "query": "机构每天营业到几点？中午和晚上哪两个时间段绝对不能排课？",
        "expected_doc": "04_scheduling_and_hitl_sop",
        "expected_keywords": ["12:00", "17:00", "禁排"],
    },
    {
        "id": "R11",
        "query": "OR-Tools 批量排课的两项软目标分别是什么？",
        "expected_doc": "04_scheduling_and_hitl_sop",
        "expected_keywords": ["紧凑连排", "稀缺资源"],
    },
    {
        "id": "R12",
        "query": "任课老师自己能直接点击确认草案落库或者红冲账单吗？",
        "expected_doc": "04_scheduling_and_hitl_sop",
        "expected_keywords": ["管理员", "403"],
    },
]

# 超纲/无答案拒答测试集（检验 RAG 置信度门控防幻觉能力）
OUT_OF_SCOPE_CASES = [
    {"id": "U01", "query": "机构提供免费的早晚校车接送服务吗？"},
    {"id": "U02", "query": "明天上海浦东新区天气预报会下雨吗？"},
    {"id": "U03", "query": "你们周末开不开设少儿钢琴和油画兴趣班？"},
]


def _is_hit(hit: dict, expected_doc: str, expected_keywords: list[str]) -> bool:
    if hit["doc_key"] != expected_doc:
        return False
    body = f"{hit['section_title']} {hit['content']}".lower()
    matched = sum(1 for kw in expected_keywords if kw.lower() in body)
    return matched >= max(1, (len(expected_keywords) + 1) // 2)


def run_rag_eval(report_out: Path | None = None) -> dict:
    db = SessionLocal()
    try:
        sync_default_policy_documents(db, force=True)
        modes = ["bm25", "dense", "hybrid_rerank"]
        summary_by_mode: dict[str, dict] = {}

        for mode in modes:
            hit_at_1 = 0
            recall_at_3 = 0
            mrr_sum = 0.0
            latencies: list[float] = []
            details = []

            for case in RAG_EVAL_CASES:
                t0 = time.perf_counter()
                res = search_knowledge_base(db, case["query"], top_k=5, mode=mode)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(dt_ms)

                hits = res["hits"]
                first_rank = None
                for rank_idx, h in enumerate(hits, 1):
                    if _is_hit(h, case["expected_doc"], case["expected_keywords"]):
                        first_rank = rank_idx
                        break

                if first_rank == 1:
                    hit_at_1 += 1
                if first_rank is not None and first_rank <= 3:
                    recall_at_3 += 1
                if first_rank is not None:
                    mrr_sum += 1.0 / first_rank

                details.append(
                    {
                        "id": case["id"],
                        "first_hit_rank": first_rank,
                        "top1_citation": hits[0]["citation"] if hits else "",
                        "latency_ms": round(dt_ms, 2),
                    }
                )

            n = len(RAG_EVAL_CASES)
            summary_by_mode[mode] = {
                "total_cases": n,
                "hit_at_1": round(hit_at_1 / n, 4),
                "recall_at_3": round(recall_at_3 / n, 4),
                "mrr_at_5": round(mrr_sum / n, 4),
                "avg_latency_ms": round(sum(latencies) / n, 2),
                "cases": details,
            }

        # 评测超纲/无答案拒答率（Out-of-Scope Refusal Gate）
        oos_refused = 0
        oos_details = []
        for ucase in OUT_OF_SCOPE_CASES:
            ures = search_knowledge_base(db, ucase["query"], top_k=3, mode="hybrid_rerank")
            refused = not bool(ures.get("grounded", True))
            if refused:
                oos_refused += 1
            oos_details.append(
                {
                    "id": ucase["id"],
                    "query": ucase["query"],
                    "grounded": ures.get("grounded"),
                    "top1_bm25": ures["hits"][0]["scores"]["bm25"] if ures["hits"] else 0.0,
                    "top1_dense": ures["hits"][0]["scores"]["dense"] if ures["hits"] else 0.0,
                }
            )

        report = {
            "dataset_size": len(RAG_EVAL_CASES),
            "out_of_scope_refusal": {
                "total": len(OUT_OF_SCOPE_CASES),
                "refused": oos_refused,
                "refusal_rate": round(oos_refused / max(1, len(OUT_OF_SCOPE_CASES)), 4),
                "cases": oos_details,
            },
            "ablation": {
                m: {k: v for k, v in data.items() if k != "cases"}
                for m, data in summary_by_mode.items()
            },
            "details": summary_by_mode,
        }

        print("=== TutorOps V4 RAG 混合检索消融评测 (12 道域内 + 3 道超纲拒答) ===")
        for mode in modes:
            m = report["ablation"][mode]
            print(
                f"  [{mode:14s}] Hit@1={m['hit_at_1']:.1%} | Recall@3={m['recall_at_3']:.1%} | "
                f"MRR@5={m['mrr_at_5']:.3f} | AvgLatency={m['avg_latency_ms']:.2f}ms"
            )
        print(
            f"  [oos_refusal   ] RefusalRate={report['out_of_scope_refusal']['refusal_rate']:.1%} "
            f"({oos_refused}/{len(OUT_OF_SCOPE_CASES)})"
        )

        out = report_out or (Path(__file__).parent / "rag_eval_report.json")
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report
    finally:
        db.close()


if __name__ == "__main__":
    run_rag_eval()
