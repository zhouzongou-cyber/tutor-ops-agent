import { apiRequest, getCurrentRole, refreshPendingDraftBadge, setCurrentRole, streamAgentChat } from "../api.js?v=4.0.1";
import {
  actionTypeLabel,
  escapeHtml,
  openModal,
  renderMarkdown,
  showToast,
  showWechatNoticeModal,
} from "../utils.js?v=4.0.1";

let activeThreadId = localStorage.getItem("tutor_ops_thread_id") || `thread-${Math.random().toString(36).slice(2, 8)}`;
let abortController = null;

const SCENARIOS = [
  {
    tag: "应急调课 · 三级重排 + 涨价预警",
    prompt: "李湘老师明天下午去看病了，下午三点的课给他换到早上来",
  },
  {
    tag: "5 槽位 OR 查询 · Bad Case 修复演示",
    prompt: "查一下今天有哪些带投屏或者能坐10人的空教室",
  },
  {
    tag: "设备故障 · 同套房平替教室",
    prompt: "102-外教室空调坏了，今天下午周强老师的物理课怎么处理？",
  },
  {
    tag: "外部出租 · 统一资源防撞",
    prompt: "今天下午1点到5点，201-里教室能租给外面的棋社吗？",
  },
  {
    tag: "口语化考勤 · 请假挂起待补进度",
    prompt: "李湘老师今天下午的数学班讲了全等三角形，小刚请假了，小明迟到十分钟，其他人全勤，帮我录一下考勤",
  },
  {
    tag: "混合检索 RAG · 制度问答与引用溯源",
    prompt: "教室外租押金是多少？如果提前不到 24 小时取消怎么扣费？",
  },
  {
    tag: "真·多轮记忆 · 缺参反问续聊",
    prompt: "帮我登记一下明天教室外租",
  },
];

function saveThreadId(tid) {
  activeThreadId = tid;
  localStorage.setItem("tutor_ops_thread_id", tid);
}

function buildDraftSummaryDetails(draft) {
  const report = draft.validation_report || {};
  const blocks = [];

  if (Array.isArray(report.warnings) && report.warnings.length > 0) {
    blocks.push(
      `<div class="price-alert-banner" style="margin-bottom:8px;">ℹ️ ${escapeHtml(report.warnings.join("；"))}</div>`
    );
  }

  // 自动建档预览提示
  const onboardParts = [];
  if (report.auto_onboard_teacher?.name) {
    onboardParts.push(`新老师：${report.auto_onboard_teacher.name}(${report.auto_onboard_teacher.tier === "pro" ? "专业" : "兼职"})`);
  }
  if (Array.isArray(report.auto_onboard_students) && report.auto_onboard_students.length > 0) {
    onboardParts.push(`新学生：${report.auto_onboard_students.map((s) => `${s.name}(${s.grade_level})`).join("、")}`);
  }
  if (report.auto_onboard_student?.name) {
    onboardParts.push(`新插班生：${report.auto_onboard_student.name}(${report.auto_onboard_student.grade_level})`);
  }
  if (Array.isArray(report.new_teachers) && report.new_teachers.length > 0) {
    onboardParts.push(`建档老师：${report.new_teachers.map((t) => `${t.name}(${t.subject})`).join("、")}`);
  }
  if (Array.isArray(report.new_students) && report.new_students.length > 0) {
    onboardParts.push(`建档学生：${report.new_students.map((s) => `${s.name}(${s.grade_level})`).join("、")}`);
  }
  if (Array.isArray(report.new_classrooms) && report.new_classrooms.length > 0) {
    onboardParts.push(`新增教室：${report.new_classrooms.map((c) => c.code).join("、")}`);
  }
  if (onboardParts.length > 0) {
    blocks.push(
      `<div style="background:var(--success-soft);border:1px solid var(--success-border);color:#065f46;padding:6px 10px;border-radius:6px;font-size:12px;font-weight:600;margin:6px 0;">🆕 管理员确认后将自动同步建档：${escapeHtml(onboardParts.join(" ｜ "))}</div>`
    );
  }

  if (Array.isArray(report.options) && report.options.length > 0) {
    return blocks.join("");
  }
  if (Array.isArray(report.assignments) && report.assignments.length > 0) {
    const rows = report.assignments
      .map(
        (a) =>
          `<li><code>${escapeHtml(a.time_window)}</code> <strong>${escapeHtml(a.subject)}</strong> · ${escapeHtml(a.teacher_name)} · 教室 <strong>${escapeHtml(a.classroom_code)}</strong>（${escapeHtml((a.student_names || []).join("、"))}）</li>`
      )
      .join("");
    blocks.push(`<ul style="padding-left:18px;font-size:12.5px;margin:6px 0;">${rows}</ul>`);
    return blocks.join("");
  }
  if (Array.isArray(report.entries) && report.entries.length > 0) {
    const chips = report.entries
      .map((e) => {
        const cls = e.status === "leave" ? "badge-amber" : "badge-green";
        return `<span class="badge ${cls}" style="margin:2px;">${escapeHtml(e.student_name)}: ${escapeHtml(e.status)}</span>`;
      })
      .join("");
    blocks.push(`<div style="margin:6px 0;"><div style="font-size:12px;color:var(--text-secondary);margin-bottom:4px;">讲授知识点：<strong>${escapeHtml(report.topic_taught || "")}</strong></div>${chips}</div>`);
    return blocks.join("");
  }

  const kv = [];
  if (report.subject) kv.push(`科目：${report.subject}`);
  if (report.teacher_name) kv.push(`老师：${report.teacher_name}`);
  if (report.classroom_code) kv.push(`教室：${report.classroom_code}`);
  if (report.student_names) kv.push(`学生：${report.student_names.join("、")}`);
  if (report.student_name) kv.push(`学生：${report.student_name}`);
  if (report.time) kv.push(`时段：${report.time}`);
  if (report.ac_status) kv.push(`目标状态：${report.ac_status}`);
  if (kv.length > 0) {
    blocks.push(`<div style="font-size:12.5px;color:var(--text-secondary);margin:6px 0;">${escapeHtml(kv.join(" ｜ "))}</div>`);
  }
  return blocks.join("");
}

export function createHitlDraftCardElement(draft, { onUpdated = null } = {}) {
  const draftId = draft.draft_id || draft.id;
  const status = draft.status || "pending";
  const report = draft.validation_report || {};
  const options = Array.isArray(report.options) ? report.options : [];

  const card = document.createElement("div");
  card.className = `hitl-card ${status}`;
  card.dataset.draftId = draftId;

  const statusBadge =
    status === "confirmed"
      ? `<span class="badge badge-green">已确认落库</span>`
      : status === "rejected"
      ? `<span class="badge badge-slate">已驳回</span>`
      : `<span class="badge badge-amber">待管理员审批 · HITL</span>`;

  let optionsHtml = "";
  if (options.length > 0) {
    optionsHtml = `<div class="hitl-options">` +
      options
        .map(
          (opt, idx) => `
          <label class="hitl-option-label ${idx === 0 ? "selected" : ""}" data-idx="${idx}">
            <input type="radio" name="opt_${escapeHtml(draftId)}" value="${idx}" ${idx === 0 ? "checked" : ""} ${status !== "pending" ? "disabled" : ""} style="margin-top:3px;" />
            <div style="flex:1;min-width:0;">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                <strong style="font-size:13px;">[方案 ${idx}] ${escapeHtml(opt.title)}</strong>
                <span class="badge badge-blue">打分 ${escapeHtml(opt.score)}</span>
              </div>
              ${
                Array.isArray(opt.notes) && opt.notes.length
                  ? `<div style="font-size:12px;color:var(--text-secondary);margin-top:3px;">${escapeHtml(opt.notes.join(" · "))}</div>`
                  : ""
              }
              ${
                opt.price_alert
                  ? `<div class="price-alert-banner">⚠️ ${escapeHtml(opt.price_alert)}</div>`
                  : ""
              }
            </div>
          </label>
        `
        )
        .join("") +
      `</div>`;
  }

  card.innerHTML = `
    <div class="hitl-head">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span class="badge badge-purple">${escapeHtml(actionTypeLabel(draft.action_type))}</span>
        <span class="hitl-title">${escapeHtml(draft.summary || "写操作待审批草案")}</span>
      </div>
      <div style="display:flex;align-items:center;gap:6px;">
        <code style="font-size:11px;color:var(--text-muted);">#${escapeHtml(String(draftId).slice(0, 8))}</code>
        ${statusBadge}
      </div>
    </div>
    ${buildDraftSummaryDetails(draft)}
    ${optionsHtml}
    ${
      status === "pending"
        ? `
        ${
          getCurrentRole() === "teacher"
            ? `<div style="font-size:12px;color:#b45309;background:var(--warning-soft);border:1px solid var(--warning-border);padding:6px 10px;border-radius:6px;margin-top:8px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                <span>👩‍🏫 申请草案已生成！当前为「任课老师」视角，最终是否同意需由管理员（姑姑）审批拍板。</span>
                <button type="button" class="btn btn-sm hitl-switch-admin-btn" style="padding:2px 8px;font-size:11.5px;">切至管理员审批</button>
              </div>`
            : ""
        }
        <div class="hitl-actions">
          <button class="btn btn-primary btn-sm hitl-confirm-btn">确认执行并原子落库</button>
          <button class="btn btn-danger btn-sm hitl-reject-btn">驳回草案</button>
        </div>
      `
        : ""
    }
  `;

  card.querySelector(".hitl-switch-admin-btn")?.addEventListener("click", () => {
    setCurrentRole("admin");
    document.getElementById("role-btn-admin")?.classList.add("active");
    document.getElementById("role-btn-teacher")?.classList.remove("active");
    showToast("已切换为「管理员 (姑姑)」视角，现在可直接拍板确认或驳回该申请", "success");
    const refreshed = createHitlDraftCardElement(draft, { onUpdated });
    card.replaceWith(refreshed);
  });

  card.querySelectorAll(".hitl-option-label").forEach((lbl) => {
    const radio = lbl.querySelector("input[type='radio']");
    radio?.addEventListener("change", () => {
      card.querySelectorAll(".hitl-option-label").forEach((el) => el.classList.remove("selected"));
      lbl.classList.add("selected");
    });
  });

  const confirmBtn = card.querySelector(".hitl-confirm-btn");
  const rejectBtn = card.querySelector(".hitl-reject-btn");

  confirmBtn?.addEventListener("click", async () => {
    const checked = card.querySelector("input[type='radio']:checked");
    const selectedIdx = checked ? Number(checked.value) : 0;
    confirmBtn.disabled = true;
    if (rejectBtn) rejectBtn.disabled = true;
    try {
      const res = await apiRequest(`/drafts/${draftId}/confirm`, {
        method: "POST",
        body: { selected_option_index: selectedIdx },
      });
      showToast("草案已在单一数据库事务内原子落库！", "success");
      refreshPendingDraftBadge();
      const updatedCard = createHitlDraftCardElement({ ...draft, status: "confirmed" }, { onUpdated });
      card.replaceWith(updatedCard);
      if (res.wechat_notice) {
        showWechatNoticeModal(res.wechat_notice);
      }
      if (typeof onUpdated === "function") onUpdated(res);
    } catch {
      confirmBtn.disabled = false;
      if (rejectBtn) rejectBtn.disabled = false;
    }
  });

  rejectBtn?.addEventListener("click", async () => {
    confirmBtn.disabled = true;
    rejectBtn.disabled = true;
    try {
      const res = await apiRequest(`/drafts/${draftId}/reject`, { method: "POST" });
      showToast("已驳回该草案，数据库未做修改", "info");
      refreshPendingDraftBadge();
      const updatedCard = createHitlDraftCardElement({ ...draft, status: "rejected" }, { onUpdated });
      card.replaceWith(updatedCard);
      if (typeof onUpdated === "function") onUpdated(res);
    } catch {
      confirmBtn.disabled = false;
      rejectBtn.disabled = false;
    }
  });

  return card;
}

export function renderAssistantView(container) {
  container.innerHTML = `
    <div class="assistant-shell">
      <aside class="thread-rail">
        <div class="thread-rail-header" style="display:flex;flex-direction:column;gap:8px;">
          <button class="btn btn-primary" id="new-thread-btn" style="width:100%;">+ 新建多轮会话</button>
          <button class="btn btn-sm" id="view-all-drafts-btn" style="width:100%;">查看全部待批草案</button>
        </div>
        <div class="thread-list" id="thread-list"></div>
      </aside>

      <section class="chat-main">
        <div class="chat-scroll" id="chat-scroll">
          <div class="chat-centered" id="chat-messages"></div>
        </div>

        <div class="chat-composer-wrap">
          <div class="chat-composer">
            <textarea
              id="chat-input"
              class="chat-input"
              rows="1"
              placeholder="输入口语化教务指令（支持多轮上下文追问，Enter 发送，Shift+Enter 换行）..."
            ></textarea>
            <button class="btn btn-danger btn-sm hidden" id="chat-stop-btn">停止</button>
            <button class="btn btn-primary" id="chat-send-btn">发送指令</button>
          </div>
        </div>
      </section>
    </div>
  `;

  const threadListEl = container.querySelector("#thread-list");
  const messagesEl = container.querySelector("#chat-messages");
  const scrollEl = container.querySelector("#chat-scroll");
  const inputEl = container.querySelector("#chat-input");
  const sendBtn = container.querySelector("#chat-send-btn");
  const stopBtn = container.querySelector("#chat-stop-btn");

  function scrollToBottom() {
    scrollEl.scrollTop = scrollEl.scrollHeight;
  }

  function renderEmptyHero() {
    messagesEl.innerHTML = `
      <div class="chat-hero">
        <div class="chat-hero-eyebrow">TUTOROPS V4 · OPERATIONS COPILOT</div>
        <h2>教务智能调度与制度问答工作台</h2>
        <p>所有查房、排课、代课涨价核算均经由确定性工具与 PostgreSQL GiST 防撞约束执行；任意写库指令强制挂起等待管理员审批落库。</p>
        <div class="scenario-grid">
          ${SCENARIOS.map(
            (s, i) => `
            <button class="scenario-card" data-idx="${i}">
              <div class="scenario-tag">${escapeHtml(s.tag)}</div>
              <div class="scenario-prompt">${escapeHtml(s.prompt)}</div>
            </button>
          `
          ).join("")}
        </div>
      </div>
    `;
    messagesEl.querySelectorAll(".scenario-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = SCENARIOS[Number(btn.dataset.idx)];
        inputEl.value = item.prompt;
        sendMessage();
      });
    });
  }

  function appendUserBubble(text) {
    messagesEl.querySelector(".chat-hero")?.remove();
    messagesEl.querySelector(".scenario-grid")?.remove();

    const row = document.createElement("div");
    row.className = "msg-row user";
    row.innerHTML = `
      <div class="msg-bubble">${escapeHtml(text)}</div>
      <div class="msg-avatar user">我</div>
    `;
    messagesEl.appendChild(row);
    scrollToBottom();
  }

  function appendHistoricalAssistantBubble(msg) {
    const toolCalls = Array.isArray(msg.tool_calls) ? msg.tool_calls : [];
    const traceHtml =
      toolCalls.length > 0
        ? `
        <div class="tool-trace-box">
          <div class="tool-trace-summary">
            <span class="trace-title">工具调用追踪 (${toolCalls.length} 次确定性执行)</span>
            <span class="trace-arrow">展开 ▾</span>
          </div>
          <div class="tool-trace-list hidden">
            ${toolCalls
              .map((tc) => {
                const res = tc.result || {};
                const badgeCls = res.draft_id
                  ? "badge-purple"
                  : res.ok === false
                  ? "badge-amber"
                  : "badge-green";
                const badgeTxt = res.draft_id
                  ? "已生成审批草案"
                  : res.ok === false
                  ? res.conflict
                    ? "冲突拦截"
                    : "需澄清/校验未过"
                  : "查询完成";
                return `
                  <div class="tool-step-item">
                    <div class="tool-step-head">
                      <span><code>${escapeHtml(tc.tool)}</code></span>
                      <span class="badge ${badgeCls}">${badgeTxt}</span>
                    </div>
                    <div style="font-size:11px;color:var(--text-muted);margin-bottom:3px;">入参 (Arguments):</div>
                    <div class="tool-json">${escapeHtml(JSON.stringify(tc.args || {}, null, 2))}</div>
                    <div style="font-size:11px;color:var(--text-muted);margin:5px 0 3px;">出参 (Result):</div>
                    <div class="tool-json">${escapeHtml(JSON.stringify(res, null, 2))}</div>
                  </div>
                `;
              })
              .join("")}
          </div>
        </div>
      `
        : "";

    const row = document.createElement("div");
    row.className = "msg-row assistant";
    row.innerHTML = `
      <div class="msg-avatar assistant">AI</div>
      <div class="msg-bubble">
        ${traceHtml}
        <div class="md-content">${renderMarkdown(msg.content || "")}</div>
        <div class="inline-drafts-slot"></div>
      </div>
    `;
    const traceSummary = row.querySelector(".tool-trace-summary");
    const traceList = row.querySelector(".tool-trace-list");
    const traceArrow = row.querySelector(".trace-arrow");
    traceSummary?.addEventListener("click", () => {
      const hidden = traceList.classList.toggle("hidden");
      if (traceArrow) traceArrow.textContent = hidden ? "展开 ▾" : "收起 ▴";
    });

    const slot = row.querySelector(".inline-drafts-slot");
    if (Array.isArray(msg.drafts)) {
      msg.drafts.forEach((d) => {
        slot.appendChild(createHitlDraftCardElement(d));
      });
    }
    messagesEl.appendChild(row);
  }

  async function loadThreadList() {
    try {
      const data = await apiRequest("/agent/threads", { params: { limit: 35 }, silentError: true });
      const threads = data.threads || [];
      const hasActive = threads.some((t) => t.thread_id === activeThreadId);
      const displayThreads = hasActive
        ? threads
        : [{ thread_id: activeThreadId, title: "当前新会话", message_count: 0 }, ...threads];

      threadListEl.innerHTML = displayThreads
        .map(
          (t) => `
          <div class="thread-item ${t.thread_id === activeThreadId ? "active" : ""}" data-tid="${escapeHtml(t.thread_id)}">
            <div class="thread-item-info">
              <div class="thread-item-title">${escapeHtml(t.title || t.thread_id)}</div>
              <div class="thread-item-meta">${escapeHtml(t.thread_id)} · ${t.message_count || 0} 条记录</div>
            </div>
            ${
              t.message_count > 0
                ? `<button class="thread-del-btn" data-del="${escapeHtml(t.thread_id)}" title="清空会话">&times;</button>`
                : ""
            }
          </div>
        `
        )
        .join("");

      threadListEl.querySelectorAll(".thread-item").forEach((el) => {
        el.addEventListener("click", (e) => {
          if (e.target.closest(".thread-del-btn")) return;
          saveThreadId(el.dataset.tid);
          loadThreadList();
          loadConversationHistory();
        });
      });

      threadListEl.querySelectorAll(".thread-del-btn").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const tid = btn.dataset.del;
          await apiRequest(`/agent/threads/${encodeURIComponent(tid)}`, { method: "DELETE" });
          showToast(`已清空会话 ${tid}`, "info");
          if (tid === activeThreadId) {
            saveThreadId(`thread-${Math.random().toString(36).slice(2, 8)}`);
          }
          await loadThreadList();
          await loadConversationHistory();
        });
      });
    } catch {
      // ignore
    }
  }

  async function loadConversationHistory() {
    try {
      const data = await apiRequest(`/agent/threads/${encodeURIComponent(activeThreadId)}/messages`, {
        silentError: true,
      });
      const msgs = data.messages || [];
      messagesEl.innerHTML = "";
      if (msgs.length === 0) {
        renderEmptyHero();
        return;
      }
      for (const m of msgs) {
        if (m.role === "user") {
          appendUserBubble(m.content);
        } else if (m.role === "assistant") {
          appendHistoricalAssistantBubble(m);
        }
      }
      scrollToBottom();
    } catch {
      renderEmptyHero();
    }
  }

  async function sendMessage() {
    const text = inputEl.value.trim();
    if (!text || abortController) return;
    inputEl.value = "";
    inputEl.style.height = "auto";
    appendUserBubble(text);

    // 构建实时流式助手气泡
    const row = document.createElement("div");
    row.className = "msg-row assistant";
    row.innerHTML = `
      <div class="msg-avatar assistant">AI</div>
      <div class="msg-bubble">
        <div class="thinking-pill" id="live-thinking">
          <span class="spinner"></span>
          <span class="thinking-text">正在连接 LangGraph 状态机...</span>
        </div>

        <div class="route-pill hidden" style="margin-bottom:6px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;"></div>
        <div class="tool-trace-box hidden">
          <div class="tool-trace-summary">
            <span class="trace-title">🔧 Tool 调用追踪 (0)</span>
            <span class="trace-arrow">展开 ▾</span>
          </div>
          <div class="tool-trace-list hidden"></div>
        </div>

        <div class="md-content"></div>
        <div class="inline-drafts-slot"></div>
      </div>
    `;
    messagesEl.appendChild(row);
    scrollToBottom();

    const thinkingEl = row.querySelector(".thinking-pill");
    const thinkingTxt = row.querySelector(".thinking-text");
    const routePill = row.querySelector(".route-pill");
    const traceBox = row.querySelector(".tool-trace-box");
    const traceSummary = row.querySelector(".tool-trace-summary");
    const traceTitle = row.querySelector(".trace-title");
    const traceArrow = row.querySelector(".trace-arrow");
    const traceList = row.querySelector(".tool-trace-list");
    const mdEl = row.querySelector(".md-content");
    const draftsSlot = row.querySelector(".inline-drafts-slot");

    traceSummary.addEventListener("click", () => {
      const hidden = traceList.classList.toggle("hidden");
      traceArrow.textContent = hidden ? "展开 ▾" : "收起 ▴";
    });

    let rawTokens = "";
    let toolCount = 0;
    const toolStepEls = new Map();

    abortController = new AbortController();
    sendBtn.disabled = true;
    stopBtn.classList.remove("hidden");

    try {
      await streamAgentChat({
        message: text,
        thread_id: activeThreadId,
        signal: abortController.signal,
        onEvent: (event, payload) => {
          if (event === "route") {
            if (routePill) {
              routePill.classList.remove("hidden");
              if (payload.agent_role === "security_guardrail") {
                routePill.innerHTML = `
                  <span class="badge badge-red">${escapeHtml(payload.agent_label || "输入安全护栏")}</span>
                  <span class="badge badge-slate">${escapeHtml(payload.reason || "已拦截并写入审计日志")}</span>
                `;
              } else {
                routePill.innerHTML = `
                  <span class="badge badge-purple">路由：${escapeHtml(payload.agent_label || payload.agent_role)}</span>
                  <span class="badge badge-slate">挂载 ${escapeHtml(payload.tool_count)}/${escapeHtml(payload.total_tool_count)} 工具（Schema -${escapeHtml(payload.schema_reduction_pct)}%）</span>
                  ${payload.trace_id ? `<span class="badge badge-slate"><code>${escapeHtml(payload.trace_id)}</code></span>` : ""}
                `;
              }
            }
          } else if (event === "status") {
            thinkingEl.classList.remove("hidden");
            thinkingTxt.textContent = payload.message || "正在思考...";
          } else if (event === "tool_start") {
            toolCount += 1;
            traceBox.classList.remove("hidden");
            traceTitle.textContent = `工具调用追踪 (${toolCount} 次确定性执行)`;
            thinkingTxt.textContent = `正在执行后端工具 ${payload.tool}...`;

            const stepEl = document.createElement("div");
            stepEl.className = "tool-step-item";
            stepEl.innerHTML = `
              <div class="tool-step-head">
                <span><code>${escapeHtml(payload.tool)}</code></span>
                <span class="badge badge-blue tool-state-badge">执行中...</span>
              </div>
              <div style="font-size:11px;color:var(--text-muted);margin-bottom:3px;">入参 (Arguments):</div>
              <div class="tool-json">${escapeHtml(JSON.stringify(payload.args || {}, null, 2))}</div>
              <div class="tool-out-wrap hidden">
                <div style="font-size:11px;color:var(--text-muted);margin:5px 0 3px;">出参 (Result):</div>
                <div class="tool-json tool-out-json"></div>
              </div>
            `;
            traceList.appendChild(stepEl);
            toolStepEls.set(payload.tool_call_id || `${payload.tool}_${toolCount}`, stepEl);
            scrollToBottom();
          } else if (event === "tool_end") {
            const key = payload.tool_call_id || `${payload.tool}_${toolCount}`;
            const stepEl = toolStepEls.get(key);
            if (stepEl) {
              const badge = stepEl.querySelector(".tool-state-badge");
              const res = payload.result || {};
              if (res.draft_id) {
                badge.className = "badge badge-purple tool-state-badge";
                badge.textContent = "已生成审批草案";
              } else if (res.loop_breaker) {
                badge.className = "badge badge-amber tool-state-badge";
                badge.textContent = "防循环熔断(复用缓存)";
              } else if (res.ok === false) {
                badge.className = "badge badge-amber tool-state-badge";
                badge.textContent = res.conflict ? "冲突拦截" : "需澄清/校验未过";
              } else {
                badge.className = "badge badge-green tool-state-badge";
                badge.textContent = "查询完成";
              }
              stepEl.querySelector(".tool-out-wrap")?.classList.remove("hidden");
              const outJson = stepEl.querySelector(".tool-out-json");
              if (outJson) outJson.textContent = JSON.stringify(res, null, 2);
            }
          } else if (event === "token") {
            rawTokens += payload.content || "";
            mdEl.innerHTML = renderMarkdown(rawTokens);
            scrollToBottom();
          } else if (event === "draft_superseded") {
            const oldCard = messagesEl.querySelector(`.hitl-card[data-draft-id="${CSS.escape(String(payload.draft_id || ""))}"]`);
            if (oldCard) {
              oldCard.className = "hitl-card rejected";
              oldCard.querySelector(".hitl-actions")?.remove();
              const badge = oldCard.querySelector(".hitl-head .badge:last-child");
              if (badge) {
                badge.className = "badge badge-slate";
                badge.textContent = "已被新方案替换作废";
              }
            }
            refreshPendingDraftBadge();
          } else if (event === "draft") {
            draftsSlot.appendChild(createHitlDraftCardElement(payload));
            refreshPendingDraftBadge();
            scrollToBottom();
          } else if (event === "interrupt") {
            thinkingTxt.textContent = "已进入 LangGraph Human-in-the-Loop 审批检查点";
          } else if (event === "done") {
            thinkingEl.classList.add("hidden");
            if (!rawTokens && payload.reply) {
              mdEl.innerHTML = renderMarkdown(payload.reply);
            }
          } else if (event === "error") {
            thinkingEl.classList.add("hidden");
            showToast(payload.error || "Agent 推理异常", "error");
          }
        },
      });
    } catch (err) {
      if (err.name !== "AbortError") {
        showToast(err.message || "流式对话失败", "error");
      }
    } finally {
      thinkingEl.classList.add("hidden");
      abortController = null;
      sendBtn.disabled = false;
      stopBtn.classList.add("hidden");
      loadThreadList();
      refreshPendingDraftBadge();
    }
  }

  container.querySelector("#new-thread-btn")?.addEventListener("click", () => {
    saveThreadId(`thread-${Math.random().toString(36).slice(2, 8)}`);
    loadThreadList();
    renderEmptyHero();
  });

  container.querySelector("#view-all-drafts-btn")?.addEventListener("click", async () => {
    const drafts = await apiRequest("/drafts", { params: { status: "pending" } });
    openModal(
      `全机构待审批草案队列 (${drafts.length})`,
      drafts.length === 0
        ? `<p style="color:var(--text-secondary);padding:12px 0;">当前没有待人工审批的写操作草案。</p>`
        : `<div id="modal-drafts-holder" style="display:flex;flex-direction:column;gap:10px;"></div>`,
      {
        wide: true,
        onMount: (root) => {
          const holder = root.querySelector("#modal-drafts-holder");
          if (!holder) return;
          drafts.forEach((d) => {
            holder.appendChild(
              createHitlDraftCardElement(d, {
                onUpdated: () => loadConversationHistory(),
              })
            );
          });
        },
      }
    );
  });

  sendBtn.addEventListener("click", sendMessage);
  stopBtn.addEventListener("click", () => abortController?.abort());

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });
  inputEl.addEventListener("input", () => {
    inputEl.style.height = "auto";
    inputEl.style.height = `${Math.min(inputEl.scrollHeight, 130)}px`;
  });

  loadThreadList();
  loadConversationHistory();
}
