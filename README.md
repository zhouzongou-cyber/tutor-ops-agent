# TutorOps Agent V3 — 多智能体调度、混合检索 RAG、MCP 生态与双边财务 AI Agent 系统

面向中小型教培机构复杂运营场景的 **AI Agent + Python 后端** 全栈工程项目。采用 **LangGraph Multi-Agent Supervisor + 混合检索 RAG（Dense + BM25 + RRF + 重排）+ 标准 MCP 2.x Server/Client + PostgreSQL 持久化 Checkpointer / Redis 分布式协调层 + OR-Tools 约束求解 + `btree_gist` 内核级防撞** 的生产级分层架构实现。

---

## 系统架构概览

```text
┌──────────────────────────────────────────────────────────────────────────────────────┐
│  现代化六视图 Web 工作台（FastAPI 单命令静态托管 · 零构建依赖）                          │
│  [1.AI 助手] [2.排课看板] [3.资源管理] [4.财务补进度] [5.制度知识库 & MCP] [6.审计监控] │
└─────────────────────────────────────────┬────────────────────────────────────────────┘
                                          │ HTTP REST / Fetch SSE 流 / RBAC / MCP stdio
                                          ▼
┌──────────────────────────────────────────────────────────────────────────────────────┐
│  LangGraph Multi-Agent Supervisor & MCP 生态层 (AsyncOpenAI + DeepSeek + MCP 2.x)    │
│  ├─ Supervisor 分域路由: 制度查询(6工具) / 排课调度(14工具) / 财务考勤(6工具) / 跨域协同 │
│  ├─ 混合检索 RAG 引擎: Markdown 切片 -> Dense + BM25 -> RRF(k=60) -> 重排 -> 引用溯源  │
│  ├─ 标准 MCP Server: app/mcp/server.py 暴露 8 Tools + 2 Resources（支持 Claude/Cursor）│
│  ├─ 生产级持久化与协调: PostgresCheckpointer（跨重启恢复 interrupt）+ Redis 锁与限流    │
│  └─ 原生 HITL & 自愈: interrupt()/Command(resume) · Tool JSON 自愈 · 旧草案自动作废   │
└─────────────────────────────────────────┬────────────────────────────────────────────┘
                                          │ 管理员审批拍板 -> 单事务原子落库
                                          ▼
┌──────────────────────────────────────────────────────────────────────────────────────┐
│  FastAPI 确定性领域引擎 + PostgreSQL 16 (+ 可选 Redis 7)                              │
│  ├─ 三维并发防撞: classroom_reservations + person_reservations (btree_gist)          │
│  ├─ 运筹排课求解: 午/晚饭禁排红线 + Google OR-Tools CP-SAT 同半天紧凑连排求解          │
│  ├─ 双边财务红线: Decimal 精度 + 1分钱均摊尾差落库 + 已出账禁篡改与 Void 红冲          │
│  └─ 幂等与安全审计: 独立 idempotency_records 双检锁 + RBAC 拦截 + audit/llm 日志       │
└──────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 核心工程设计亮点

### 1. 数据库内核级三维并发防撞（室 + 师 + 生 `btree_gist` 排他约束）
- 将机构排课、外部整段出租、设备故障维修统一抽象为时间区间资源占用，在 `classroom_reservations` 与 `person_reservations` 两张表上使用 PostgreSQL `TSTZRANGE` **半开区间 `[start, end)`** 配合 `btree_gist` `ExcludeConstraint`。
- 天然支持 `08:00-10:00` 与 `10:00-12:00` 无缝背靠背连排，并在数据库内核层彻底杜绝 `READ COMMITTED` 隔离级别下多线程并发抢房或同一老师/学生“分身排课”（含临时插班与调课）。

### 2. 双边财务精度安全、不可篡改红线与幂等设计
- **全链路 `Decimal` + `Numeric(10, 2)`**：通过策略模式解耦兼职大学生人数阶梯课酬（`headcount_tiered`）与专业老师固定课酬（`fixed_per_session`）。专业老师小班课按 `固定课酬 ÷ 实到人数` 动态均摊，除不尽的 `0.01` 元尾差（如 `1000 / 3 = 333.33`）显式落库至 `class_sessions.rounding_variance`，严格满足会计恒等式 `应收合计 + 机构承担尾差 == 应付课酬`。
- **财务红线与红冲（Void）闭环**：出账时采用 `SELECT ... FOR UPDATE` 行锁防重算；考勤一旦关联学生结算单（`bill_id`）或老师课酬单（`payout_id`），任何静默修改、插班或取消均被 `422` 拦截，必须先执行 **红冲作废（`void`）** 原子释放明细关联后方可重算重出账。
- **高并发幂等防重入**：独立 `idempotency_records` 表配合行锁后二次核验（Double-Checked Locking）与 `UniqueViolation` 捕获重放，避免同毫秒并发重试引发 `500` 冲突。

### 3. Google OR-Tools CP-SAT 批量排课与三级应急重排
- **硬约束与软约束建模**：严格锁定 `08:00-20:00` 营业时间、单节固定 `2 小时` 并避开 `12:00-13:00` 午饭与 `17:00-18:00` 晚饭禁排带（全天 5 个标准槽位）。`POST /api/v1/schedules/optimize` 结合数据库实时室/师/生占用，以最小化学生跨半天槽位跨度与减少稀缺投屏大教室浪费为目标函数求取全局最优解。
- **定向与三级应急调课**：支持老师定向申请换教室（合规时作为 `[方案 0]` 最高优先级置顶）、同套房里外间起止对齐打分（`same_suite_neighbor_intervals`）、跨档次代课价格变动预警、以及最小代价拆分（冲突学生免计费并自动挂起 `missed_topic` 待补进度）。

### 4. 真·多轮记忆、Tool 错误自愈、LangGraph 原生 `interrupt()` 审批与 `SAVEPOINT` 零污染评测
- **多轮指代消解与草案修订闭环**：`agent_messages` 按 `thread_id` 持久化历史消息（含单会话串行锁、超长会话早期摘要+近期原文窗口、`tool_calls` 配对完整性清洗、以及页面刷新后历史 Tool 追踪完整还原）；支持跨轮代词消解（“这间教室”“这节课”“他们三个”）、对话内新师生自动同步建档排课、以及多轮口头纠错自动替换作废旧待批草案（`supersede_draft_id`）。
- **异步非阻塞、错误自愈与防刷限流**：基于 `AsyncOpenAI` + `asyncio.to_thread` 非阻塞工具调度，通过 `/api/v1/agent/chat/stream` 实时推送 SSE 事件流；当模型偶发生成损坏的 Tool JSON 参数时自动回传语法诊断触发 LangGraph 下一跳**自我纠错（Self-Correction）**；配备 `429` 滑动窗口限流器保护 LLM Token 额度。
- **零污染单轮+多轮三维量化 Eval**：`evals/run_eval.py` 基于 SQLAlchemy `join_transaction_mode="create_savepoint"` 嵌套事务隔离与动态日期基准夹具，覆盖 **20 题（16 道单轮 + 4 组 2~3 轮多轮连续追问/指代消解/方案替换对话）**，同时评测**工具召回率 + 关键入参准确率 + HITL 审批拦截合规率**，评测前后业务库 `0` 脏数据落库。

### 5. V3 生产级补齐：混合检索 RAG、标准 MCP 2.x、Multi-Agent Supervisor 与持久化基建
- **制度知识库全链路 RAG（`app/services/rag_service.py`）**：将 4 份真实教培制度文档（请假退费、课酬与涨价预警、外租押金与空调降级、排课与审批 SOP）按 Markdown 章节结构化切片入库，实现 **Dense 向量余弦相似度 + 中文 Okapi BM25 + RRF（`k=60`）融合 + Cross-Signal 重排 + `[文档 § 章节]` 精确引用溯源**，并配备 **12 题消融评测脚本（`evals/rag_eval.py`）**量化对比 `hybrid_rerank` vs `dense` vs `bm25`。
- **标准 MCP 2.x Server & Client Bridge（`app/mcp/`）**：基于官方 `mcp.server.mcpserver.MCPServer` 将 8 个核心业务/RAG 工具与 2 类只读资源 URI 封装为标准 MCP 服务（支持 `python -m app.mcp.server` stdio 直连 Claude Desktop / Cursor），并通过 `client_bridge.py` 动态转换 OpenAI Tool Schema。
- **Multi-Agent Supervisor 分域路由（`app/agent/supervisor.py`）**：按意图与多轮上下文将请求动态分发至「制度与查询专员（6 工具，Schema 削减 66.7%）」「排课调度专家（14 工具）」「财务考勤专员（6 工具）」或「跨域协同专家（全量 18 工具）」，并通过 SSE `route` 事件与 `llm_call_logs.agent_role` 实现全链路可观测。
- **跨重启持久化与分布式协调（`app/agent/pg_checkpointer.py`、`app/core/redis_coord.py`）**：以 PostgreSQL `langgraph_checkpoints` 表实现真正的 `PostgresCheckpointer`（进程重启后仍可通过 `Command(resume=...)` 恢复 `interrupt()`）；引入 Redis 双模分布式会话锁（`SET NX PX` + Lua 原子释放）与 `ZSET` 原子滑动窗口限流（未配置 Redis 时自动无感降级本地内存模式）。

---

## 核心数据表结构（PostgreSQL 16 · 17 张业务表）

| 领域模块 | 数据表名称 | 核心职责与约束机制 |
| :--- | :--- | :--- |
| **资产与人员档案** | `classrooms`, `teachers`, `students` | 套房里外间/容量/投屏/空调状态；师资档次与 JSON 课酬策略；学生档案 |
| **排课与三维防撞** | `class_sessions`, `classroom_reservations`, `person_reservations` | 课次主表（含 `rounding_variance`）；教室与师生 `btree_gist` + `TSTZRANGE` 排他约束 |
| **考勤与双边财务** | `session_records`, `settlement_bills`, `teacher_payouts`, `idempotency_records` | 出勤计费与 `missed_topic` 待补进度状态机；学生账单与老师课酬单（`unpaid/paid/void`）；独立请求幂等表 |
| **RAG 与持久化检查点** | `knowledge_documents`, `knowledge_chunks`, `langgraph_checkpoints` | 制度知识库原文与语义切片稠密向量；LangGraph 跨重启持久化检查点与挂起 writes |
| **Agent 与可观测性** | `agent_messages`, `agent_action_drafts`, `llm_call_logs`, `audit_logs` | 多轮会话记忆；HITL 写操作审批草案；LLM 延迟/Token/专家路由分布遥测；RBAC 越权与业务审计日志 |

---

## 本地快速启动指南

### 1. 环境准备与数据库迁移

```powershell
# 1. 启动本地 PostgreSQL 16 容器
docker compose up -d

# 2. 创建并激活虚拟环境，安装项目及测试依赖
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# 3. 配置环境变量（填入 DEEPSEEK_API_KEY；生产环境可选配置 ADMIN_API_TOKEN）
Copy-Item .env.example .env

# 4. 执行 Alembic 增量迁移（0001 -> 0004，自动启用 btree_gist 扩展、构建 17 张表、RAG 知识库表及持久化检查点表）
alembic upgrade head

# 5. 初始化 4套房8教室、师生档案、示范排课与 4 份机构制度知识库切片
python -m scripts.seed_data
```

### 2. 单命令启动后端与现代化六视图 Web 工作台

```powershell
uvicorn app.main:app --reload
```

- **六视图教务、RAG 与 MCP 工作台**：直接浏览器访问 `http://127.0.0.1:8000`
- **OpenAPI / Swagger 交互式文档**：访问 `http://127.0.0.1:8000/docs`
- **独立启动标准 MCP Server（stdio，供 Claude Desktop / Cursor 接入）**：`python -m app.mcp.server`

### 3. 运行自动化测试、RAG 消融评测与 Agent 端到端评测

```powershell
# 运行全量单元测试 + 并发防撞 + RAG + MCP + Multi-Agent + PostgresCheckpointer 跨重启恢复测试
pytest -v

# 运行 12 题 RAG 混合检索消融评测（Hybrid+Rerank vs Dense vs BM25，零 API Key，导出 evals/rag_eval_report.json）
python -m evals.rag_eval

# 运行 SAVEPOINT 事务隔离下的 20 题（单轮+多轮）Agent 三维量化评测（零数据库污染，导出 evals/latest_report.json）
python -m evals.run_eval
```

### 4. 全栈容器化一键部署与 CI/CD
- **全栈 Docker Compose 启动**：`docker compose --profile fullstack up --build -d`
- **GitHub Actions CI**：每次 Push / PR 自动在 `.github/workflows/ci.yml` 中拉起 PostgreSQL 16 服务容器，执行 `alembic upgrade head`、`seed_data` 与全量 `pytest -v` 回归测试。
