import { apiRequest, getCurrentRole, refreshPendingDraftBadge, setCurrentRole } from "./api.js";
import { closeModal, showToast } from "./utils.js";
import { renderAssistantView } from "./views/assistant.js";
import { renderScheduleView } from "./views/schedule.js";
import { renderResourcesView } from "./views/resources.js";
import { renderFinanceView } from "./views/finance.js";
import { renderKnowledgeView } from "./views/knowledge.js";
import { renderObservabilityView } from "./views/observability.js";

const VIEW_META = {
  assistant: {
    title: "AI 教务助手",
    subtitle: "LangGraph Supervisor 多智能体 · 混合检索 RAG · SSE 实时推理流 · HITL 草案审批",
    render: renderAssistantView,
  },
  schedule: {
    title: "教室排课看板",
    subtitle: "4 套房教室 × 5 个标准槽位（午/晚饭禁排带） · PostgreSQL GiST 防撞 · OR-Tools 智能批量排课",
    render: renderScheduleView,
  },
  resources: {
    title: "资源与人员管理台",
    subtitle: "教室资产动态配置 · 兼职阶梯/专业固定课酬策略 · 学生档案管理",
    render: renderResourcesView,
  },
  finance: {
    title: "财务与补进度中心",
    subtitle: "Decimal 双边精确结算 · 家长微信对账单 · 账单收款与红冲作废 (Void) · 待补进度追踪",
    render: renderFinanceView,
  },
  knowledge: {
    title: "制度知识库 (RAG) & MCP 生态",
    subtitle: "Markdown 结构化切片 · Dense + BM25 + RRF 混合检索 · 标准 MCP Server · Multi-Agent 路由矩阵",
    render: renderKnowledgeView,
  },
  observability: {
    title: "审计与 Agent 监控面板",
    subtitle: "LLM 推理延迟与 Token 消耗 · Tool 调用分布 · RBAC 权限拦截与操作审计日志",
    render: renderObservabilityView,
  },
};

let activeViewKey = "assistant";

export function switchView(viewKey) {
  const target = VIEW_META[viewKey] ? viewKey : "assistant";
  activeViewKey = target;
  window.location.hash = target;

  document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === target);
  });

  const meta = VIEW_META[target];
  document.getElementById("topbar-title").textContent = meta.title;
  document.getElementById("topbar-subtitle").textContent = meta.subtitle;

  const root = document.getElementById("view-root");
  root.innerHTML = "";
  meta.render(root, { switchView });
  refreshPendingDraftBadge();
}

function syncRoleUI() {
  const role = getCurrentRole();
  document.getElementById("role-btn-admin")?.classList.toggle("active", role === "admin");
  document.getElementById("role-btn-teacher")?.classList.toggle("active", role === "teacher");
}

function initGlobalEvents() {
  document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.querySelectorAll(".role-switcher .role-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextRole = btn.dataset.role;
      if (nextRole === getCurrentRole()) return;
      setCurrentRole(nextRole);
      syncRoleUI();
      if (nextRole === "teacher") {
        showToast("已切换为「任课老师」视角 (X-User-Role: teacher)：可查课表/点名/报修/对话，管理与财务写操作将被 403 拦截", "warning", 4500);
      } else {
        showToast("已切换为「管理员 (姑姑)」视角 (X-User-Role: admin)：拥有全量审批、排课与财务结算权限", "success", 3200);
      }
      if (activeViewKey === "observability") {
        switchView("observability");
      }
    });
  });

  document.getElementById("modal-close-btn")?.addEventListener("click", closeModal);
  document.getElementById("modal-backdrop")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
  });
}

async function checkHealth() {
  const dot = document.getElementById("api-status-dot");
  const txt = document.getElementById("api-status-text");
  try {
    const res = await apiRequest("/health", { silentError: true });
    if (res.database === "offline") {
      dot?.classList.remove("online");
      if (txt) txt.textContent = "PG16 未连接 (请开 Docker)";
      showToast("检测到本地 PostgreSQL (5432) 未启动：请先打开 Docker Desktop 并运行 docker compose up -d", "warning", 6000);
    } else {
      dot?.classList.add("online");
      if (txt) txt.textContent = "PG16 · GiST 防撞已就绪";
    }
  } catch {
    dot?.classList.remove("online");
    if (txt) txt.textContent = "后端连接异常";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  syncRoleUI();
  initGlobalEvents();
  checkHealth();
  const initialHash = window.location.hash.replace("#", "");
  switchView(VIEW_META[initialHash] ? initialHash : "assistant");
});
