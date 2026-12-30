from collections import Counter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.domain import AuditLog, LLMCallLog


def record_audit_log(
    db: Session,
    *,
    actor_role: str,
    action: str,
    resource_type: str,
    summary: str,
    resource_id: str | int | None = None,
    actor_name: str | None = None,
    detail: dict | None = None,
    auto_commit: bool = False,
) -> AuditLog:
    """记录关键业务操作审计日志"""
    entry = AuditLog(
        actor_role=actor_role,
        actor_name=actor_name or actor_role,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        summary=summary,
        detail_json=detail or {},
    )
    db.add(entry)
    if auto_commit:
        db.commit()
        db.refresh(entry)
    else:
        db.flush()
    return entry


def list_audit_logs(
    db: Session,
    limit: int = 50,
    action: str | None = None,
    resource_type: str | None = None,
) -> list[dict]:
    stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 200)))
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if resource_type:
        stmt = stmt.where(AuditLog.resource_type == resource_type)
    rows = db.scalars(stmt).all()
    return [
        {
            "id": r.id,
            "actor_role": r.actor_role,
            "actor_name": r.actor_name,
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_id": r.resource_id,
            "summary": r.summary,
            "detail": r.detail_json or {},
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def get_llm_observability_metrics(db: Session, limit: int = 50) -> dict:
    """聚合 LLM 调用耗时、TTFT 首字延迟、P95、成本、专家路由分布与 OTel Span 链"""
    agg_row = db.execute(
        select(
            func.count(LLMCallLog.id),
            func.coalesce(func.avg(LLMCallLog.latency_ms), 0.0),
            func.coalesce(func.avg(LLMCallLog.ttft_ms), 0.0),
            func.coalesce(func.sum(LLMCallLog.prompt_tokens), 0),
            func.coalesce(func.sum(LLMCallLog.completion_tokens), 0),
            func.coalesce(func.sum(LLMCallLog.total_tokens), 0),
            func.coalesce(func.sum(LLMCallLog.estimated_cost_usd), 0.0),
        )
    ).one()
    error_count = db.scalar(
        select(func.count(LLMCallLog.id)).where(LLMCallLog.status == "error")
    ) or 0

    all_latencies = sorted(int(x) for x in db.scalars(select(LLMCallLog.latency_ms)).all() if x is not None)
    if all_latencies:
        p95_idx = min(len(all_latencies) - 1, int(0.95 * (len(all_latencies) - 1)))
        p95_latency_ms = all_latencies[p95_idx]
    else:
        p95_latency_ms = 0

    all_tool_lists = db.scalars(select(LLMCallLog.tool_calls_json)).all()
    tool_counter: Counter[str] = Counter()
    for tool_list in all_tool_lists:
        if isinstance(tool_list, list):
            for t_name in tool_list:
                if isinstance(t_name, str) and t_name:
                    tool_counter[t_name] += 1

    all_roles = db.scalars(select(LLMCallLog.agent_role)).all()
    role_counter: Counter[str] = Counter()
    for role in all_roles:
        if isinstance(role, str) and role:
            role_counter[role] += 1

    recent_rows = db.scalars(
        select(LLMCallLog).order_by(LLMCallLog.id.desc()).limit(max(1, min(limit, 200)))
    ).all()

    return {
        "total_calls": int(agg_row[0] or 0),
        "avg_latency_ms": round(float(agg_row[1] or 0.0), 1),
        "p95_latency_ms": int(p95_latency_ms),
        "avg_ttft_ms": round(float(agg_row[2] or 0.0), 1),
        "total_prompt_tokens": int(agg_row[3] or 0),
        "total_completion_tokens": int(agg_row[4] or 0),
        "total_tokens": int(agg_row[5] or 0),
        "total_estimated_cost_usd": round(float(agg_row[6] or 0.0), 6),
        "error_count": int(error_count),
        "tool_usage_distribution": dict(tool_counter.most_common()),
        "agent_role_distribution": dict(role_counter.most_common()),
        "recent_calls": [
            {
                "id": r.id,
                "trace_id": r.trace_id,
                "thread_id": r.thread_id,
                "model": r.model,
                "agent_role": r.agent_role,
                "latency_ms": r.latency_ms,
                "ttft_ms": r.ttft_ms,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "total_tokens": r.total_tokens,
                "estimated_cost_usd": float(r.estimated_cost_usd) if r.estimated_cost_usd is not None else 0.0,
                "tool_calls": r.tool_calls_json or [],
                "spans": r.spans_json or [],
                "status": r.status,
                "error_message": r.error_message,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in recent_rows
        ],
    }
