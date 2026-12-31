import { apiRequest } from "../api.js?v=5.0.1";
import { currentMonthRange, escapeHtml, showToast, showWechatNoticeModal } from "../utils.js?v=5.0.1";

let activeFinTab = "student_bills";

function buildParentWechatStatement(preview) {
  const lines = [
    `【${preview.student_name}同学（${preview.grade_level}）课时对账单】`,
    `结算周期：${preview.period}`,
    `------------------------`,
  ];
  if (!preview.records || preview.records.length === 0) {
    lines.push("本周期内暂无排课与出勤记录。");
  } else {
    preview.records.forEach((r) => {
      const statusMap = {
        present: "出勤",
        late: "迟到(正常计费)",
        early_leave: "早退(正常计费)",
        leave: "请假(免收课时费)",
        pending: "待点名",
      };
      const st = statusMap[r.attendance_status] || r.attendance_status;
      lines.push(`• ${r.date} ${r.subject}(${r.teacher})：${st} ｜ ¥${r.billable_amount}`);
    });
  }
  if (Array.isArray(preview.pending_catchups) && preview.pending_catchups.length > 0) {
    lines.push(`------------------------`);
    lines.push(`📌 待顺带补齐缺课进度：`);
    preview.pending_catchups.forEach((c) => {
      lines.push(`  - ${c.date} ${c.subject}：《${c.missed_topic || "缺课知识点"}》`);
    });
  }
  lines.push(`------------------------`);
  lines.push(`本周期累计金额：¥${preview.total_amount}（其中待结算应收：¥${preview.unbilled_amount}）`);
  lines.push(`核对无误后请微信转账或回复确认，感谢家长支持！`);
  return lines.join("\n");
}

function statusBadgeHtml(status) {
  if (status === "paid") return `<span class="badge badge-green">已收款 / 已发放 (paid)</span>`;
  if (status === "void") return `<span class="badge badge-red">已红冲作废 (void)</span>`;
  return `<span class="badge badge-amber">待结算支付 (unpaid)</span>`;
}

export async function renderFinanceView(container) {
  const range = currentMonthRange();

  container.innerHTML = `
    <div class="page-pad">
      <div class="tabs-bar" id="fin-tabs">
        <button class="tab-btn ${activeFinTab === "student_bills" ? "active" : ""}" data-tab="student_bills">💳 学生账单与家长微信对账</button>
        <button class="tab-btn ${activeFinTab === "teacher_payouts" ? "active" : ""}" data-tab="teacher_payouts">💼 老师应付课酬结算</button>
        <button class="tab-btn ${activeFinTab === "catchups" ? "active" : ""}" data-tab="catchups">📌 全机构待补进度清单</button>
      </div>

      <div id="fin-pane-holder"></div>
    </div>
  `;

  container.querySelectorAll("#fin-tabs .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeFinTab = btn.dataset.tab;
      renderFinanceView(container);
    });
  });

  const pane = container.querySelector("#fin-pane-holder");

  if (activeFinTab === "student_bills") {
    await renderStudentBillingPane();
  } else if (activeFinTab === "teacher_payouts") {
    await renderTeacherPayoutPane();
  } else {
    await renderPendingCatchupsPane();
  }

  // ==================== Pane 1: 学生对账与账单 ====================
  async function renderStudentBillingPane() {
    const [students, bills] = await Promise.all([
      apiRequest("/students"),
      apiRequest("/bills"),
    ]);

    pane.innerHTML = `
      <div class="card" style="margin-bottom:18px;">
        <div class="card-header">
          <span class="card-title">生成家长微信对账单 & 周期应收结算（SELECT ... FOR UPDATE 行锁防重复出账）</span>
        </div>
        <div class="card-body">
          <div style="display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap;">
            <div class="form-group">
              <label class="form-label">选择学生</label>
              <select class="select" id="fin-stu-sel" style="min-width:170px;">
                ${students.map((s) => `<option value="${s.id}">${escapeHtml(s.name)} (${escapeHtml(s.grade_level)})</option>`).join("")}
              </select>
            </div>
            <div class="form-group">
              <label class="form-label">周期起始日期</label>
              <input type="date" class="input" id="fin-stu-start" value="${range.start}" />
            </div>
            <div class="form-group">
              <label class="form-label">周期截止日期</label>
              <input type="date" class="input" id="fin-stu-end" value="${range.end}" />
            </div>
            <button class="btn" id="fin-preview-btn">🔍 预览明细与微信对账单</button>
            <button class="btn btn-primary" id="fin-settle-stu-btn">🧾 一键生成正式结算账单</button>
          </div>

          <div id="fin-preview-box" style="margin-top:16px;"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <span class="card-title">学生结算账单台账 (${bills.length} 笔 · 红冲作废将自动释放考勤明细允许重算)</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>账单号</th>
                <th>学生</th>
                <th>结算周期</th>
                <th>出勤 / 请假节数</th>
                <th>应收总额 (Decimal)</th>
                <th>状态</th>
                <th>财务操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                bills.length === 0
                  ? `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">暂无已生成的学生结算账单（先在排课看板完成考勤点名，再点击上方生成账单）</td></tr>`
                  : bills
                      .map(
                        (b) => `
                    <tr>
                      <td><strong>#${b.bill_id}</strong></td>
                      <td>${escapeHtml(b.student_name)}</td>
                      <td><code>${escapeHtml(b.period_start)} ~ ${escapeHtml(b.period_end)}</code></td>
                      <td>出勤 ${b.attended_count} 节 / 请假 ${b.leave_count} 节</td>
                      <td><strong>¥${escapeHtml(b.total_amount)}</strong></td>
                      <td>${statusBadgeHtml(b.status)}</td>
                      <td style="display:flex;gap:6px;flex-wrap:wrap;">
                        ${
                          b.status === "unpaid"
                            ? `<button class="btn btn-sm btn-success pay-bill-btn" data-id="${b.bill_id}">标记已收款</button>`
                            : ""
                        }
                        ${
                          b.status !== "void"
                            ? `<button class="btn btn-sm btn-danger void-bill-btn" data-id="${b.bill_id}">红冲作废 (Void)</button>`
                            : `<span style="font-size:12px;color:var(--text-muted);">明细已释放</span>`
                        }
                      </td>
                    </tr>
                  `
                      )
                      .join("")
              }
            </tbody>
          </table>
        </div>
      </div>
    `;

    pane.querySelector("#fin-preview-btn")?.addEventListener("click", async () => {
      const sid = pane.querySelector("#fin-stu-sel").value;
      const ps = pane.querySelector("#fin-stu-start").value;
      const pe = pane.querySelector("#fin-stu-end").value;
      const preview = await apiRequest(`/students/${sid}/billing-preview`, {
        params: { period_start: ps, period_end: pe },
      });
      const wechatText = buildParentWechatStatement(preview);
      const box = pane.querySelector("#fin-preview-box");
      box.innerHTML = `
        <div style="display:grid;grid-template-columns:1.35fr 1fr;gap:16px;align-items:start;">
          <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px;">
            <table class="data-table">
              <thead>
                <tr>
                  <th>上课时间</th>
                  <th>科目 / 老师</th>
                  <th>考勤</th>
                  <th>金额</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                ${
                  preview.records.length === 0
                    ? `<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:18px;">该时间段内无课次记录</td></tr>`
                    : preview.records
                        .map(
                          (r) => `
                      <tr>
                        <td><code>${escapeHtml(r.date)}</code></td>
                        <td>${escapeHtml(r.subject)} · ${escapeHtml(r.teacher)}</td>
                        <td>${escapeHtml(r.attendance_status)}</td>
                        <td><strong>¥${escapeHtml(r.billable_amount)}</strong></td>
                        <td>${r.billed ? `<span class="badge badge-green">已入账#${r.bill_id}</span>` : `<span class="badge badge-amber">未出账</span>`}</td>
                      </tr>
                    `
                        )
                        .join("")
                }
              </tbody>
            </table>
          </div>
          <div>
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
              <strong style="font-size:13px;">家长微信对账通知预览</strong>
              <button class="btn btn-sm btn-success" id="copy-preview-wechat">弹出复制</button>
            </div>
            <div class="wechat-copy-box" style="margin:0;">${escapeHtml(wechatText)}</div>
          </div>
        </div>
      `;
      box.querySelector("#copy-preview-wechat")?.addEventListener("click", () => {
        showWechatNoticeModal(wechatText, `${preview.student_name}家长微信对账单`);
      });
    });

    pane.querySelector("#fin-settle-stu-btn")?.addEventListener("click", async () => {
      const sid = pane.querySelector("#fin-stu-sel").value;
      const ps = pane.querySelector("#fin-stu-start").value;
      const pe = pane.querySelector("#fin-stu-end").value;
      const bill = await apiRequest(`/students/${sid}/settlement`, {
        method: "POST",
        body: { period_start: ps, period_end: pe },
      });
      showToast(`已生成学生结算单 #${bill.bill_id}，应收总额 ¥${bill.total_amount}`, "success");
      renderStudentBillingPane();
    });

    pane.querySelectorAll(".pay-bill-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiRequest(`/bills/${btn.dataset.id}/pay`, { method: "POST" });
        showToast(`账单 #${btn.dataset.id} 已标记收款`, "success");
        renderStudentBillingPane();
      });
    });

    pane.querySelectorAll(".void-bill-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await apiRequest(`/bills/${btn.dataset.id}/void`, { method: "POST" });
        showToast(`账单 #${btn.dataset.id} 已红冲作废，释放了 ${res.released_record_count} 条考勤明细`, "info");
        renderStudentBillingPane();
      });
    });
  }

  // ==================== Pane 2: 老师课酬单 ====================
  async function renderTeacherPayoutPane() {
    const [teachers, payouts] = await Promise.all([
      apiRequest("/teachers"),
      apiRequest("/payouts"),
    ]);

    pane.innerHTML = `
      <div class="card" style="margin-bottom:18px;">
        <div class="card-header">
          <span class="card-title">生成老师周期应付课酬单（基于每节课快照 teacher_payout_snapshot 防重复核算）</span>
        </div>
        <div class="card-body" style="display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap;">
          <div class="form-group">
            <label class="form-label">选择老师</label>
            <select class="select" id="fin-tc-sel" style="min-width:190px;">
              ${teachers.map((t) => `<option value="${t.id}">${escapeHtml(t.name)} (${escapeHtml(t.subject)} · ${t.tier})</option>`).join("")}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">周期起始日期</label>
            <input type="date" class="input" id="fin-tc-start" value="${range.start}" />
          </div>
          <div class="form-group">
            <label class="form-label">周期截止日期</label>
            <input type="date" class="input" id="fin-tc-end" value="${range.end}" />
          </div>
          <button class="btn btn-primary" id="fin-settle-tc-btn">🧾 一键生成老师课酬单</button>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <span class="card-title">老师课酬结算台账 (${payouts.length} 笔)</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>单据号</th>
                <th>任课老师</th>
                <th>结算周期</th>
                <th>完课节数</th>
                <th>应付总课酬 (Decimal)</th>
                <th>状态</th>
                <th>财务操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                payouts.length === 0
                  ? `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">暂无已生成的老师课酬结算单</td></tr>`
                  : payouts
                      .map(
                        (p) => `
                    <tr>
                      <td><strong>#${p.payout_id}</strong></td>
                      <td>${escapeHtml(p.teacher_name)}</td>
                      <td><code>${escapeHtml(p.period_start)} ~ ${escapeHtml(p.period_end)}</code></td>
                      <td>${p.session_count} 节</td>
                      <td><strong>¥${escapeHtml(p.total_payout)}</strong></td>
                      <td>${statusBadgeHtml(p.status)}</td>
                      <td style="display:flex;gap:6px;">
                        ${
                          p.status === "unpaid"
                            ? `<button class="btn btn-sm btn-success pay-payout-btn" data-id="${p.payout_id}">标记已发放</button>`
                            : ""
                        }
                        ${
                          p.status !== "void"
                            ? `<button class="btn btn-sm btn-danger void-payout-btn" data-id="${p.payout_id}">红冲作废 (Void)</button>`
                            : `<span style="font-size:12px;color:var(--text-muted);">课次已释放</span>`
                        }
                      </td>
                    </tr>
                  `
                      )
                      .join("")
              }
            </tbody>
          </table>
        </div>
      </div>
    `;

    pane.querySelector("#fin-settle-tc-btn")?.addEventListener("click", async () => {
      const tid = pane.querySelector("#fin-tc-sel").value;
      const ps = pane.querySelector("#fin-tc-start").value;
      const pe = pane.querySelector("#fin-tc-end").value;
      const payout = await apiRequest(`/teachers/${tid}/payout`, {
        method: "POST",
        body: { period_start: ps, period_end: pe },
      });
      showToast(`已生成老师课酬单 #${payout.payout_id}，应付 ¥${payout.total_payout}`, "success");
      renderTeacherPayoutPane();
    });

    pane.querySelectorAll(".pay-payout-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiRequest(`/payouts/${btn.dataset.id}/pay`, { method: "POST" });
        showToast(`课酬单 #${btn.dataset.id} 已标记发放`, "success");
        renderTeacherPayoutPane();
      });
    });

    pane.querySelectorAll(".void-payout-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await apiRequest(`/payouts/${btn.dataset.id}/void`, { method: "POST" });
        showToast(`课酬单 #${btn.dataset.id} 已红冲作废，释放了 ${res.released_session_count} 节课次关联`, "info");
        renderTeacherPayoutPane();
      });
    });
  }

  // ==================== Pane 3: 全机构待补进度清单 ====================
  async function renderPendingCatchupsPane() {
    const data = await apiRequest("/catchups/pending");
    const items = data.pending_catchups || [];

    pane.innerHTML = `
      <div class="card">
        <div class="card-header">
          <span class="card-title">全机构待补进度追踪台账 (${items.length} 条挂起记录)</span>
          <span style="font-size:12px;color:var(--text-secondary);">学生请假免收课时费后自动挂起，供老师后续课次点名时勾选核销</span>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>记录 ID</th>
                <th>学生姓名</th>
                <th>年级</th>
                <th>科目 / 原任课老师</th>
                <th>缺课时间</th>
                <th>待补讲授知识点 (missed_topic)</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              ${
                items.length === 0
                  ? `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:26px;">当前全机构所有学生进度齐整，无挂起待补记录 🎉</td></tr>`
                  : items
                      .map(
                        (c) => `
                    <tr>
                      <td>#${c.record_id}</td>
                      <td><strong>${escapeHtml(c.student_name)}</strong></td>
                      <td>${escapeHtml(c.grade_level)}</td>
                      <td>${escapeHtml(c.subject)} · ${escapeHtml(c.teacher_name)}</td>
                      <td><code>${escapeHtml(c.missed_date)}</code></td>
                      <td><span class="badge badge-amber">${escapeHtml(c.missed_topic || "缺课待补")}</span></td>
                      <td><span class="badge badge-red">待补核销 (pending)</span></td>
                    </tr>
                  `
                      )
                      .join("")
              }
            </tbody>
          </table>
        </div>
      </div>
    `;
  }
}
