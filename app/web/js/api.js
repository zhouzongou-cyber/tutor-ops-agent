import { showToast } from "./utils.js?v=4.0.1";

const API_PREFIX = "/api/v1";
const ROLE_KEY = "tutor_ops_active_role";
const TOKEN_KEY = "tutor_ops_jwt_token";

const DEMO_CREDENTIALS = {
  admin: { username: "admin", password: "admin123" },
  teacher: { username: "teacher", password: "teacher123" },
};

let currentRole = localStorage.getItem(ROLE_KEY) === "teacher" ? "teacher" : "admin";
let accessToken = localStorage.getItem(TOKEN_KEY) || "";
const roleListeners = new Set();

export function getCurrentRole() {
  return currentRole;
}

export function getAuthToken() {
  return accessToken;
}

export function setCurrentRole(role) {
  currentRole = role === "teacher" ? "teacher" : "admin";
  localStorage.setItem(ROLE_KEY, currentRole);
  roleListeners.forEach((fn) => fn(currentRole));
}

export async function loginAsRole(role, { silent = false } = {}) {
  const targetRole = role === "teacher" ? "teacher" : "admin";
  const cred = DEMO_CREDENTIALS[targetRole];
  try {
    const resp = await fetch(`${API_PREFIX}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cred),
    });
    if (resp.ok) {
      const data = await resp.json();
      accessToken = data.access_token || "";
      if (accessToken) {
        localStorage.setItem(TOKEN_KEY, accessToken);
      }
      setCurrentRole(data.user?.role || targetRole);
      return { ok: true, auth_method: "jwt", user: data.user };
    }
  } catch {
    // 降级保留本地角色
  }
  accessToken = "";
  localStorage.removeItem(TOKEN_KEY);
  setCurrentRole(targetRole);
  if (!silent) {
    showToast("JWT 登录接口暂不可用，已切至本地兼容头模式", "warning", 3200);
  }
  return { ok: false, auth_method: "header" };
}

export function onRoleChange(fn) {
  roleListeners.add(fn);
  return () => roleListeners.delete(fn);
}

function buildAuthHeaders(extra = {}) {
  const headers = { ...extra };
  if (accessToken) {
    headers["Authorization"] = `Bearer ${accessToken}`;
  } else {
    headers["X-User-Role"] = currentRole;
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
    // 若本地缓存的旧 JWT 过期或服务端重启更换密钥，静默自动续签一次仅用于 GET
    if (resp.status === 401 && accessToken && method === "GET") {
      const reauth = await loginAsRole(currentRole, { silent: true });
      if (reauth.ok) {
        return apiRequest(path, { method, body, params, silentError });
      }
    }
    const msg = data?.error || (typeof data?.detail === "string" ? data.detail : null) || `请求失败 (HTTP ${resp.status})`;
    if (!silentError) {
      if (resp.status === 403) {
        showToast(`权限拦截 (403)：${msg}（已写入审计台账）`, "warning", 4600);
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

/**
 * 基于 fetch ReadableStream 的 POST SSE 流式解析客户端（携带 Bearer JWT）
 */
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
    // ignore background badge refresh error
  }
}
