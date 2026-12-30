import { apiRequest, refreshPendingDraftBadge, streamAgentChat } from "./api.js?v=5.0.0";
import { escapeHtml, renderMarkdown, showToast } from "./utils.js?v=5.0.0";
import { createHitlDraftCardElement } from "./views/assistant.js?v=5.0.0";

const QUICK_PROMPTS = [
  { tag: "智能查房", prompt: "查一下今天有哪些带投屏或者能坐10人的空教室" },
  { tag: "应急调课", prompt: "李湘老师明天下午去看病了，下午三点的课给他换到早上来" },
  { tag: "空调应急", prompt: "102-外教室空调坏了，今天下午周强老师的物理课怎么处理？" },
  { tag: "规章制度", prompt: "教室外租押金是多少？如果提前不到 24 小时取消怎么扣费？" },
];

let copilotThreadId = localStorage.getItem("tutor_ops_copilot_thread") || `cp-${Math.random().toString(36).slice(2, 8)}`;
let copilotAbort = null;
let onMutatedCallback = null;

function saveCopilotThread(tid) {
  copilotThreadId = tid;
  localStorage.setItem("tutor_ops_copilot_thread", tid);
}

export function toggleCopilotDrawer(forceOpen = null) {
  const drawer = document.getElementById("copilot-drawer");
  const btn = document.getElementById("toggle-copilot-btn");
  if (!drawer) return;
  const shouldOpen = forceOpen !== null ? forceOpen : drawer.classList.contains("collapsed");
  drawer.classList.toggle("collapsed", !shouldOpen);
  btn?.classList.toggle("active", shouldOpen);
}

export function sendCopilotPrompt(text) {
  toggleCopilotDrawer(true);
  const input = document.getElementById("copilot-input");
  const sendBtn = document.getElementById("copilot-send-btn");
  if (input && sendBtn) {
    input.value = text;
    sendBtn.click();
  }
}

export function initCopilot({ onDataMutated = null } = {}) {
  onMutatedCallback = onDataMutated;

  const messagesEl = document.getElementById("copilot-messages");
  const inputEl = document.getElementById("copilot-input");
  const sendBtn = document.getElementById("copilot-send-btn");
  const stopBtn = document.getElementById("copilot-stop-btn");
  const historyBtn = document.getElementById("copilot-history-btn");
  const historyPopover = document.getElementById("copilot-history-popover");
  const threadListEl = document.getElementById("copilot-thread-list");
  const newBtn = document.getElementById("copilot-new-btn");
  const closeBtn = document.getElementById("copilot-close-btn");

  if (!messagesEl || !inputEl) return;

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function renderEmptyState() {
    messagesEl.innerHTML = `
      <div class="copilot-empty">
        <h3>随时协助排课、调课与制度核查</h3>
        <p>直接用自然语言描述需求，写操作会生成待审批卡片；确认后左侧工作台数据实时同步。</p>
        <div class="copilot-chip-list">
          ${QUICK_PROMPTS.map(
            (item, i) => `
            <button class="copilot-chip" data-idx="${i}">
              <div class="copilot-chip-tag">${escapeHtml(item.tag)}</div>
              <div>${escapeHtml(item.prompt)}</div>
            </button>
          `
          ).join("")}
        </div>
      </div>
    `;
    messagesEl.querySelectorAll(".copilot-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        inputEl.value = QUICK_PROMPTS[Number(btn.dataset.idx)].prompt;
        sendMessage();
      });
    });
  }

  function appendUserBubble(text) {
    messagesEl.querySelector(".copilot-empty")?.remove();
    const row = document.createElement("div");
    row.className = "msg-row user";
    row.innerHTML = `<div class="msg-bubble">${escapeHtml(text)}</div>`;
    messagesEl.appendChild(row);
    scrollToBottom();
  }

  async function loadThread(tid) {
    saveCopilotThread(tid);
    try {
      const data = await apiRequest(`/agent/threads/${encodeURIComponent(tid)}/messages`, { silentError: true });
      const msgs = data.messages || [];
      messagesEl.innerHTML = "";
      if (msgs.length === 0) {
        renderEmptyState();
        return;
      }
      for (const m of msgs) {
        if (m.role === "user") {
          appendUserBubble(m.content);
        } else if (m.role === "assistant") {
          const row = document.createElement("div");
          row.className = "msg-row assistant";
          row.innerHTML = `
            <div class="msg-avatar assistant">AI</div>
            <div class="msg-bubble">
              <div class="md-content">${renderMarkdown(m.content || "")}</div>
              <div class="inline-drafts-slot"></div>
            </div>
          `;
          const slot = row.querySelector(".inline-drafts-slot");
          (m.drafts || []).forEach((d) => {
            slot.appendChild(createHitlDraftCardElement(d, { onUpdated: () => onMutatedCallback?.() }));
          });
          messagesEl.appendChild(row);
        }
      }
      scrollToBottom();
    } catch {
      renderEmptyState();
    }
  }

  async function loadHistoryList() {
    try {
      const data = await apiRequest("/agent/threads", { params: { limit: 20 }, silentError: true });
      const threads = data.threads || [];
      if (threads.length === 0) {
        threadListEl.innerHTML = `<div style="padding:10px;font-size:12px;color:var(--text-muted);">暂无历史对话</div>`;
        return;
      }
      threadListEl.innerHTML = threads
        .map(
          (t) => `
          <div class="thread-item ${t.thread_id === copilotThreadId ? "active" : ""}" data-tid="${escapeHtml(t.thread_id)}">
            <div class="thread-item-info">
              <div class="thread-item-title">${escapeHtml(t.title)}</div>
              <div class="thread-item-meta">${t.message_count} 条消息</div>
            </div>
          </div>
        `
        )
        .join("");
      threadListEl.querySelectorAll(".thread-item").forEach((el) => {
        el.addEventListener("click", () => {
          historyPopover.classList.add("hidden");
          loadThread(el.dataset.tid);
        });
      });
    } catch {
      threadListEl.innerHTML = `<div style="padding:10px;font-size:12px;color:var(--text-muted);">加载失败</div>`;
    }
  }

  async function sendMessage() {
    const text = inputEl.value.trim();
    if (!text || copilotAbort) return;
    inputEl.value = "";
    inputEl.style.height = "auto";
    appendUserBubble(text);

    const row = document.createElement("div");
    row.className = "msg-row assistant";
    row.innerHTML = `
      <div class="msg-avatar assistant">AI</div>
      <div class="msg-bubble">
        <div class="thinking-pill">
          <span class="spinner"></span>
          <span class="thinking-text">正在路由与规划...</span>
        </div>
        <div class="route-pill hidden" style="margin-bottom:6px;display:flex;align-items:center;gap:5px;flex-wrap:wrap;"></div>
        <div class="tool-trace-box hidden">
          <div class="tool-trace-summary">
            <span class="trace-title">工具执行 (0)</span>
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
    const stepEls = new Map();

    copilotAbort = new AbortController();
    sendBtn.disabled = true;
    stopBtn.classList.remove("hidden");

    try {
      await streamAgentChat({
        message: text,
        thread_id: copilotThreadId,
        signal: copilotAbort.signal,
        onEvent: (event, payload) => {
          if (event === "route" && routePill) {
            routePill.classList.remove("hidden");
            const cls = payload.agent_role === "security_guardrail" ? "badge-red" : "badge-purple";
            routePill.innerHTML = `<span class="badge ${cls}">${escapeHtml(payload.agent_label || payload.agent_role)}</span>`;
          } else if (event === "status") {
            thinkingEl.classList.remove("hidden");
            thinkingTxt.textContent = payload.message || "思考中...";
          } else if (event === "tool_start") {
            toolCount += 1;
            traceBox.classList.remove("hidden");
            traceTitle.textContent = `工具执行 (${toolCount})`;
            thinkingTxt.textContent = `调用 ${payload.tool}...`;
            const el = document.createElement("div");
            el.className = "tool-step-item";
            el.innerHTML = `<div class="tool-step-head"><code>${escapeHtml(payload.tool)}</code><span class="badge badge-blue st">执行中</span></div>`;
            traceList.appendChild(el);
            stepEls.set(payload.tool_call_id || `${payload.tool}_${toolCount}`, el);
            scrollToBottom();
          } else if (event === "tool_end") {
            const el = stepEls.get(payload.tool_call_id || `${payload.tool}_${toolCount}`);
            if (el) {
              const st = el.querySelector(".st");
              const res = payload.result || {};
              if (res.draft_id) {
                st.className = "badge badge-purple st";
                st.textContent = "已生成草案";
              } else if (res.loop_breaker) {
                st.className = "badge badge-amber st";
                st.textContent = "防循环熔断";
              } else if (res.ok === false) {
                st.className = "badge badge-amber st";
                st.textContent = "需澄清";
              } else {
                st.className = "badge badge-green st";
                st.textContent = "完成";
              }
            }
          } else if (event === "draft") {
            draftsSlot.appendChild(
              createHitlDraftCardElement(payload, {
                onUpdated: () => {
                  refreshPendingDraftBadge();
                  onMutatedCallback?.();
                },
              })
            );
            refreshPendingDraftBadge();
            onMutatedCallback?.();
            scrollToBottom();
          } else if (event === "token") {
            thinkingEl.classList.add("hidden");
            rawTokens += payload.content || "";
            mdEl.innerHTML = renderMarkdown(rawTokens);
            scrollToBottom();
          } else if (event === "error") {
            thinkingEl.classList.add("hidden");
            mdEl.innerHTML = `<span style="color:var(--danger);">${escapeHtml(payload.error || "执行出错")}</span>`;
          } else if (event === "done") {
            thinkingEl.classList.add("hidden");
            if (!rawTokens && payload.reply) {
              mdEl.innerHTML = renderMarkdown(payload.reply);
            }
            refreshPendingDraftBadge();
          }
        },
      });
    } catch (err) {
      thinkingEl.classList.add("hidden");
      if (err.name === "AbortError") {
        showToast("已中止当前生成", "info");
      } else {
        mdEl.innerHTML = `<span style="color:var(--danger);">${escapeHtml(err.message)}</span>`;
      }
    } finally {
      copilotAbort = null;
      sendBtn.disabled = false;
      stopBtn.classList.add("hidden");
    }
  }

  sendBtn.addEventListener("click", sendMessage);
  stopBtn.addEventListener("click", () => copilotAbort?.abort());
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });
  inputEl.addEventListener("input", () => {
    inputEl.style.height = "auto";
    inputEl.style.height = `${Math.min(inputEl.scrollHeight, 110)}px`;
  });

  historyBtn?.addEventListener("click", async () => {
    const isHidden = historyPopover.classList.toggle("hidden");
    if (!isHidden) {
      await loadHistoryList();
    }
  });
  newBtn?.addEventListener("click", () => {
    historyPopover.classList.add("hidden");
    saveCopilotThread(`cp-${Math.random().toString(36).slice(2, 8)}`);
    renderEmptyState();
    inputEl.focus();
  });
  closeBtn?.addEventListener("click", () => toggleCopilotDrawer(false));

  renderEmptyState();
}
