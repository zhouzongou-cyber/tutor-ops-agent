import { apiRequest, refreshPendingDraftBadge } from "../api.js?v=5.0.0";
import { sendCopilotPrompt } from "../copilot.js?v=5.0.0";
import { escapeHtml } from "../utils.js?v=5.0.0";
import { createHitlDraftCardElement } from "./assistant.js?v=5.0.0";

export async function renderDashboardView(container, { switchView } = {}) {
  container.innerHTML = `<div class="page-pad"><div style="color:var(--text-muted);padding:32px;text-align:center;">正在加载今日教务经营数据...</div></div>`;

  let data;
  try {
    data = await apiRequest("/dashboard/summary");
  } catch (err) {
    container.innerHTML = `<div class="page-pad"><div class="card"><div class="card-body" style="color:var(--danger);">加载失败：${escapeHtml(err.message)}</div></div></div>`;
    return;
  }

  const m = data.metrics || {};
  const sessions = data.today_sessions || [];
  const drafts = data.pending_drafts || [];
  const catchups = data.pending_catchups || [];
  const brokenRooms = m.broken_rooms || [];

  container.innerHTML = `
    <div class="page-pad">
      ${
        brokenRooms.length > 0
          ? `<div class="price-alert-banner" style="margin:0 0 14px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
               <span>设备告警：教室 <code>${escapeHtml(brokenRooms.join("、"))}</code> 当前处于空调故障停排状态，已自动移出排课候选池。</span>
               <button class="btn btn-sm btn-warning" id="dash-fix-ac-btn">让 AI 评估影响课次</button>
             </div>`
          : ""
      }

      <!-- 4 张核心经营 KPI 卡 -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">今日排课总计</div>
          <div class="kpi-value">${m.today_sessions_count ?? 0} 节</div>
          <div class="kpi-sub">已完成考勤 ${m.today_completed_count ?? 0} 节 · ${m.total_classrooms ?? 0} 间教室在线</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">待管理员拍板审批</div>
          <div class="kpi-value" style="color:${(m.pending_drafts_count || 0) > 0 ? "var(--warning)" : "var(--success)"};">${m.pending_drafts_count ?? 0} 项</div>
          <div class="kpi-sub">所有写库提案须人工审批后原子落库</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">待补进度学员</div>
          <div class="kpi-value">${m.pending_catchups_count ?? 0} 条</div>
          <div class="kpi-sub">在读 ${m.total_students ?? 0} 名学生 · ${m.total_teachers ?? 0} 名老师</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">未结清学生账单</div>
          <div class="kpi-value">¥${escapeHtml(String(m.unpaid_amount_total || "0"))}</div>
          <div class="kpi-sub">待收账单 ${m.unpaid_bills_count ?? 0} 张 · 支持微信对账单</div>
        </div>
      </div>

      <!-- 主体双栏：今日实时课表清单 + 待审批快捷处理 & 待补进度 -->
      <div class="dash-grid">
        <div class="card">
          <div class="card-header">
            <span class="card-title">今日实时课表 (${escapeHtml(data.date)})</span>
            <div style="display:flex;gap:6px;">
              <button class="btn btn-sm" id="dash-go-schedule">打开完整矩阵</button>
              <button class="btn btn-sm btn-primary" id="dash-ask-empty">AI 查空教室</button>
            </div>
          </div>
          <div class="card-body">
            ${
              sessions.length === 0
                ? `<div style="text-align:center;padding:28px 12px;color:var(--text-muted);">
                     <div>今日暂无已排课次</div>
                     <div style="margin-top:10px;display:flex;justify-content:center;gap:8px;">
                       <button class="btn btn-sm btn-primary" id="dash-empty-schedule">前往排课看板排课</button>
                       <button class="btn btn-sm" id="dash-empty-ai">用 AI 副驾驶快速排课</button>
                     </div>
                   </div>`
                : sessions
                    .map(
                      (s) => `
                    <div class="session-row-card">
                      <div style="display:flex;align-items:center;gap:11px;min-width:0;">
                        <span class="session-time-pill">${escapeHtml(s.time_window)}</span>
                        <div style="min-width:0;">
                          <div style="font-size:13px;font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            <span>${escapeHtml(s.subject)}</span>
                            <span class="badge ${s.status === "completed" ? "badge-green" : "badge-blue"}">${s.status === "completed" ? "已结课" : "待上课"}</span>
                            <span class="badge badge-slate">${escapeHtml(s.classroom_code)}</span>
                          </div>
                          <div style="font-size:11.5px;color:var(--text-muted);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                            ${escapeHtml(s.teacher_name)} · 学生：${escapeHtml((s.students || []).map((x) => x.student_name).join("、") || "待分配")}
                          </div>
                        </div>
                      </div>
                      <div style="display:flex;gap:6px;flex-shrink:0;">
                        ${
                          s.status !== "completed"
                            ? `<button class="btn btn-sm dash-ai-reschedule-btn" data-prompt="${escapeHtml(`${s.teacher_name}老师今天 ${s.time_window} 在 ${s.classroom_code} 的${s.subject}课（课次#${s.id}）需要调课，请帮我给候选方案`)}">AI 调课</button>`
                            : ""
                        }
                      </div>
                    </div>
                  `
                    )
                    .join("")
            }
          </div>
        </div>

        <div style="display:flex;flex-direction:column;gap:14px;">
          <div class="card">
            <div class="card-header">
              <span class="card-title">待审批事项 (${drafts.length})</span>
              <button class="btn btn-sm" id="dash-refresh-btn">刷新</button>
            </div>
            <div class="card-body" id="dash-drafts-holder">
              ${
                drafts.length === 0
                  ? `<div style="color:var(--text-muted);font-size:12.5px;padding:12px 0;">当前没有待审批的排课或考勤草案。可在右侧 AI 副驾驶中直接发起调度指令。</div>`
                  : ""
              }
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <span class="card-title">课前待补进度提醒 (${catchups.length})</span>
              <button class="btn btn-sm" id="dash-go-finance">前往核销</button>
            </div>
            <div class="card-body">
              ${
                catchups.length === 0
                  ? `<div style="color:var(--text-muted);font-size:12.5px;">暂无历史缺课待补知识点。</div>`
                  : catchups
                      .map(
                        (c) => `
                      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid var(--border);font-size:12.5px;">
                        <div>
                          <strong>${escapeHtml(c.student_name)}</strong>
                          <span style="color:var(--text-muted);margin-left:6px;">缺课章节：${escapeHtml(c.missed_topic || "未记录")}</span>
                        </div>
                        <span class="badge badge-amber">${escapeHtml(c.subject || "待补")}</span>
                      </div>
                    `
                      )
                      .join("")
              }
            </div>
          </div>
        </div>
      </div>
    </div>
  `;

  const draftsHolder = container.querySelector("#dash-drafts-holder");
  if (drafts.length > 0 && draftsHolder) {
    drafts.forEach((d) => {
      draftsHolder.appendChild(
        createHitlDraftCardElement(d, {
          onUpdated: () => {
            refreshPendingDraftBadge();
            renderDashboardView(container, { switchView });
          },
        })
      );
    });
  }

  container.querySelector("#dash-go-schedule")?.addEventListener("click", () => switchView?.("schedule"));
  container.querySelector("#dash-empty-schedule")?.addEventListener("click", () => switchView?.("schedule"));
  container.querySelector("#dash-go-finance")?.addEventListener("click", () => switchView?.("finance"));
  container.querySelector("#dash-refresh-btn")?.addEventListener("click", () => renderDashboardView(container, { switchView }));
  container.querySelector("#dash-ask-empty")?.addEventListener("click", () => {
    sendCopilotPrompt("查一下今天有哪些带投屏或者能坐10人的空教室");
  });
  container.querySelector("#dash-empty-ai")?.addEventListener("click", () => {
    sendCopilotPrompt("帮我查一下今天下午的空教室，准备安排一节数学课");
  });
  container.querySelector("#dash-fix-ac-btn")?.addEventListener("click", () => {
    sendCopilotPrompt(`${brokenRooms[0]} 教室空调故障，请帮我核查受影响课次并给出换教室方案`);
  });
  container.querySelectorAll(".dash-ai-reschedule-btn").forEach((btn) => {
    btn.addEventListener("click", () => sendCopilotPrompt(btn.dataset.prompt || ""));
  });
}
