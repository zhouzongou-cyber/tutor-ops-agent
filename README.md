# TutorOps Agent — 智能排课、三维资源防撞与双边财务结算 AI Agent 系统

面向中小型教培机构复杂运营场景的 **Python 后端 + AI Agent** 全栈工程项目。针对“多套房里外间教室（含外部按段出租与空调故障维修）、一对一/小班混合排课、临时插班、动态考勤补进度、后付费双边结算（专业老师固定课酬动态均摊 vs 兼职人数阶梯课酬）”等高复杂度领域规则，采用 **PostgreSQL 内核级约束 + 确定性业务与运筹优化引擎 + LangGraph 流式受控 Agent** 的分层架构实现。

---

## 系统架构概览

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  现代化五视图 Web 工作台（FastAPI 单命令静态托管 · 零构建依赖）                 │
│  [1.AI 教务助手] [2.教室排课看板] [3.资源与人员管理] [4.财务与补进度] [5.审计监控]│
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │ HTTP REST / Fetch SSE 流 / RBAC Header
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  LangGraph 智能调度 Agent 层 (AsyncOpenAI + DeepSeek Tool Calling)           │
│  ├─ 多轮记忆持久化: agent_messages 按 thread_id 跨轮消歧与 tool_calls 配对清洗  │
│  ├─ 16 个确定性工具: 5 槽位 OR/AND 查房、对话内自动建档排课、定向调课、OR-Tools │
│  ├─ 原生 HITL 护栏: Checkpointer (LRU) + interrupt() / Command(resume=...)   │
│  └─ 全链路可观测性: SSE 实时推送推理阶段/工具出入参/Token 流 + llm_call_logs   │
└───────────────────────────────────────┬──────────────────────────────────────┘
                                        │ 管理员审批拍板 -> 单事务原子落库
                                        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  FastAPI 确定性领域引擎 + PostgreSQL 16                                      │
│  ├─ 三维并发防撞: classroom_reservations + person_reservations (btree_gist)  │
│  ├─ 运筹排课求解: 午/晚饭禁排红线 + Google OR-Tools CP-SAT 同半天紧凑连排求解  │
│  ├─ 双边财务红线: Decimal 精度 + 1分钱均摊尾差落库 + 已出账禁篡改与 Void 红冲  │
│  └─ 幂等与安全审计: 独立 idempotency_records 双检锁 + RBAC 拦截 + audit_logs  │
└──────────────────────────────────────────────────────────────────────────────┘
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

---

## 核心数据表结构（PostgreSQL 16 · 14 张业务表）

| 领域模块 | 数据表名称 | 核心职责与约束机制 |
| :--- | :--- | :--- |
| **资产与人员档案** | `classrooms`, `teachers`, `students` | 套房里外间/容量/投屏/空调状态；师资档次与 JSON 课酬策略；学生档案 |
| **排课与三维防撞** | `class_sessions`, `classroom_reservations`, `person_reservations` | 课次主表（含 `rounding_variance`）；教室与师生 `btree_gist` + `TSTZRANGE` 排他约束 |
| **考勤与双边财务** | `session_records`, `settlement_bills`, `teacher_payouts`, `idempotency_records` | 出勤计费与 `missed_topic` 待补进度状态机；学生账单与老师课酬单（`unpaid/paid/void`）；独立请求幂等表 |
| **Agent 与可观测性** | `agent_messages`, `agent_action_drafts`, `llm_call_logs`, `audit_logs` | 多轮会话记忆；HITL 写操作审批草案；LLM 延迟/Token/工具分布遥测；RBAC 越权与业务审计日志 |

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

# 4. 执行 Alembic 增量迁移（0001 -> 0003，自动启用 btree_gist 扩展、构建 14 张表及高频复合索引）
alembic upgrade head

# 5. 初始化 4套房8教室、师生档案与示范排课/外租数据
python -m scripts.seed_data
```

### 2. 单命令启动后端与现代化五视图 Web 工作台

```powershell
uvicorn app.main:app --reload
```

- **五视图教务与 AI Agent 工作台**：直接浏览器访问 `http://127.0.0.1:8000`
- **OpenAPI / Swagger 交互式文档**：访问 `http://127.0.0.1:8000/docs`

### 3. 运行自动化测试与 Agent 量化评测套件

```powershell
# 运行全量单元测试 + PostgreSQL 多线程并发防撞 + 财务红冲与 Web 托管测试
pytest -v

# 运行 SAVEPOINT 事务隔离下的 20 题（单轮+多轮）Agent 三维量化评测（零数据库污染，导出 evals/latest_report.json）
python -m evals.run_eval
```

### 4. 全栈容器化一键部署与 CI/CD
- **全栈 Docker Compose 启动**：`docker compose --profile fullstack up --build -d`
- **GitHub Actions CI**：每次 Push / PR 自动在 `.github/workflows/ci.yml` 中拉起 PostgreSQL 16 服务容器，执行 `alembic upgrade head`、`seed_data` 与全量 `pytest -v` 回归测试。
