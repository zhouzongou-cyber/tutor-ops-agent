import {
  apiRequest,
  getAuthToken,
  getAuthUser,
  getCurrentRole,
  loginAsRole,
  loginWithCredentials,
  logoutSession,
  refreshPendingDraftBadge,
} from "./api.js?v=5.0.0";
import { initCopilot, toggleCopilotDrawer } from "./copilot.js?v=5.0.0";
import { closeModal, showToast } from "./utils.js?v=5.0.0";
import { renderDashboardView } from "./views/dashboard.js?v=5.0.0";
import { renderAssistantView } from "./views/assistant.js?v=5.0.0";
import { renderScheduleView } from "./views/schedule.js?v=5.0.0";
import { renderResourcesView } from "./views/resources.js?v=5.0.0";
import { renderFinanceView } from "./views/finance.js?v=5.0.0";
import { renderKnowledgeView } from "./views/knowledge.js?v=5.0.0";
import { renderObservabilityView } from "./views/observability.js?v=5.0.0";

const VIEW_META = {
  dashboard: {
    title: "今日工作台",
    subtitle: "今日实时排课、待办审批与校区经营总览",
    render: renderDashboardView,
  },
  schedule: {
    title: "排课看板",
    subtitle: "4 套房教室 × 5 槽位 · PostgreSQL GiST 防撞 · OR-Tools 批量求解与 CSV 导出",
    render: renderScheduleView,
  },
  resources: {
    title: "教室与人员",
    subtitle: "教室资产 · 课酬策略 · 学生档案 · Excel / CSV 批量导入",
    render: renderResourcesView,
  },
  finance: {
    title: "财务与补进度",
    subtitle: "Decimal 精确结算 · 家长微信对账单 · 账单收款与红冲作废",
    render: renderFinanceView,
  },
  assistant: {
    title: "全屏 AI 对话",
    subtitle: "完整多轮会话记录 · 工具执行入参出参追踪 · HITL 人工审批",
    render: renderAssistantView,
  },
  knowledge: {
    title: "制度库与 MCP",
    subtitle: "混合检索 RAG · 超纲拒答门控 · Streamable HTTP MCP (/mcp)",
    render: renderKnowledgeView,
  },
  observability: {
    title: "观测与审计",
    subtitle: "TTFT 首字延迟 · P95 耗时 · 成本估算 · 路由分布与安全审计台账",
    render: renderObservabilityView,
  },
};

let activeViewKey = "dashboard";

export function switchView(viewKey) {
  const target = VIEW_META[viewKey] ? viewKey : "dashboard";
  activeViewKey = target;
  window.location.hash = target;

  document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === target);
  });

  // 全屏 AI 对话页自动收起右侧副驾驶，避免出现两个聊天框
  if (target === "assistant") {
    toggleCopilotDrawer(false);
  }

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
  const user = getAuthUser();
  document.getElementById("role-btn-admin")?.classList.toggle("active", role === "admin");
  document.getElementById("role-btn-teacher")?.classList.toggle("active", role === "teacher");

  const authPill = document.getElementById("auth-method-pill");
  if (authPill) {
    const hasJwt = Boolean(getAuthToken());
    authPill.textContent = hasJwt ? "JWT" : "COMPAT";
    authPill.classList.toggle("jwt-active", hasJwt);
  }
  const userLbl = document.getElementById("sidebar-user-label");
  if (userLbl) {
    userLbl.textContent = user?.name || (role === "admin" ? "管理员 (姑姑)" : "任课老师");
  }
}

function showLoginOverlay(show) {
  const overlay = document.getElementById("login-overlay");
  if (!overlay) return;
  overlay.classList.toggle("hidden", !show);
}

function initLoginFlow() {
  const form = document.getElementById("login-form");
  const submitBtn = document.getElementById("login-submit-btn");

  async function completeLogin(username, password) {
    if (submitBtn) submitBtn.disabled = true;
    try {
      const res = await loginWithCredentials(username, password);
      syncRoleUI();
      showLoginOverlay(false);
      showToast(`欢迎回来，${res.user?.name || username}（已签发 HS256 JWT）`, "success");
      switchView(activeViewKey);
    } catch (err) {
      showToast(err.message || "账号或密码错误", "error");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  }

  form?.addEventListener("submit", (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    completeLogin(String(fd.get("username") || "").trim(), String(fd.get("password") || ""));
  });

  document.getElementById("quick-login-admin")?.addEventListener("click", () => {
    completeLogin("admin", "admin123");
  });
  document.getElementById("quick-login-teacher")?.addEventListener("click", () => {
    completeLogin("teacher", "teacher123");
  });
  document.getElementById("open-login-btn")?.addEventListener("click", () => {
    logoutSession();
    syncRoleUI();
    showLoginOverlay(true);
  });
}

function initGlobalEvents() {
  document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.getElementById("toggle-copilot-btn")?.addEventListener("click", () => {
    toggleCopilotDrawer();
  });

  document.querySelectorAll(".role-switcher .role-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const nextRole = btn.dataset.role;
      if (nextRole === getCurrentRole() && getAuthToken()) return;
      const res = await loginAsRole(nextRole);
      syncRoleUI();
      const tag = res.auth_method === "jwt" ? "已签发新 JWT" : "兼容模式";
      if (nextRole === "teacher") {
        showToast(`已切换为「任课老师」身份（${tag}）：敏感写操作将触发 403 审计拦截`, "warning", 4200);
      } else {
        showToast(`已切换为「管理员 (姑姑)」身份（${tag}）：全权限已解锁`, "success", 3000);
      }
      if (activeViewKey === "observability" || activeViewKey === "dashboard") {
        switchView(activeViewKey);
      }
    });
  });

  document.getElementById("modal-close-btn")?.addEventListener("click", closeModal);
  document.getElementById("modal-backdrop")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      toggleCopilotDrawer();
    }
  });
}

async function checkHealth() {
  const dot = document.getElementById("api-status-dot");
  const txt = document.getElementById("api-status-text");
  try {
    const res = await apiRequest("/health", { silentError: true });
    if (res.database === "offline") {
      dot?.classList.remove("online");
      if (txt) txt.textContent = "PG16 未连接";
    } else {
      dot?.classList.add("online");
      const redisTag = res.redis === "online" ? "Redis7" : "本地锁";
      if (txt) txt.textContent = `PG16 · ${redisTag} · /mcp`;
    }
  } catch {
    dot?.classList.remove("online");
    if (txt) txt.textContent = "后端连接异常";
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  initGlobalEvents();
  initLoginFlow();
  initCopilot({
    onDataMutated: () => {
      if (activeViewKey === "dashboard" || activeViewKey === "schedule") {
        switchView(activeViewKey);
      }
    },
  });

  // 默认自动签发演示 JWT，同时保留左下角「切换账号」随时打开真实登录页
  if (!getAuthToken()) {
    await loginAsRole(getCurrentRole(), { silent: true });
  }
  syncRoleUI();
  checkHealth();

  // 窄屏默认收起右侧副驾驶，宽屏默认展开配合首页工作台使用
  if (window.innerWidth < 1160) {
    toggleCopilotDrawer(false);
  }

  const initialHash = window.location.hash.replace("#", "");
  switchView(VIEW_META[initialHash] ? initialHash : "dashboard");
});
