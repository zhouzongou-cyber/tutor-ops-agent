"""
TutorOps Agent V3 全栈升级自动化测试套件：
1. 混合检索 RAG 全链路（Markdown 结构切片、Dense+BM25+RRF+Rerank、精确引用、文档更新与 RBAC 拦截）
2. 标准 MCP 2.x Server & Client Bridge（工具/资源动态发现、OpenAI Schema 转换、端到端 MCP 调用）
3. PostgreSQL 生产级持久化 Checkpointer（真实模拟进程重启/内存清空后，从 PostgreSQL 无损恢复 LangGraph interrupt()）
4. Redis 分布式协调层与无 Redis 平滑降级测试（并发串行锁 + 滑动窗口限流）
5. Multi-Agent Supervisor 分域路由测试（Schema 精简率、多域协同兜底、LLMCallLog.agent_role 遥测落库）
"""
import asyncio
from datetime import date, datetime, time, timedelta
import json
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agent.graph import aresume_tutor_agent_approval, arun_tutor_agent
from app.agent.pg_checkpointer import PostgresCheckpointer
from app.agent.supervisor import route_to_specialist
from app.agent.tools import OPENAI_TOOLS_SCHEMA
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis_coord import DistributedCoordinator
from app.main import app
from app.mcp.client_bridge import (
    call_mcp_tool,
    convert_mcp_tools_to_openai_schema,
    list_mcp_resources_metadata,
    list_mcp_tools_metadata,
    read_mcp_resource,
)
from app.models.domain import AgentActionDraft, Classroom, KnowledgeDocument, LLMCallLog, LangGraphCheckpoint
from app.services.rag_service import chunk_markdown_document, search_knowledge_base, sync_default_policy_documents
from evals.rag_eval import run_rag_eval

client = TestClient(app)


class _FakeStreamChunk:
    def __init__(self, content=None, tool_calls=None, usage=None):
        self.choices = [SimpleNamespace(delta=SimpleNamespace(content=content, tool_calls=tool_calls))]
        self.usage = usage


class _FakeAsyncStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


class _ScriptedAsyncOpenAI:
    def __init__(self, steps):
        self._steps = list(steps)
        self.received_tools_counts = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.received_tools_counts.append(len(kwargs.get("tools") or []))
        step = self._steps.pop(0)
        chunks = []
        if step.get("tool_calls"):
            for idx, tc in enumerate(step["tool_calls"]):
                chunks.append(
                    _FakeStreamChunk(
                        tool_calls=[
                            SimpleNamespace(
                                index=idx,
                                id=tc["id"],
                                function=SimpleNamespace(name=tc["name"], arguments=tc["arguments"]),
                            )
                        ]
                    )
                )
        if step.get("content"):
            chunks.append(
                _FakeStreamChunk(
                    content=step["content"],
                    usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150),
                )
            )
        return _FakeAsyncStream(chunks)

    async def close(self):
        return None


def test_v3_rag_chunking_hybrid_search_and_ablation():
    """验证 Markdown 标题感知切片、混合检索精确溯源以及 12 题消融评测 100% Recall@3"""
    sample_md = "# 测试规章\n\n## 1. 押金\n- 押金 200 元。\n\n## 2. 退费\n- 3 个工作日退回。\n"
    chunks = chunk_markdown_document(sample_md, max_chars=80, overlap_chars=15)
    assert len(chunks) == 2
    assert chunks[0]["section_title"] == "1. 押金"
    assert chunks[1]["section_title"] == "2. 退费"

    db = SessionLocal()
    try:
        stats = sync_default_policy_documents(db)
        assert stats["total_docs"] >= 4
        assert stats["total_chunks"] >= 10

        res = search_knowledge_base(db, "租教室要交多少押金？提前不到24小时取消扣多少？", top_k=3)
        assert len(res["hits"]) >= 1
        top1 = res["hits"][0]
        assert top1["doc_key"] == "03_classroom_rental_and_ac_emergency"
        assert "200 元" in top1["content"]
        assert "30%" in top1["content"]
        assert top1["citation"].startswith("[") and "§" in top1["citation"]
    finally:
        db.close()

    report = run_rag_eval()
    hybrid = report["ablation"]["hybrid_rerank"]
    assert hybrid["recall_at_3"] >= 0.95
    assert hybrid["hit_at_1"] >= 0.90


def test_v3_rag_api_and_rbac():
    """验证 RAG 文档查询、检索调试接口及管理员更新文档 RBAC 拦截"""
    r_docs = client.get("/api/v1/knowledge/docs")
    assert r_docs.status_code == 200
    assert r_docs.json()["total_docs"] >= 4

    r_search = client.post(
        "/api/v1/knowledge/search",
        json={"query": "专业老师 0.01 元尾差谁承担", "top_k": 3, "mode": "hybrid_rerank"},
    )
    assert r_search.status_code == 200
    assert len(r_search.json()["hits"]) >= 1
    assert "0.01" in r_search.json()["hits"][0]["content"]

    # 老师角色尝试修改规章文档必须 403 拦截
    r_denied = client.post(
        "/api/v1/knowledge/docs",
        headers={"X-User-Role": "teacher"},
        json={"doc_key": "99_temp_test", "title": "越权测试", "content_md": "## 1\n测试内容足够长"},
    )
    assert r_denied.status_code == 403

    # 管理员新增并验证立即检索命中，随后清理
    doc_key = f"99_pytest_{uuid.uuid4().hex[:6]}"
    r_ok = client.post(
        "/api/v1/knowledge/docs",
        headers={"X-User-Role": "admin"},
        json={
            "doc_key": doc_key,
            "title": "暑期暴雨停课特别通告",
            "content_md": "## 1. 红色暴雨预警\n- 气象台发布红色暴雨预警时，所有线下课自动转为腾讯会议线上授课。",
        },
    )
    assert r_ok.status_code == 200
    r_hit = client.post("/api/v1/knowledge/search", json={"query": "红色暴雨预警怎么上课", "top_k": 2})
    assert r_hit.status_code == 200
    assert any(h["doc_key"] == doc_key for h in r_hit.json()["hits"])

    db = SessionLocal()
    try:
        doc = db.scalar(select(KnowledgeDocument).where(KnowledgeDocument.doc_key == doc_key))
        if doc:
            db.delete(doc)
            db.commit()
    finally:
        db.close()


def test_v3_mcp_server_discovery_and_invocation():
    """验证标准 MCP 2.x 工具/资源动态发现、OpenAI Schema 桥接与工具执行"""
    async def _run():
        tools = await list_mcp_tools_metadata()
        resources = await list_mcp_resources_metadata()
        openai_tools = await convert_mcp_tools_to_openai_schema()

        tool_names = {t["name"] for t in tools}
        assert "search_policy_docs" in tool_names
        assert "query_daily_classroom_availability" in tool_names
        assert "propose_emergency_reschedule" in tool_names
        assert len(openai_tools) == len(tools)
        assert any("policies/index" in r["uri"] for r in resources)

        policy_res = await call_mcp_tool("search_policy_docs", {"query": "午饭和晚饭禁排时间段", "top_k": 2})
        assert policy_res["ok"] is True
        assert any("12:00" in h["content"] for h in policy_res["hits"])

        res_index = json.loads(await read_mcp_resource("tutorops://policies/index"))
        assert len(res_index["documents"]) >= 4

    asyncio.run(_run())

    r_api = client.get("/api/v1/mcp/capabilities")
    assert r_api.status_code == 200
    body = r_api.json()
    assert body["tool_count"] >= 8
    assert body["resource_count"] >= 2


def test_v3_supervisor_multi_agent_routing_and_token_reduction():
    """验证 Multi-Agent Supervisor 分域路由精准分流并显著削减工具 Schema 数量"""
    assert len(OPENAI_TOOLS_SCHEMA) == 18

    r_policy = route_to_specialist("教室外租押金是多少？提前取消怎么扣费？")
    assert r_policy["agent_role"] == "knowledge_agent"
    assert r_policy["tool_count"] == 6
    assert r_policy["schema_reduction_pct"] > 60.0

    r_sched = route_to_specialist("帮我把李湘老师今天下午3点的课换到 201-里")
    assert r_sched["agent_role"] == "scheduling_agent"
    assert r_sched["tool_count"] < 18

    r_fin = route_to_specialist("李湘老师今天下午的课讲了全等三角形，小刚请假了，帮我录一下考勤")
    assert r_fin["agent_role"] == "finance_agent"
    assert r_fin["tool_count"] == 6

    # 真实端到端跑一轮 knowledge_agent 并核对 llm_call_logs.agent_role 与实际传给 LLM 的工具数
    tid = f"v3-route-{uuid.uuid4().hex[:8]}"
    fake_llm = _ScriptedAsyncOpenAI(
        [
            {
                "tool_calls": [
                    {
                        "id": "call_rag_1",
                        "name": "search_policy_docs",
                        "arguments": json.dumps({"query": "外租押金多少", "top_k": 2}, ensure_ascii=False),
                    }
                ]
            },
            {"content": "根据机构规章，外部租用教室需缴纳 200 元押金 [教室外部出租收费、押金管理与空调故障应急预案 § 2. 外租押金、提前取消与卫生约定]。"},
        ]
    )
    db = SessionLocal()
    try:
        res = asyncio.run(
            arun_tutor_agent(db, "教室外租押金是多少？", thread_id=tid, async_client=fake_llm)
        )
        assert res["active_agent"] == "knowledge_agent"
        assert fake_llm.received_tools_counts == [6, 6]
        assert any(tc["tool"] == "search_policy_docs" for tc in res["tool_calls"])

        log_row = db.scalar(
            select(LLMCallLog).where(LLMCallLog.thread_id == tid).order_by(LLMCallLog.id.desc()).limit(1)
        )
        assert log_row is not None
        assert log_row.agent_role == "knowledge_agent"
    finally:
        db.close()


def test_v3_postgres_checkpointer_survives_restart():
    """验证 LangGraph PostgresCheckpointer 持久化：模拟重启后仍通过 Command(resume) 从 PostgreSQL 恢复 interrupt()"""
    tid = f"v3-pgcp-{uuid.uuid4().hex[:8]}"
    target_day = str(date.today() + timedelta(days=5))

    fake_llm = _ScriptedAsyncOpenAI(
        [
            {
                "tool_calls": [
                    {
                        "id": "call_rent_pg",
                        "name": "propose_external_rental",
                        "arguments": json.dumps(
                            {
                                "classroom_code": "202-里",
                                "target_date": target_day,
                                "start_hour": 13,
                                "end_hour": 15,
                                "note": "V3持久化重启测试外租",
                            },
                            ensure_ascii=False,
                        ),
                    }
                ]
            },
            {"content": "已为您生成外租待审批草案，请管理员审批确认。"},
        ]
    )

    # 1. 第一个独立数据库会话触发 interrupt() 挂起并持久化至 PostgreSQL langgraph_checkpoints
    db1 = SessionLocal()
    try:
        res1 = asyncio.run(
            arun_tutor_agent(
                db1,
                f"帮我把 202-里 在 {target_day} 下午 1 点到 3 点登记外租",
                thread_id=tid,
                async_client=fake_llm,
            )
        )
        assert res1["interrupted"] is True
        assert len(res1["draft_ids"]) == 1
        draft_id = res1["draft_ids"][0]

        cp_rows = list(
            db1.scalars(select(LangGraphCheckpoint).where(LangGraphCheckpoint.thread_id == tid)).all()
        )
        assert len(cp_rows) >= 1
    finally:
        db1.close()

    # 2. 模拟进程完全重启：开启全新 DB Session 与全新 PostgresCheckpointer，验证仍能从数据库恢复中断点
    fresh_cp = PostgresCheckpointer()
    tup = fresh_cp.get_tuple({"configurable": {"thread_id": tid}})
    assert tup is not None

    db2 = SessionLocal()
    try:
        resumed = asyncio.run(
            aresume_tutor_agent_approval(
                db2,
                thread_id=tid,
                action="reject",
                draft_id=draft_id,
            )
        )
        assert resumed["resumed_from_checkpoint"] is True
        draft_obj = db2.get(AgentActionDraft, draft_id)
        assert draft_obj is not None and draft_obj.status == "rejected"
    finally:
        db2.close()


def test_v3_coordinator_fallback_and_architecture_endpoint():
    """验证分布式协调层无 Redis 时自动降级至本地锁/滑窗，且 /api/v1/system/architecture 返回完整状态"""
    coord = DistributedCoordinator()
    order = []

    async def _worker(tag: str, delay: float):
        async with coord.acquire_thread_lock("same-thread-lock-test") as backend:
            assert backend in ("redis", "memory")
            order.append(f"start-{tag}")
            await asyncio.sleep(delay)
            order.append(f"end-{tag}")

    async def _run_concurrent():
        await asyncio.gather(_worker("A", 0.08), _worker("B", 0.02))

    asyncio.run(_run_concurrent())
    # 严格串行：绝不允许 start-A, start-B 交叉
    assert order in (["start-A", "end-A", "start-B", "end-B"], ["start-B", "end-B", "start-A", "end-A"])

    r_arch = client.get("/api/v1/system/architecture")
    assert r_arch.status_code == 200
    arch = r_arch.json()
    assert arch["version"] == "V3"
    assert arch["rag"]["total_docs"] >= 4
    assert arch["mcp"]["tool_count"] >= 8
    assert arch["multi_agent"]["total_tools"] == 18

    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["database"] == "online"
