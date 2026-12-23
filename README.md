# TutorOps Agent — 中小型教培智能排课、资源防撞与双边结算系统

一个源于真实教培运营痛点的 **Python 后端 + AI Agent** 工程项目。针对“小区套房多教室（含外租与空调故障）、一对一/小班混合排课、临时插班、动态考勤、后付费双边结算（专业老师固定课酬均摊 vs 兼职阶梯课酬）”等高复杂业务场景，采用 **确定性后端引擎 + LangGraph 智能调度 Agent** 的分层架构实现。

## 核心架构与工程亮点

```text
[管理员/老师口语指令]
        │
        ▼
┌──────────────────────────────────────────────────────────┐
│  LangGraph Agent (DeepSeek Tool Calling)                 │
│  ├─ 只读查询 Tools: 查课次 / 查空教室 / 查待补进度 / 查账单 │
│  └─ 写操作草案 Tools: 仅生成 AgentActionDraft (待人工审批) │
└─────────────────────────┬────────────────────────────────┘
                          │ Human-in-the-Loop 审批确认
                          ▼
┌──────────────────────────────────────────────────────────┐
│  FastAPI 分层后端 + 确定性业务引擎                         │
│  ├─ 统一资源防撞: PostgreSQL btree_gist + TSTZRANGE 排他约束│
│  ├─ 排课优化求解: 禁占午/晚饭 + Google OR-Tools 同半天紧凑度│
│  ├─ 三级应急重排: 同时间平替(含涨价预警) / 改期 / 最小拆分  │
│  └─ 策略模式双边计费: Decimal 精度 + FOR UPDATE 防重结算    │
└──────────────────────────────────────────────────────────┘
```

1. **数据库内核级并发防撞（PostgreSQL `btree_gist` + `TSTZRANGE`）**
   - 将“课程排课”“教室外部按小时/半天出租”“空调维修”统一抽象进 `classroom_reservations` 表，使用半开区间 `[start, end)` 天然支持 `08:00-10:00` 与 `10:00-12:00` 无缝连排。
   - 通过 `ExcludeConstraint` 在数据库内核层杜绝高并发下的教室撞车。
2. **策略模式双边计费与精度安全**
   - 全链路采用 `Decimal` + `Numeric(10, 2)`，支持兼职大学生阶梯课酬（一对一 200 / 小班 250 起）与专业初中老师固定课酬（1000–1500 元/节，学生按**实到人数动态均摊**，并防御全员请假除零异常）。
   - 迟到/早退全额计费；请假免收费且自动记录 `missed_topic` 挂起待补进度；期末/月末结算通过 `SELECT ... FOR UPDATE` + `bill_id IS NULL` 彻底防重复出账。
3. **三级应急重排与 Google OR-Tools 约束求解**
   - 严格避开 `12:00-13:00` 午饭与 `17:00-18:00` 晚饭禁排窗，通过目标函数最小化师生同日槽位跨度（实现同半天紧凑连排）并兼顾套房里外间起止对齐。
   - 遇到“李湘老师下午看病换到早上来”或“教室空调坏了”，自动执行时间穿越防御、产出 A/B/C 三级兜底方案并标出换老师价格变动预警。
4. **Agent 读写分离与 Human-in-the-Loop 护栏**
   - 所有变更型操作均拦截为 `AgentActionDraft` 草案，经管理员选择方案确认后才在单一事务内原子落库并生成微信家长通知。

---

## Windows 本地一键启动指南（考完试后照此跑通）

```powershell
# 1. 启动 PostgreSQL 16 容器
docker compose up -d

# 2. 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# 3. 配置环境变量（填入你的 DEEPSEEK_API_KEY）
Copy-Item .env.example .env

# 4. 执行 Alembic 数据库迁移（自动开启 btree_gist 扩展并建 9 张表）
alembic upgrade head

# 5. 灌入 4套房8教室 + 师生 + 示范课表与外租记录
python -m scripts.seed_data

# 6. 运行自动化单元测试 + PostgreSQL 并发防撞测试
pytest -v

# 7. 启动 FastAPI 后端（Swagger 文档: http://127.0.0.1:8000/docs）
uvicorn app.main:app --reload

# 8. 新开一个终端，启动 Streamlit 面试演示工作台
streamlit run ui/streamlit_app.py

# 9. 运行 Agent 评测集（需已配置 DEEPSEEK_API_KEY）
python -m evals.run_eval
```

---

## 考完试后的 3 天吃透路线（面试防穿帮必做）

1. **Day 1（吃透数据库与并发）：** 精读 `alembic/versions/0001_init_schema.py`、`app/models/domain.py` 与 `tests/test_concurrency.py`，亲手跑通多线程抢教室测试，理解 `TSTZRANGE` 半开区间和 GiST 排他约束为什么比应用层 `if` 判断更可靠。
2. **Day 2（吃透财务与排课引擎）：** 精读 `app/services/billing_service.py`（策略模式、Decimal 均摊、行锁防重结算）、`scheduling_solver.py`（OR-Tools 建模）与 `disruption_service.py`（三级重排与原子事务提交）。
3. **Day 3（跑通 Agent 与评测调优）：** 在 Streamlit 里实测“李湘老师下午看病调课”“201-里外租冲突”“口头报出勤并消补进度”；运行 `evals/run_eval.py`，针对跑分中发现的边界问题手动微调 `prompts.py` 和 `tools.py`，把**真实优化前后的评测数据**写进你的简历。
