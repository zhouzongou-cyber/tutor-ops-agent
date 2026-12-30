import { apiRequest, getAuthToken, getCurrentRole, loginAsRole, refreshPendingDraftBadge } from "./api.js?v=4.0.1";
import { closeModal, showToast } from "./utils.js?v=4.0.1";
import { renderAssistantView } from "./views/assistant.js?v=4.0.1";
import { renderScheduleView } from "./views/schedule.js?v=4.0.1";
import { renderResourcesView } from "./views/resources.js?v=4.0.1";
import { renderFinanceView } from "./views/finance.js?v=4.0.1";
import { renderKnowledgeView } from "./views/knowledge.js?v=4.0.1";
import { renderObservabilityView } from "./views/observability.js?v=4.0.1";

const VIEW_META = {
  assistant: {
    title: "教务助手",
    subtitle: "分域工具路由 · 混合检索 RAG · OWASP 安全护栏 · HITL 人工审批",
    render: renderAssistantView,
  },
  schedule: {
    title: "排课看板",
    subtitle: "4 套房教室 × 5 槽位 · PostgreSQL GiST 防撞 · OR-Tools 批量求解与 CSV 导出",
    render: renderScheduleView,
  },
  resources: {
    title: "教室与人员",
    subtitle: "教室资产配置 · 兼职阶梯 / 专业固定课酬策略 · 学生档案维护",
    render: renderResourcesView,
  },
  finance: {
    title: "财务与补进度",
    subtitle: "Decimal 精确结算 · 家长微信对账单 · 账单收款与红冲作废 · 待补进度追踪",
    render: renderFinanceView,
  },
  knowledge: {
    title: "制度库与 MCP",
    subtitle: "Markdown 切片 · 混合检索与拒答门控 · Streamable HTTP MCP (/mcp)",
    render: renderKnowledgeView,
  },
  observability: {
    title: "观测与审计",
    subtitle: "TTFT 首字延迟 · P95 耗时 · 预估成本 · 专家路由分布与 RBAC 安全审计",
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

export function syncRoleUI() {
  const role = getCurrentRole();
  document.getElementById("role-btn-admin")?.classList.toggle("active", role === "admin");
  document.getElementById("role-btn-teacher")?.classList.toggle("active", role === "teacher");
  const authPill = document.getElementById("auth-method-pill");
  if (authPill) {
    const hasJwt = Boolean(getAuthToken());
    authPill.textContent = hasJwt ? "JWT Bearer" : "Header 兼容";
    authPill.classList.toggle("jwt-active", hasJwt);
  }
}

function initGlobalEvents() {
  document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.querySelectorAll(".role-switcher .role-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const nextRole = btn.dataset.role;
      if (nextRole === getCurrentRole() && getAuthToken()) return;
      const res = await loginAsRole(nextRole);
      syncRoleUI();
      const tag = res.auth_method === "jwt" ? "已签发新 JWT" : "兼容模式";
      if (nextRole === "teacher") {
        showToast(`已切换为「任课老师」身份（${tag}）：管理与财务敏感写操作将触发 403 拦截并写入审计台账`, "warning", 4400);
      } else {
        showToast(`已切换为「管理员 (姑姑)」身份（${tag}）：具备全量排课、审批与财务结算权限`, "success", 3200);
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
      if (txt) txt.textContent = "PG16 未连接（请启动 Docker）";
      showToast("检测到本地 PostgreSQL (5432) 未启动：请先打开 Docker Desktop 并运行 docker compose up -d", "warning", 6000);
    } else {
      dot?.classList.add("online");
      const cpTag = res.checkpointer === "postgres" ? "PG检查点" : "内存检查点";
      const redisTag = res.redis === "online" ? "Redis7" : "本地锁";
      if (txt) txt.textContent = `PG16 · ${cpTag} · ${redisTag}`;
    }
  } catch {
    dot?.classList.remove("online");
    if (txt) txt.textContent = "后端连接异常";
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  initGlobalEvents();
  // 首次加载自动通过 /api/v1/auth/login 签发真实 JWT Bearer Token
  if (!getAuthToken()) {
    await loginAsRole(getCurrentRole(), { silent: true });
  }
  syncRoleUI();
  checkHealth();
  const initialHash = window.location.hash.replace("#", "");
  switchView(VIEW_META[initialHash] ? initialHash : "assistant");
});
