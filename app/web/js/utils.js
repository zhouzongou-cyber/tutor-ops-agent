export function escapeHtml(val) {
  if (val === null || val === undefined) return "";
  return String(val)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * 零外部 CDN 依赖的轻量安全 Markdown 渲染器
 */
export function renderMarkdown(raw) {
  if (!raw) return "";
  const codeBlocks = [];
  let text = String(raw).replace(/```([\w-]*)\n([\s\S]*?)```/g, (_m, _lang, code) => {
    const token = `@@CODEBLOCK_${codeBlocks.length}@@`;
    codeBlocks.push(`<pre><code>${escapeHtml(code.trimEnd())}</code></pre>`);
    return token;
  });

  text = escapeHtml(text);
  text = text.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

  const lines = text.split("\n");
  const out = [];
  let inList = false;

  for (const line of lines) {
    const trimmed = line.trim();
    if (/^@@CODEBLOCK_\d+@@$/.test(trimmed)) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      out.push(trimmed);
      continue;
    }
    const bulletMatch = line.match(/^\s*[-*•]\s+(.+)$/);
    const numMatch = line.match(/^\s*(\d+)\.\s+(.+)$/);
    if (bulletMatch || numMatch) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${bulletMatch ? bulletMatch[1] : `${numMatch[1]}. ${numMatch[2]}`}</li>`);
    } else {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      if (/^###\s+/.test(trimmed)) {
        out.push(`<p><strong>${trimmed.replace(/^###\s+/, "")}</strong></p>`);
      } else if (/^##\s+/.test(trimmed)) {
        out.push(`<p><strong>${trimmed.replace(/^##\s+/, "")}</strong></p>`);
      } else if (trimmed === "") {
        out.push("");
      } else {
        out.push(`<p>${line}</p>`);
      }
    }
  }
  if (inList) out.push("</ul>");

  let html = out.filter((x, i, a) => !(x === "" && a[i - 1] === "")).join("");
  codeBlocks.forEach((block, idx) => {
    html = html.replace(`@@CODEBLOCK_${idx}@@`, block);
  });
  return html;
}

export function formatLocalDate(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

export function todayStr(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return formatLocalDate(d);
}

export function shiftDateStr(dateStr, deltaDays) {
  const [y, m, day] = dateStr.split("-").map(Number);
  const d = new Date(y, m - 1, day);
  d.setDate(d.getDate() + deltaDays);
  return formatLocalDate(d);
}

export function currentMonthRange() {
  const now = new Date();
  const start = new Date(now.getFullYear(), now.getMonth(), 1);
  const end = new Date(now.getFullYear(), now.getMonth() + 1, 0);
  return {
    start: formatLocalDate(start),
    end: formatLocalDate(end),
  };
}

export function showToast(message, type = "info", durationMs = 3800) {
  const stack = document.getElementById("toast-stack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s";
    setTimeout(() => el.remove(), 260);
  }, durationMs);
}

export function openModal(title, bodyHtml, { wide = false, onMount = null } = {}) {
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  const titleEl = document.getElementById("modal-title");
  const bodyEl = document.getElementById("modal-body");
  if (!backdrop || !card || !titleEl || !bodyEl) return;

  card.classList.toggle("wide", Boolean(wide));
  titleEl.textContent = title;
  bodyEl.innerHTML = bodyHtml;
  backdrop.classList.remove("hidden");
  if (typeof onMount === "function") {
    onMount(bodyEl);
  }
}

export function closeModal() {
  const backdrop = document.getElementById("modal-backdrop");
  if (backdrop) backdrop.classList.add("hidden");
}

export function showWechatNoticeModal(noticeText, title = "已原子落库 · 可复制家长/老师微信通知") {
  openModal(
    title,
    `
      <p style="font-size:13px;color:var(--text-secondary);">以下通知文案已根据最新排课与计费规则自动生成，可直接复制发至微信群或家长私聊：</p>
      <div class="wechat-copy-box" id="wechat-notice-text">${escapeHtml(noticeText)}</div>
      <div style="display:flex;justify-content:flex-end;gap:10px;">
        <button class="btn" id="wechat-close-btn">关闭</button>
        <button class="btn btn-success" id="wechat-copy-btn">一键复制微信文案</button>
      </div>
    `,
    {
      onMount: (root) => {
        root.querySelector("#wechat-close-btn")?.addEventListener("click", closeModal);
        root.querySelector("#wechat-copy-btn")?.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(noticeText);
            showToast("已复制到剪贴板，可直接粘贴至微信", "success");
          } catch {
            showToast("请手动选中框内文字复制", "warning");
          }
        });
      },
    }
  );
}

export function actionTypeLabel(actionType) {
  const map = {
    onboard_entities: "新人员/教室建档",
    reschedule: "调课 / 换教室",
    external_rental: "外部出租",
    attendance: "考勤与双边计费",
    create_session: "新建排课",
    batch_schedule: "OR-Tools 批量排课",
    drop_in: "临时插班",
    cancel_session: "取消课次",
    ac_maintenance: "空调故障状态变更",
  };
  return map[actionType] || actionType;
}
