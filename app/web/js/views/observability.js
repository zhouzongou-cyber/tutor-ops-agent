import { apiRequest, getCurrentRole, setCurrentRole } from "../api.js";
import { escapeHtml, showToast } from "../utils.js";

function actionBadgeClass(action) {
  if (action.includes("denied") || action.includes("void") || action.includes("delete") || action.includes("cancel")) {
    return "badge-red";
  }
  if (action.includes("confirm") || action.includes("pay") || action.includes("create")) {
    return "badge-green";
  }
  return "badge-blue";
}

export async function renderObservabilityView(container) {
  const [metrics, auditData] = await Promise.all([
    apiRequest("/observability/llm-metrics", { params: { limit: 30 } }),
    apiRequest("/audit-logs", { params: { limit: 60 } }),
  ]);

  const logs = auditData.logs || [];
  const distEntries = Object.entries(metrics.tool_usage_distribution || {});
  const maxToolCount = distEntries.length > 0 ? Math.max(...distEntries.map(([, c]) => c)) : 1;
  const role = getCurrentRole();

  container.innerHTML = `
    <div class="page-pad">
      <!-- RBAC 权限拦截交互式演示横幅 -->
      <div class="card" style="margin-bottom:18px;background:${role === "teacher" ? "#fffbeb" : "#f8fafc"};border-color:${role === "teacher" ? "var(--warning-border)" : "var(--border)"};">
        <div class="card-body" style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;">
          <div>
            <div style="font-size:14px;font-weight:700;">
              🔐 RBAC 角色与越权拦截实时演练台 · 当前请求头：<code>X-User-Role: ${escapeHtml(role)}</code>
            </div>
            <div style="font-size:12.5px;color:var(--text-secondary);margin-top:3px;">
              管理员(admin)拥有排课落库、草案拍板、财务出账与红冲权限；任课老师(teacher)调用敏感写接口将被 <code>403 Forbidden</code> 拦截并自动写入下方审计日志。
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-sm" id="obs-toggle-role-btn">
              切换为「${role === "admin" ? "任课老师 (teacher)" : "管理员 (admin)"}」
            </button>
            <button class="btn btn-sm btn-warning" id="obs-test-rbac-btn">
              🧪 以当前角色模拟敏感操作验证权限
            </button>
            <button class="btn btn-sm btn-primary" id="obs-refresh-btn">↻ 刷新监控数据</button>
          </div>
        </div>
      </div>

      <!-- 4 张核心可观测性 KPI 卡 -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">LLM 累计推理调用</div>
          <div class="kpi-value">${metrics.total_calls} 次</div>
          <div class="kpi-sub">异常次数：${metrics.error_count} 次</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">LLM 平均端到端延迟</div>
          <div class="kpi-value">${metrics.avg_latency_ms} ms</div>
          <div class="kpi-sub">AsyncOpenAI 流式异步采集</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">累计 Token 消耗</div>
          <div class="kpi-value">${metrics.total_tokens.toLocaleString()}</div>
          <div class="kpi-sub">Prompt ${metrics.total_prompt_tokens.toLocaleString()} / Completion ${metrics.total_completion_tokens.toLocaleString()}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">关键操作审计记录</div>
          <div class="kpi-value">${logs.length} 条</div>
          <div class="kpi-sub">含越权拦截、红冲、审批全留痕</div>
        </div>
      </div>

      <!-- 中部双栏：Tool 调用分布 + 最近 LLM 调用明细 -->
      <div style="display:grid;grid-template-columns:1fr 1.35fr;gap:16px;margin-bottom:18px;align-items:start;">
        <div class="card">
          <div class="card-header">
            <span class="card-title">Agent Tool 调用频次分布</span>
          </div>
          <div class="card-body">
            ${
              distEntries.length === 0
                ? `<p style="color:var(--text-muted);font-size:13px;">暂无 Tool 调用记录，前往「AI 教务助手」发起对话后自动统计。</p>`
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

        <div class="card">
          <div class="card-header">
            <span class="card-title">最近 LLM 推理遥测日志 (llm_call_logs)</span>
          </div>
          <div class="table-wrap" style="max-height:310px;overflow-y:auto;">
            <table class="data-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Thread</th>
                  <th>延迟</th>
                  <th>Tokens (In/Out)</th>
                  <th>触发工具链</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                ${
                  (metrics.recent_calls || []).length === 0
                    ? `<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:20px;">暂无 LLM 调用记录</td></tr>`
                    : metrics.recent_calls
                        .map(
                          (c) => `
                      <tr>
                        <td>#${c.id}</td>
                        <td><code>${escapeHtml(c.thread_id)}</code></td>
                        <td><strong>${c.latency_ms} ms</strong></td>
                        <td>${c.prompt_tokens} / ${c.completion_tokens}</td>
                        <td>${
                          Array.isArray(c.tool_calls) && c.tool_calls.length
                            ? c.tool_calls.map((t) => `<code>${escapeHtml(t)}</code>`).join(" ")
                            : `<span style="color:var(--text-muted);">直接回复</span>`
                        }</td>
                        <td><span class="badge ${c.status === "success" ? "badge-green" : "badge-red"}">${escapeHtml(c.status)}</span></td>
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

      <!-- 底部：全机构关键操作与权限审计台账 -->
      <div class="card">
        <div class="card-header">
          <span class="card-title">关键业务与安全审计日志 (audit_logs)</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>审计 ID</th>
                <th>时间</th>
                <th>操作者角色</th>
                <th>动作标识 (action)</th>
                <th>资源对象</th>
                <th>操作摘要</th>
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
                      <td><span class="badge ${l.actor_role === "admin" ? "badge-slate" : "badge-amber"}">${escapeHtml(l.actor_role)}</span></td>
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

  container.querySelector("#obs-toggle-role-btn")?.addEventListener("click", () => {
    const next = getCurrentRole() === "admin" ? "teacher" : "admin";
    setCurrentRole(next);
    document.getElementById("role-btn-admin")?.classList.toggle("active", next === "admin");
    document.getElementById("role-btn-teacher")?.classList.toggle("active", next === "teacher");
    renderObservabilityView(container);
  });

  container.querySelector("#obs-test-rbac-btn")?.addEventListener("click", async () => {
    if (getCurrentRole() !== "teacher") {
      setCurrentRole("teacher");
      document.getElementById("role-btn-admin")?.classList.remove("active");
      document.getElementById("role-btn-teacher")?.classList.add("active");
    }
    try {
      // 以 teacher 视角请求管理员专属财务红冲接口，在进入业务查询前即被 require_admin 403 拦截并写入 audit_logs
      await apiRequest("/bills/999999/void", { method: "POST" });
    } catch {
      // toast 已由 apiRequest 自动展示
    }
    await renderObservabilityView(container);
    showToast("下方审计表已实时刷新出 rbac.denied 越权拦截记录！", "info");
  });
}
