import { showToast } from "./utils.js?v=5.0.1";

const API_PREFIX = "/api/v1";
const ROLE_KEY = "tutor_ops_active_role";
const TOKEN_KEY = "tutor_ops_jwt_token";
const USER_KEY = "tutor_ops_user_info";

const DEMO_CREDENTIALS = {
  admin: { username: "admin", password: "admin123" },
  teacher: { username: "teacher", password: "teacher123" },
};

let currentRole = localStorage.getItem(ROLE_KEY) === "teacher" ? "teacher" : "admin";
let accessToken = localStorage.getItem(TOKEN_KEY) || "";
let currentUser = (() => {
  try {
    return JSON.parse(localStorage.getItem(USER_KEY) || "null");
  } catch {
    return null;
  }
})();
const roleListeners = new Set();

export function getCurrentRole() {
  return currentRole;
}

export function getAuthToken() {
  return accessToken;
}

export function getAuthUser() {
  return currentUser || { username: currentRole, role: currentRole, name: currentRole === "admin" ? "教务管理员(姑姑)" : "任课老师" };
}

export function setCurrentRole(role) {
  currentRole = role === "teacher" ? "teacher" : "admin";
  localStorage.setItem(ROLE_KEY, currentRole);
  roleListeners.forEach((fn) => fn(currentRole));
}

export function logoutSession() {
  accessToken = "";
  currentUser = null;
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

export async function loginWithCredentials(username, password) {
  const resp = await fetch(`${API_PREFIX}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data?.error || `登录失败 (HTTP ${resp.status})`);
  }
  accessToken = data.access_token || "";
  currentUser = data.user || null;
  localStorage.setItem(TOKEN_KEY, accessToken);
  if (currentUser) {
    localStorage.setItem(USER_KEY, JSON.stringify(currentUser));
  }
  setCurrentRole(data.user?.role || "admin");
  return { ok: true, auth_method: "jwt", user: currentUser };
}

export async function loginAsRole(role, { silent = false } = {}) {
  const targetRole = role === "teacher" ? "teacher" : "admin";
  const cred = DEMO_CREDENTIALS[targetRole];
  try {
    return await loginWithCredentials(cred.username, cred.password);
  } catch {
    accessToken = "";
    localStorage.removeItem(TOKEN_KEY);
    setCurrentRole(targetRole);
    if (!silent) {
      showToast("JWT 登录暂不可用，已切至本地兼容头模式", "warning", 3200);
    }
    return { ok: false, auth_method: "header" };
  }
}

export function onRoleChange(fn) {
  roleListeners.add(fn);
  return () => roleListeners.delete(fn);
}

function buildAuthHeaders(extra = {}) {
  const headers = { ...extra, "X-User-Role": currentRole };
  if (accessToken) {
    // 使用专用头传递 HS256 JWT，避免阿里云魔搭等云网关覆盖标准 Authorization 请求头
    headers["X-TutorOps-Token"] = accessToken;
  }
  return headers;
}

export async function apiRequest(path, { method = "GET", body = undefined, params = undefined, silentError = false } = {}) {
  let url = path.startsWith("http") || path.startsWith("/health") || path === "/mcp"
    ? path
    : `${API_PREFIX}${path}`;
  if (params) {
    const usp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") usp.set(k, String(v));
    });
    const qs = usp.toString();
    if (qs) url += (url.includes("?") ? "&" : "?") + qs;
  }

  const headers = buildAuthHeaders(body !== undefined ? { "Content-Type": "application/json" } : {});

  const resp = await fetch(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  let data = null;
  const contentType = resp.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    data = await resp.json();
  } else {
    const txt = await resp.text();
    data = txt ? { message: txt } : {};
  }

  if (!resp.ok) {
    if (resp.status === 401 && accessToken && method === "GET") {
      const reauth = await loginAsRole(currentRole, { silent: true });
      if (reauth.ok) {
        return apiRequest(path, { method, body, params, silentError });
      }
    }
    const msg = data?.error || (typeof data?.detail === "string" ? data.detail : null) || `请求失败 (HTTP ${resp.status})`;
    if (!silentError) {
      if (resp.status === 403) {
        showToast(`权限拦截 (403)：${msg}（已记入审计台账）`, "warning", 4600);
      } else {
        showToast(msg, "error", 4400);
      }
    }
    const err = new Error(msg);
    err.status = resp.status;
    err.payload = data;
    throw err;
  }

  return data;
}

export async function streamAgentChat({ message, thread_id, onEvent, signal }) {
  const resp = await fetch(`${API_PREFIX}/agent/chat/stream`, {
    method: "POST",
    headers: buildAuthHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ message, thread_id }),
    signal,
  });

  if (!resp.ok || !resp.body) {
    let msg = `流式请求失败 (HTTP ${resp.status})`;
    try {
      const errJson = await resp.json();
      msg = errJson?.error || msg;
    } catch {
      // ignore
    }
    throw new Error(msg);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let sepIdx;
    while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
      const rawFrame = buffer.slice(0, sepIdx);
      buffer = buffer.slice(sepIdx + 2);

      let eventName = "message";
      const dataLines = [];
      for (const line of rawFrame.split("\n")) {
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim());
        }
      }
      if (dataLines.length > 0) {
        const rawJson = dataLines.join("\n");
        try {
          const parsed = JSON.parse(rawJson);
          onEvent(eventName, parsed);
        } catch {
          onEvent(eventName, { raw: rawJson });
        }
      }
    }
  }
}

export async function refreshPendingDraftBadge() {
  try {
    const drafts = await apiRequest("/drafts", { params: { status: "pending" }, silentError: true });
    const badge = document.getElementById("nav-draft-badge");
    if (!badge) return;
    if (Array.isArray(drafts) && drafts.length > 0) {
      badge.textContent = String(drafts.length);
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }
  } catch {
    // ignore
  }
}
