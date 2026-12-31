import { apiRequest, getAuthToken, getCurrentRole, loginAsRole } from "../api.js?v=5.0.1";
import { syncRoleUI } from "../app.js?v=5.0.1";
import { escapeHtml, showToast } from "../utils.js?v=5.0.1";

function actionBadgeClass(action) {
  if (
    action.includes("denied") ||
    action.includes("blocked") ||
    action.includes("security") ||
    action.includes("void") ||
    action.includes("delete") ||
    action.includes("cancel")
  ) {
    return "badge-red";
  }
  if (action.includes("confirm") || action.includes("pay") || action.includes("create") || action.includes("login")) {
    return "badge-green";
  }
  return "badge-blue";
}

const AGENT_ROLE_LABELS = {
  knowledge_agent: "制度与查询专员",
  scheduling_agent: "排课与调度专家",
  finance_agent: "财务与考勤专员",
  general_coordinator: "跨域协同专家",
  security_guardrail: "输入安全护栏",
};

function agentRoleBadge(roleName) {
  const key = roleName || "general_coordinator";
  const label = AGENT_ROLE_LABELS[key] || key;
  const cls =
    key === "knowledge_agent"
      ? "badge-purple"
      : key === "scheduling_agent"
      ? "badge-blue"
      : key === "finance_agent"
      ? "badge-green"
      : key === "security_guardrail"
      ? "badge-red"
      : "badge-slate";
  return `<span class="badge ${cls}" title="${escapeHtml(key)}">${escapeHtml(label)}</span>`;
}

export async function renderObservabilityView(container) {
  const [metrics, auditData] = await Promise.all([
    apiRequest("/observability/llm-metrics", { params: { limit: 30 } }),
    apiRequest("/audit-logs", { params: { limit: 60 } }),
  ]);

  const logs = auditData.logs || [];
  const distEntries = Object.entries(metrics.tool_usage_distribution || {});
  const maxToolCount = distEntries.length > 0 ? Math.max(...distEntries.map(([, c]) => c)) : 1;
  const roleEntries = Object.entries(metrics.agent_role_distribution || {});
  const maxRoleCount = roleEntries.length > 0 ? Math.max(...roleEntries.map(([, c]) => c)) : 1;
  const role = getCurrentRole();
  const hasJwt = Boolean(getAuthToken());

  container.innerHTML = `
    <div class="page-pad">
      <!-- JWT 身份与 RBAC 越权演练横幅 -->
      <div class="card" style="margin-bottom:18px;background:${role === "teacher" ? "var(--warning-soft)" : "var(--bg-surface)"};border-color:${role === "teacher" ? "var(--warning-border)" : "var(--border)"};">
        <div class="card-body" style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;">
          <div>
            <div style="font-size:13.75px;font-weight:700;color:var(--text-primary);">
              RBAC 权限与安全审计演练台 · 当前身份 <code>${escapeHtml(role)}</code> · 鉴权方式 <code>${hasJwt ? "Authorization: Bearer (HS256 JWT)" : "X-User-Role 兼容"}</code>
            </div>
            <div style="font-size:12.5px;color:var(--text-secondary);margin-top:3px;">
              管理员 (admin) 具备排课落库、草案拍板、财务出账与红冲权限；任课老师 (teacher) 调用敏感写接口将被 <code>403 Forbidden</code> 拦截并写入审计台账。
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-sm" id="obs-toggle-role-btn">
              切换为「${role === "admin" ? "任课老师" : "管理员"}」并签发 JWT
            </button>
            <button class="btn btn-sm btn-warning" id="obs-test-rbac-btn">
              模拟越权红冲测试 403
            </button>
            <button class="btn btn-sm btn-primary" id="obs-refresh-btn">刷新监控数据</button>
          </div>
        </div>
      </div>

      <!-- 4 张核心 LLMOps & FinOps KPI 卡（单行平衡布局） -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">LLM 累计推理调用</div>
          <div class="kpi-value">${metrics.total_calls} 次</div>
          <div class="kpi-sub">错误 ${metrics.error_count} 次 · 审计 ${logs.length} 条</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">首字延迟 TTFT (均值)</div>
          <div class="kpi-value">${metrics.avg_ttft_ms ?? 0} ms</div>
          <div class="kpi-sub">流式首包响应时间</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">端到端延迟 (均值 / P95)</div>
          <div class="kpi-value">${metrics.avg_latency_ms} / ${metrics.p95_latency_ms ?? 0} ms</div>
          <div class="kpi-sub">AsyncOpenAI 流式异步采集</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Token 消耗与估算成本</div>
          <div class="kpi-value">${metrics.total_tokens.toLocaleString()}</div>
          <div class="kpi-sub">$${Number(metrics.total_estimated_cost_usd || 0).toFixed(5)} USD · In ${metrics.total_prompt_tokens.toLocaleString()} / Out ${metrics.total_completion_tokens.toLocaleString()}</div>
        </div>
      </div>

      <!-- 中部双栏：专家路由分布 + Tool 频次 | 最近 LLM Trace 遥测明细 -->
      <div class="obs-grid">
        <div style="display:flex;flex-direction:column;gap:16px;">
          <div class="card">
            <div class="card-header">
              <span class="card-title">分域路由分布 (Router Distribution)</span>
            </div>
            <div class="card-body">
              ${
                roleEntries.length === 0
                  ? `<p style="color:var(--text-muted);font-size:13px;">暂无路由统计，前往「教务助手」发起对话后自动记录。</p>`
                  : roleEntries
                      .map(([roleKey, count]) => {
                        const pct = Math.max(8, Math.round((count / maxRoleCount) * 100));
                        const lbl = AGENT_ROLE_LABELS[roleKey] || roleKey;
                        return `
                          <div class="bar-row">
                            <div class="bar-label" title="${escapeHtml(roleKey)}">${escapeHtml(lbl)}</div>
                            <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:#a5b4fc;"></div></div>
                            <div class="bar-count">${count} 次</div>
                          </div>
                        `;
                      })
                      .join("")
              }
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <span class="card-title">确定性工具调用频次</span>
            </div>
            <div class="card-body">
              ${
                distEntries.length === 0
                  ? `<p style="color:var(--text-muted);font-size:13px;">暂无 Tool 调用记录。</p>`
                  : distEntries
                      .map(([toolName, count]) => {
                        const pct = Math.max(6, Math.round((count / maxToolCount) * 100));
                        return `
                          <div class="bar-row">
                            <div class="bar-label" title="${escapeHtml(toolName)}">${escapeHtml(toolName)}</div>
                            <div class="bar-track"><div class="bar-fill" style="width:${pct}%;"></div></div>
                            <div class="bar-count">${count} 次</div>
                          </div>
                        `;
                      })
                      .join("")
              }
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-header">
            <span class="card-title">LLM 推理链路与 Span 遥测 (llm_call_logs)</span>
          </div>
          <div class="table-wrap" style="max-height:400px;overflow-y:auto;">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Trace</th>
                  <th>路由角色</th>
                  <th>TTFT / 总耗时</th>
                  <th>Tokens</th>
                  <th>工具链</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                ${
                  (metrics.recent_calls || []).length === 0
                    ? `<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:22px;">暂无 LLM 调用记录</td></tr>`
                    : metrics.recent_calls
                        .map(
                          (c) => `
                      <tr>
                        <td>
                          <code>${escapeHtml(c.trace_id || `#${c.id}`)}</code>
                          ${Array.isArray(c.spans) && c.spans.length ? `<div style="font-size:10.5px;color:var(--text-muted);">${c.spans.length} spans</div>` : ""}
                        </td>
                        <td>${agentRoleBadge(c.agent_role)}</td>
                        <td>
                          <strong>${c.ttft_ms != null ? `${c.ttft_ms} ms` : "—"}</strong>
                          <span style="color:var(--text-muted);"> / ${c.latency_ms} ms</span>
                        </td>
                        <td>${c.prompt_tokens} / ${c.completion_tokens}</td>
                        <td>${
                          Array.isArray(c.tool_calls) && c.tool_calls.length
                            ? c.tool_calls.map((t) => `<code>${escapeHtml(t)}</code>`).join(" ")
                            : `<span style="color:var(--text-muted);">直接回复</span>`
                        }</td>
                        <td><span class="badge ${c.status === "success" ? "badge-green" : c.status === "aborted" ? "badge-amber" : "badge-red"}">${escapeHtml(c.status)}</span></td>
                      </tr>
                    `
                        )
                        .join("")
                }
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- 底部：全机构关键操作与安全审计台账 -->
      <div class="card">
        <div class="card-header">
          <span class="card-title">关键业务与安全审计台账 (audit_logs)</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>ID</th>
                <th>时间</th>
                <th>操作者</th>
                <th>动作标识</th>
                <th>资源对象</th>
                <th>摘要</th>
              </tr>
            </thead>
            <tbody>
              ${
                logs.length === 0
                  ? `<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:24px;">暂无审计日志记录</td></tr>`
                  : logs
                      .map(
                        (l) => `
                    <tr>
                      <td>#${l.id}</td>
                      <td><code style="font-size:11.5px;">${escapeHtml((l.created_at || "").replace("T", " ").slice(0, 19))}</code></td>
                      <td><span class="badge ${l.actor_role === "admin" ? "badge-slate" : l.actor_role === "system" ? "badge-red" : "badge-amber"}">${escapeHtml(l.actor_role)}</span></td>
                      <td><span class="badge ${actionBadgeClass(l.action)}">${escapeHtml(l.action)}</span></td>
                      <td><code>${escapeHtml(l.resource_type)}${l.resource_id ? `#${escapeHtml(l.resource_id)}` : ""}</code></td>
                      <td>${escapeHtml(l.summary)}</td>
                    </tr>
                  `
                      )
                      .join("")
              }
            </tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  container.querySelector("#obs-refresh-btn")?.addEventListener("click", () => {
    renderObservabilityView(container);
  });

  container.querySelector("#obs-toggle-role-btn")?.addEventListener("click", async () => {
    const next = getCurrentRole() === "admin" ? "teacher" : "admin";
    await loginAsRole(next);
    syncRoleUI();
    renderObservabilityView(container);
  });

  container.querySelector("#obs-test-rbac-btn")?.addEventListener("click", async () => {
    if (getCurrentRole() !== "teacher") {
      await loginAsRole("teacher", { silent: true });
      syncRoleUI();
    }
    try {
      await apiRequest("/bills/999999/void", { method: "POST" });
    } catch {
      // toast handled by apiRequest
    }
    await renderObservabilityView(container);
    showToast("审计台账已刷新出 rbac.denied 越权拦截记录", "info");
  });
}
