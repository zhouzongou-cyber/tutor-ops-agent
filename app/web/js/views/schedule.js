import { apiRequest, refreshPendingDraftBadge } from "../api.js?v=4.0.1";
import {
  closeModal,
  escapeHtml,
  openModal,
  shiftDateStr,
  showToast,
  showWechatNoticeModal,
  todayStr,
} from "../utils.js?v=4.0.1";
import { createHitlDraftCardElement } from "./assistant.js?v=4.0.1";

const STANDARD_SLOTS = [
  { index: 0, start: "08:00", end: "10:00", sh: 8, eh: 10, label: "上午一", sub: "08:00-10:00" },
  { index: 1, start: "10:00", end: "12:00", sh: 10, eh: 12, label: "上午二", sub: "10:00-12:00" },
  { meal: true, label: "午饭", sub: "12-13" },
  { index: 2, start: "13:00", end: "15:00", sh: 13, eh: 15, label: "下午一", sub: "13:00-15:00" },
  { index: 3, start: "15:00", end: "17:00", sh: 15, eh: 17, label: "下午二", sub: "15:00-17:00" },
  { meal: true, label: "晚饭", sub: "17-18" },
  { index: 4, start: "18:00", end: "20:00", sh: 18, eh: 20, label: "晚间段", sub: "18:00-20:00" },
];

let selectedDate = todayStr(0);

function overlapsSlot(resStart, resEnd, slotStart, slotEnd) {
  return resStart < slotEnd && resEnd > slotStart;
}

function isoWithOffset(dateStr, hour) {
  return `${dateStr}T${String(hour).padStart(2, "0")}:00:00+08:00`;
}

export async function renderScheduleView(container) {
  container.innerHTML = `
    <div class="page-pad">
      <div class="board-toolbar">
        <div class="date-nav">
          <button class="btn btn-sm" id="date-prev-btn">◀ 前一天</button>
          <input type="date" class="input" id="board-date-input" value="${escapeHtml(selectedDate)}" style="width:155px;" />
          <button class="btn btn-sm" id="date-today-btn">今天</button>
          <button class="btn btn-sm" id="date-tomorrow-btn">明天</button>
          <button class="btn btn-sm" id="date-next-btn">后一天 ▶</button>
        </div>

        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <button class="btn" id="export-csv-btn">导出当日 CSV</button>
          <button class="btn" id="open-rental-modal-btn">登记外部出租</button>
          <button class="btn btn-primary" id="open-ortools-modal-btn">OR-Tools 批量排课</button>
        </div>
      </div>

      <div class="board-legend" style="margin-bottom:12px;">
        <span><i class="legend-dot" style="background:#1e4d6b;"></i>已排课次（点击查看 / 插班 / 点名 / 调课）</span>
        <span><i class="legend-dot" style="background:#166534;"></i>已完成考勤计费</span>
        <span><i class="legend-dot" style="background:#9a5b13;"></i>外部按段出租</span>
        <span><i class="legend-dot" style="background:#b43425;"></i>空调故障停排</span>
        <span><i class="legend-dot" style="background:#cfc9bc;"></i>午/晚饭禁排红线</span>
        <span style="margin-left:auto;color:var(--primary);font-weight:600;">点击任意空白槽位可快速排课</span>
      </div>

      <div class="schedule-matrix-wrap" id="matrix-holder">
        <div style="padding:36px;text-align:center;color:var(--text-secondary);">正在加载排课矩阵...</div>
      </div>
    </div>
  `;

  const dateInput = container.querySelector("#board-date-input");
  const matrixHolder = container.querySelector("#matrix-holder");

  let teachersCache = [];
  let studentsCache = [];
  let classroomsCache = [];

  async function ensureDirectoryLoaded() {
    const [t, s, c] = await Promise.all([
      apiRequest("/teachers"),
      apiRequest("/students"),
      apiRequest("/classrooms"),
    ]);
    teachersCache = t;
    studentsCache = s;
    classroomsCache = c;
  }

  async function reloadBoard() {
    try {
      const [tl] = await Promise.all([
        apiRequest("/classrooms/timeline", { params: { target_date: selectedDate } }),
        ensureDirectoryLoaded(),
      ]);
      renderMatrix(tl.classrooms || []);
    } catch (err) {
      matrixHolder.innerHTML = `<div style="padding:32px;text-align:center;color:var(--danger);">加载失败：${escapeHtml(err.message)}</div>`;
    }
  }

  function renderMatrix(rooms) {
    if (rooms.length === 0) {
      matrixHolder.innerHTML = `<div style="padding:32px;text-align:center;color:var(--text-secondary);">暂无教室数据，请先在「资源与人员管理台」添加教室。</div>`;
      return;
    }

    const theadCols = STANDARD_SLOTS.map((col) =>
      col.meal
        ? `<th class="col-meal">${escapeHtml(col.label)}<div style="font-size:10px;font-weight:500;">${escapeHtml(col.sub)}</div></th>`
        : `<th><div>${escapeHtml(col.label)}</div><div style="font-size:11.5px;color:var(--text-secondary);font-weight:500;">${escapeHtml(col.sub)}</div></th>`
    ).join("");

    const tbodyRows = rooms
      .map((room) => {
        const isBroken = room.ac_status !== "normal";
        const posLabel = room.room_position === "inner" ? "里间" : "外间";

        const slotCells = STANDARD_SLOTS.map((col) => {
          if (col.meal) {
            return `<td class="cell-meal"><div class="meal-band-text">禁排时段</div></td>`;
          }
          const hit = (room.reservations || []).find((r) =>
            overlapsSlot(r.start, r.end, col.start, col.end)
          );

          if (!hit) {
            if (isBroken) {
              return `<td class="slot-cell broken-slot" title="空调故障停用，请修复后再排课">
                <div style="height:100%;display:flex;align-items:center;justify-content:center;color:#dc2626;font-size:11.5px;font-weight:600;">❄️ 空调故障禁排</div>
              </td>`;
            }
            return `<td class="slot-cell empty-slot" data-room-id="${room.classroom_id}" data-room-code="${escapeHtml(room.code)}" data-sh="${col.sh}" data-eh="${col.eh}">
              <div class="empty-slot-hint">+ 点击排课</div>
            </td>`;
          }

          if (hit.reserve_type === "session" && hit.session_id) {
            const cls = hit.session_status === "completed" ? "type-completed" : "type-scheduled";
            const modeText = hit.class_mode === "one_on_one" ? "1对1" : "小班";
            const stuText = Array.isArray(hit.student_names) ? hit.student_names.join("、") : "";
            return `<td class="slot-cell">
              <div class="slot-block ${cls}" data-session-id="${hit.session_id}">
                <div>
                  <div class="slot-block-title">
                    <span>${escapeHtml(hit.subject || "课程")} · ${escapeHtml(hit.teacher_name || "")}</span>
                    <span class="badge ${hit.session_status === "completed" ? "badge-green" : "badge-blue"}" style="font-size:10.5px;padding:1px 6px;">${modeText}</span>
                  </div>
                  <div class="slot-block-sub" title="${escapeHtml(stuText)}">学生(${hit.student_count || 0})：${escapeHtml(stuText)}</div>
                </div>
                <div class="slot-block-foot">
                  <span>#${hit.session_id} · ${escapeHtml(hit.start)}-${escapeHtml(hit.end)}</span>
                  <span>${hit.session_status === "completed" ? "已考勤" : "管理 ▸"}</span>
                </div>
              </div>
            </td>`;
          }

          const rentalCls = hit.reserve_type === "maintenance" ? "type-maintenance" : "type-rental";
          const rentalTag = hit.reserve_type === "maintenance" ? "维修停用" : "外部出租";
          return `<td class="slot-cell">
            <div class="slot-block ${rentalCls}" data-reservation-id="${hit.reservation_id}" data-res-note="${escapeHtml(hit.note)}" data-res-window="${escapeHtml(hit.start)}-${escapeHtml(hit.end)}" data-room-code="${escapeHtml(room.code)}">
              <div>
                <div class="slot-block-title">
                  <span>${rentalTag}</span>
                  <span style="font-size:11px;">${escapeHtml(hit.start)}-${escapeHtml(hit.end)}</span>
                </div>
                <div class="slot-block-sub">${escapeHtml(hit.note || rentalTag)}</div>
              </div>
              <div class="slot-block-foot">
                <span>占用 #${hit.reservation_id}</span>
                <span>释放 ▸</span>
              </div>
            </div>
          </td>`;
        }).join("");

        return `
          <tr>
            <td class="room-cell">
              <div class="room-code">${escapeHtml(room.code)}</div>
              <div class="room-meta">${escapeHtml(room.suite_name)} · ${posLabel} · 容纳 ${room.capacity} 人</div>
              <div class="room-badges">
                ${room.has_multimedia ? `<span class="badge badge-purple">📽️ 投屏</span>` : ""}
                ${
                  isBroken
                    ? `<span class="badge badge-red">❄️ 空调故障</span>`
                    : `<span class="badge badge-green">空调正常</span>`
                }
              </div>
            </td>
            ${slotCells}
          </tr>
        `;
      })
      .join("");

    matrixHolder.innerHTML = `
      <table class="schedule-matrix">
        <thead>
          <tr>
            <th class="col-room">套房教室资产</th>
            ${theadCols}
          </tr>
        </thead>
        <tbody>${tbodyRows}</tbody>
      </table>
    `;

    // 绑定空白格快速排课
    matrixHolder.querySelectorAll(".empty-slot").forEach((cell) => {
      cell.addEventListener("click", () => {
        openQuickScheduleModal({
          classroomId: Number(cell.dataset.roomId),
          classroomCode: cell.dataset.roomCode,
          startHour: Number(cell.dataset.sh),
          endHour: Number(cell.dataset.eh),
        });
      });
    });

    // 绑定已有课次详情/插班/点名/应急调课/取消
    matrixHolder.querySelectorAll(".slot-block[data-session-id]").forEach((blk) => {
      blk.addEventListener("click", () => {
        openSessionDetailModal(Number(blk.dataset.sessionId));
      });
    });

    // 绑定外部出租释放
    matrixHolder.querySelectorAll(".slot-block[data-reservation-id]").forEach((blk) => {
      blk.addEventListener("click", () => {
        const resId = Number(blk.dataset.reservationId);
        openModal(
          `外部出租 / 维修占用详情 (#${resId})`,
          `
            <p style="margin-bottom:10px;">教室：<strong>${escapeHtml(blk.dataset.roomCode)}</strong> ｜ 时段：<code>${escapeHtml(blk.dataset.resWindow)}</code></p>
            <p style="margin-bottom:18px;color:var(--text-secondary);">备注：${escapeHtml(blk.dataset.resNote || "无")}</p>
            <div style="display:flex;justify-content:flex-end;gap:10px;">
              <button class="btn" id="res-cancel-close">关闭</button>
              <button class="btn btn-danger" id="res-release-confirm">释放该时段占用</button>
            </div>
          `,
          {
            onMount: (root) => {
              root.querySelector("#res-cancel-close")?.addEventListener("click", closeModal);
              root.querySelector("#res-release-confirm")?.addEventListener("click", async () => {
                await apiRequest(`/reservations/${resId}`, { method: "DELETE" });
                showToast("教室占用已释放", "success");
                closeModal();
                reloadBoard();
              });
            },
          }
        );
      });
    });
  }

  // 快速新建排课弹窗
  function openQuickScheduleModal({ classroomId, classroomCode, startHour, endHour }) {
    const room = classroomsCache.find((c) => c.id === classroomId);
    openModal(
      `快速新建排课 · ${classroomCode} (${selectedDate} ${String(startHour).padStart(2, "0")}:00-${String(endHour).padStart(2, "0")}:00)`,
      `
        <form id="quick-session-form" class="form-grid">
          <div class="form-group">
            <label class="form-label">任课老师</label>
            <select class="select" name="teacher_id" id="qs-teacher" required>
              ${teachersCache
                .map(
                  (t) =>
                    `<option value="${t.id}" data-subject="${escapeHtml(t.subject)}">${escapeHtml(t.name)} (${escapeHtml(t.subject)} · ${t.tier === "pro" ? "专业老师" : "兼职大学生"})</option>`
                )
                .join("")}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">讲授科目</label>
            <input class="input" name="subject" id="qs-subject" value="${escapeHtml(teachersCache[0]?.subject || "数学")}" required />
          </div>
          <div class="form-group">
            <label class="form-label">班型模式</label>
            <select class="select" name="class_mode" id="qs-mode">
              <option value="small_class">小班课 (small_class)</option>
              <option value="one_on_one">一对一 (one_on_one)</option>
            </select>
          </div>
          <div class="form-group" style="justify-content:flex-end;">
            <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;padding-bottom:8px;">
              <input type="checkbox" id="qs-mm" ${room?.has_multimedia ? "" : "disabled"} />
              <span>需要多媒体投屏 ${room?.has_multimedia ? "(本教室支持)" : "(本教室无投屏)"}</span>
            </label>
          </div>
          <div class="form-group full">
            <label class="form-label">选择上课学生（教室容量上限 ${room?.capacity || 6} 人，自动启用 PG GiST 防分身锁）</label>
            <div class="student-check-grid">
              ${studentsCache
                .map(
                  (s) => `
                  <label class="student-check-item">
                    <input type="checkbox" name="stu" value="${s.id}" />
                    <span>${escapeHtml(s.name)} <small style="color:var(--text-muted);">(${escapeHtml(s.grade_level)})</small></span>
                  </label>
                `
                )
                .join("")}
            </div>
          </div>
          <div class="form-group full" style="display:flex;flex-direction:row;justify-content:flex-end;gap:10px;margin-top:6px;">
            <button type="button" class="btn" id="qs-cancel">取消</button>
            <button type="submit" class="btn btn-primary">确认排课并加锁</button>
          </div>
        </form>
      `,
      {
        onMount: (root) => {
          const tSel = root.querySelector("#qs-teacher");
          const subjIn = root.querySelector("#qs-subject");
          const modeSel = root.querySelector("#qs-mode");

          tSel?.addEventListener("change", () => {
            const opt = tSel.selectedOptions[0];
            if (opt?.dataset.subject) subjIn.value = opt.dataset.subject;
          });

          root.querySelectorAll("input[name='stu']").forEach((chk) => {
            chk.addEventListener("change", () => {
              const cnt = root.querySelectorAll("input[name='stu']:checked").length;
              if (cnt === 1) modeSel.value = "one_on_one";
              else if (cnt > 1) modeSel.value = "small_class";
            });
          });

          root.querySelector("#qs-cancel")?.addEventListener("click", closeModal);
          root.querySelector("#quick-session-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const sids = Array.from(root.querySelectorAll("input[name='stu']:checked")).map((el) =>
              Number(el.value)
            );
            if (sids.length === 0) {
              showToast("请至少勾选 1 名上课学生", "warning");
              return;
            }
            await apiRequest("/sessions", {
              method: "POST",
              body: {
                subject: subjIn.value.trim(),
                class_mode: modeSel.value,
                teacher_id: Number(tSel.value),
                classroom_id: classroomId,
                start_time: isoWithOffset(selectedDate, startHour),
                end_time: isoWithOffset(selectedDate, endHour),
                student_ids: sids,
                requires_multimedia: Boolean(root.querySelector("#qs-mm")?.checked),
              },
            });
            showToast("排课成功！教室与师生 GiST 防撞锁已生效", "success");
            closeModal();
            reloadBoard();
          });
        },
      }
    );
  }

  // 登记外部出租弹窗
  function openExternalRentalModal() {
    openModal(
      `登记教室外部出租 / 维修占用 (${selectedDate})`,
      `
        <form id="rental-form" class="form-grid">
          <div class="form-group">
            <label class="form-label">目标教室</label>
            <select class="select" id="rent-room">
              ${classroomsCache
                .map((c) => `<option value="${c.id}">${escapeHtml(c.code)} (${escapeHtml(c.suite_name)} · ${c.capacity}人)</option>`)
                .join("")}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">占用类型</label>
            <select class="select" id="rent-type">
              <option value="external_rental">外部出租 (external_rental)</option>
              <option value="maintenance">空调/设施维修 (maintenance)</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">开始时间 (整点)</label>
            <select class="select" id="rent-sh">
              ${[8, 10, 12, 13, 15, 17, 18].map((h) => `<option value="${h}">${String(h).padStart(2, "0")}:00</option>`).join("")}
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">结束时间 (整点)</label>
            <select class="select" id="rent-eh">
              ${[10, 12, 15, 17, 20].map((h) => `<option value="${h}" ${h === 12 ? "selected" : ""}>${String(h).padStart(2, "0")}:00</option>`).join("")}
            </select>
          </div>
          <div class="form-group full">
            <label class="form-label">承租方 / 备注说明</label>
            <input class="input" id="rent-note" placeholder="如：外部整段出租 - 周末围棋社 / 空调漏水检修" value="外部整段出租" />
          </div>
          <div class="form-group full" style="display:flex;flex-direction:row;justify-content:flex-end;gap:10px;">
            <button type="button" class="btn" id="rent-cancel">取消</button>
            <button type="submit" class="btn btn-primary">提交占用防撞</button>
          </div>
        </form>
      `,
      {
        onMount: (root) => {
          root.querySelector("#rent-cancel")?.addEventListener("click", closeModal);
          root.querySelector("#rental-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const sh = Number(root.querySelector("#rent-sh").value);
            const eh = Number(root.querySelector("#rent-eh").value);
            await apiRequest("/reservations", {
              method: "POST",
              body: {
                classroom_id: Number(root.querySelector("#rent-room").value),
                reserve_type: root.querySelector("#rent-type").value,
                start_time: isoWithOffset(selectedDate, sh),
                end_time: isoWithOffset(selectedDate, eh),
                note: root.querySelector("#rent-note").value.trim(),
              },
            });
            showToast("教室占用登记成功！", "success");
            closeModal();
            reloadBoard();
          });
        },
      }
    );
  }

  // 已有课次全功能管理弹窗（概览/插班/点名计费/应急调课/取消）
  async function openSessionDetailModal(sessionId) {
    const [sess, catchupData] = await Promise.all([
      apiRequest(`/sessions/${sessionId}`),
      apiRequest(`/sessions/${sessionId}/pending-catchups`),
    ]);
    const pendingCatchups = catchupData.pending_catchups || [];
    const enrolledIds = new Set((sess.students || []).map((s) => s.student_id));
    const availableDropInStudents = studentsCache.filter((s) => !enrolledIds.has(s.id));
    const hasFinancialLock = Boolean(sess.payout_id) || (sess.students || []).some((s) => s.bill_id);

    openModal(
      `课次 #${sess.id} · ${sess.subject} (${sess.date} ${sess.time_window} · ${sess.classroom_code})`,
      `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:14px;">
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <span class="badge badge-blue">任课老师：${escapeHtml(sess.teacher_name)} (${sess.teacher_tier === "pro" ? "专业老师" : "兼职大学生"})</span>
            <span class="badge badge-slate">班型：${sess.class_mode === "one_on_one" ? "一对一" : "小班课"}</span>
            <span class="badge ${sess.status === "completed" ? "badge-green" : sess.status === "cancelled" ? "badge-red" : "badge-amber"}">状态：${escapeHtml(sess.status)}</span>
            ${
              sess.status === "completed"
                ? `<span class="badge badge-purple">老师课酬 ¥${escapeHtml(sess.teacher_payout_snapshot)} ｜ 均摊尾差 ¥${escapeHtml(sess.rounding_variance)}</span>`
                : ""
            }
          </div>
          ${
            hasFinancialLock
              ? `<span class="badge badge-red">🔒 已关联账单/课酬单（修改需先在财务中心红冲作废）</span>`
              : ""
          }
        </div>

        ${
          pendingCatchups.length > 0
            ? `
            <div style="background:var(--warning-soft);border:1px solid var(--warning-border);border-radius:8px;padding:10px 12px;margin-bottom:14px;font-size:12.5px;color:#92400e;">
              <strong>📌 课前补进度提醒：</strong>本班有 ${pendingCatchups.length} 条历史请假落下的待补知识点，可在下方点名时勾选核销：
              <ul style="padding-left:18px;margin-top:4px;">
                ${pendingCatchups
                  .map(
                    (c) =>
                      `<li><strong>${escapeHtml(c.student_name)}</strong> (${escapeHtml(c.missed_date)})：<code>${escapeHtml(c.missed_topic || "未填")}</code></li>`
                  )
                  .join("")}
              </ul>
            </div>
          `
            : ""
        }

        <div class="tabs-bar" id="sess-modal-tabs">
          <button class="tab-btn active" data-tab="attendance">1. 考勤点名与双边计费</button>
          <button class="tab-btn" data-tab="dropin">2. 名单与临时插班 (${sess.students.length})</button>
          <button class="tab-btn" data-tab="disrupt">3. 应急调课 (三级重排)</button>
        </div>

        <!-- Tab 1: 考勤点名 -->
        <div class="sess-tab-pane" data-pane="attendance">
          <form id="att-submit-form">
            <div class="form-group" style="margin-bottom:12px;">
              <label class="form-label">本节讲授知识点 (topic_taught，请假学生将自动挂起此知识点待补)</label>
              <input class="input" id="att-topic" value="${escapeHtml(sess.topic_taught || `${sess.subject}专题精讲`)}" required />
            </div>

            <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px;margin-bottom:12px;">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>学生姓名</th>
                    <th>报名类型</th>
                    <th>当前课时费</th>
                    <th>考勤点名状态</th>
                  </tr>
                </thead>
                <tbody>
                  ${(sess.students || [])
                    .map(
                      (stu) => `
                    <tr>
                      <td><strong>${escapeHtml(stu.student_name)}</strong> ${stu.bill_id ? `<span class="badge badge-red">账单#${stu.bill_id}</span>` : ""}</td>
                      <td><span class="badge ${stu.enrollment_type === "drop_in" ? "badge-purple" : "badge-slate"}">${stu.enrollment_type === "drop_in" ? "临时插班" : "正式"}</span></td>
                      <td>¥${escapeHtml(stu.billable_amount)}</td>
                      <td>
                        <select class="select att-stu-status" data-sid="${stu.student_id}" style="width:170px;padding:5px 8px;">
                          <option value="present" ${stu.attendance_status === "present" || stu.attendance_status === "pending" ? "selected" : ""}>正常出勤 (全额计费)</option>
                          <option value="late" ${stu.attendance_status === "late" ? "selected" : ""}>迟到 (照常全额计费)</option>
                          <option value="early_leave" ${stu.attendance_status === "early_leave" ? "selected" : ""}>早退 (照常全额计费)</option>
                          <option value="leave" ${stu.attendance_status === "leave" ? "selected" : ""}>请假 (0元 + 挂起补进度)</option>
                        </select>
                      </td>
                    </tr>
                  `
                    )
                    .join("")}
                </tbody>
              </table>
            </div>

            ${
              pendingCatchups.length > 0
                ? `
                <div class="form-group" style="margin-bottom:12px;">
                  <label class="form-label">顺带核销本节课已补完的历史缺课记录：</label>
                  <div style="display:flex;flex-direction:column;gap:6px;">
                    ${pendingCatchups
                      .map(
                        (c) => `
                      <label style="display:flex;align-items:center;gap:8px;font-size:12.5px;">
                        <input type="checkbox" class="att-catchup-chk" value="${c.record_id}" />
                        <span>核销 <strong>${escapeHtml(c.student_name)}</strong> 缺课知识点：${escapeHtml(c.missed_topic)} (${escapeHtml(c.missed_date)})</span>
                      </label>
                    `
                      )
                      .join("")}
                  </div>
                </div>
              `
                : ""
            }

            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:14px;">
              <button type="button" class="btn btn-danger" id="sess-cancel-btn" ${sess.status === "cancelled" ? "disabled" : ""}>取消本节课次</button>
              <button type="submit" class="btn btn-success">提交考勤并核算双边费用</button>
            </div>
          </form>
        </div>

        <!-- Tab 2: 临时插班 -->
        <div class="sess-tab-pane hidden" data-pane="dropin">
          <div style="margin-bottom:14px;font-size:13px;color:var(--text-secondary);">
            当前报名人数：<strong>${sess.students.length}</strong> 人。临时插班将自动通过 PostgreSQL <code>person_reservations</code> GiST 约束校验该学生是否有同时段其他课冲突。
          </div>
          ${
            sess.status === "scheduled" && availableDropInStudents.length > 0
              ? `
              <div style="display:flex;gap:10px;align-items:center;margin-bottom:14px;">
                <select class="select" id="dropin-student-select" style="max-width:260px;">
                  ${availableDropInStudents
                    .map((s) => `<option value="${s.id}">${escapeHtml(s.name)} (${escapeHtml(s.grade_level)})</option>`)
                    .join("")}
                </select>
                <button class="btn btn-primary" id="dropin-submit-btn">+ 登记临时插班生</button>
              </div>
            `
              : `<p style="color:var(--text-muted);margin-bottom:12px;">该课次已结束或无剩余可插班学生。</p>`
          }
        </div>

        <!-- Tab 3: 应急调课 -->
        <div class="sess-tab-pane hidden" data-pane="disrupt">
          <div class="form-grid" style="margin-bottom:12px;">
            <div class="form-group">
              <label class="form-label">调课 / 换教室原因</label>
              <input class="input" id="disrupt-reason" value="老师申请换教室" placeholder="如：老师申请换教室 / 老师下午看病" />
            </div>
            <div class="form-group">
              <label class="form-label">指定期望目标教室（可选，留空则自动推荐全部空教室）</label>
              <select class="select" id="disrupt-pref-room">
                <option value="">-- 不限定（由引擎自动优选） --</option>
                ${classroomsCache
                  .filter((c) => c.id !== sess.classroom_id)
                  .map(
                    (c) =>
                      `<option value="${escapeHtml(c.code)}">${escapeHtml(c.code)} (${escapeHtml(c.suite_name)} · 容量${c.capacity}人${c.has_multimedia ? " · 投屏" : ""})</option>`
                  )
                  .join("")}
              </select>
            </div>
            <div class="form-group">
              <label class="form-label">改期时段偏好（若需改时间）</label>
              <select class="select" id="disrupt-period">
                <option value="morning">上午优先 (morning)</option>
                <option value="afternoon">下午优先 (afternoon)</option>
                <option value="evening">晚上优先 (evening)</option>
                <option value="any">全天任意槽位 (any)</option>
              </select>
            </div>
          </div>
          <button class="btn btn-primary" id="disrupt-propose-btn">生成调课/换教室审批草案</button>
          <div id="disrupt-result-slot" style="margin-top:12px;"></div>
        </div>
      `,
      {
        wide: true,
        onMount: (root) => {
          root.querySelectorAll("#sess-modal-tabs .tab-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
              root.querySelectorAll("#sess-modal-tabs .tab-btn").forEach((b) => b.classList.remove("active"));
              btn.classList.add("active");
              const t = btn.dataset.tab;
              root.querySelectorAll(".sess-tab-pane").forEach((p) => {
                p.classList.toggle("hidden", p.dataset.pane !== t);
              });
            });
          });

          // 提交考勤
          root.querySelector("#att-submit-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const entries = Array.from(root.querySelectorAll(".att-stu-status")).map((sel) => ({
              student_id: Number(sel.dataset.sid),
              status: sel.value,
            }));
            const caughtIds = Array.from(root.querySelectorAll(".att-catchup-chk:checked")).map((c) =>
              Number(c.value)
            );
            const res = await apiRequest(`/sessions/${sessionId}/attendance`, {
              method: "POST",
              body: {
                topic_taught: root.querySelector("#att-topic").value.trim(),
                entries,
                caught_up_record_ids: caughtIds,
              },
            });
            showToast(
              `考勤已结算！实到 ${res.attended_count} 人，老师课酬 ¥${res.teacher_payout}，学生单价 ¥${res.student_unit_fee}，均摊尾差 ¥${res.rounding_variance}`,
              "success",
              5200
            );
            closeModal();
            reloadBoard();
          });

          // 取消课次
          root.querySelector("#sess-cancel-btn")?.addEventListener("click", async () => {
            await apiRequest(`/sessions/${sessionId}/cancel`, {
              method: "POST",
              body: { reason: "排课看板手动取消" },
            });
            showToast(`课次 #${sessionId} 已取消并释放全部教室与师生占用`, "info");
            closeModal();
            reloadBoard();
          });

          // 临时插班
          root.querySelector("#dropin-submit-btn")?.addEventListener("click", async () => {
            const sid = Number(root.querySelector("#dropin-student-select").value);
            await apiRequest(`/sessions/${sessionId}/drop-in`, {
              method: "POST",
              body: { student_id: sid },
            });
            showToast("临时插班登记成功！", "success");
            closeModal();
            reloadBoard();
          });

          // 发起应急调课草案
          root.querySelector("#disrupt-propose-btn")?.addEventListener("click", async () => {
            const slot = root.querySelector("#disrupt-result-slot");
            const prefRoom = root.querySelector("#disrupt-pref-room")?.value || null;
            slot.innerHTML = `<div style="color:var(--text-secondary);font-size:13px;">正在执行硬约束防撞校验与重排打分...</div>`;
            const res = await apiRequest("/disruptions/propose", {
              method: "POST",
              body: {
                session_id: sessionId,
                reason: root.querySelector("#disrupt-reason").value.trim() || "申请调课/换教室",
                preferred_period: root.querySelector("#disrupt-period").value,
                preferred_classroom_code: prefRoom,
              },
            });
            refreshPendingDraftBadge();
            slot.innerHTML = "";
            slot.appendChild(
              createHitlDraftCardElement(
                {
                  draft_id: res.draft_id,
                  action_type: "reschedule",
                  summary: `课次 #${sessionId} 应急重排候选方案`,
                  status: res.status,
                  validation_report: res.report,
                },
                {
                  onUpdated: () => {
                    reloadBoard();
                  },
                }
              )
            );
          });
        },
      }
    );
  }

  // OR-Tools CP-SAT 智能批量排课弹窗
  function openOrToolsBatchModal() {
    let tasksState = [
      {
        subject: teachersCache[3]?.subject || "物理",
        teacher_id: teachersCache[3]?.id || teachersCache[0]?.id,
        student_ids: studentsCache.slice(0, 3).map((s) => s.id),
        requires_multimedia: true,
      },
      {
        subject: teachersCache[0]?.subject || "数学",
        teacher_id: teachersCache[0]?.id,
        student_ids: studentsCache.slice(0, 2).map((s) => s.id),
        requires_multimedia: false,
      },
    ];

    openModal(
      "⚡ Google OR-Tools CP-SAT 单日全局最优批量排课",
      `
        <div style="background:var(--primary-soft);border:1px solid var(--primary-border);border-radius:8px;padding:10px 13px;font-size:12.5px;color:#1e3a8a;margin-bottom:14px;">
          <strong>约束求解说明：</strong>自动避开 <code>12:00-13:00</code> 与 <code>17:00-18:00</code> 用餐禁排窗、排除已外租与空调故障教室、匹配容量与投屏，并<strong>最小化同一学生跨半天大空窗</strong>驱动紧凑连排。
        </div>

        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:8px;">
            <label class="form-label">目标排课日期：</label>
            <input type="date" class="input" id="ort-date" value="${escapeHtml(selectedDate)}" style="width:155px;" />
          </div>
          <button type="button" class="btn btn-sm" id="ort-add-task-btn">+ 添加待排课程任务</button>
        </div>

        <div id="ort-tasks-holder" style="display:flex;flex-direction:column;gap:10px;margin-bottom:14px;"></div>

        <div style="display:flex;justify-content:flex-end;gap:10px;border-top:1px solid var(--border);padding-top:12px;">
          <button type="button" class="btn" id="ort-preview-btn">🧮 运行 CP-SAT 求解预览</button>
          <button type="button" class="btn btn-primary" id="ort-commit-btn">✅ 求解并一键原子落库</button>
        </div>

        <div id="ort-result-holder" style="margin-top:14px;"></div>
      `,
      {
        wide: true,
        onMount: (root) => {
          const tasksHolder = root.querySelector("#ort-tasks-holder");
          const resultHolder = root.querySelector("#ort-result-holder");

          function renderTaskCards() {
            tasksHolder.innerHTML = tasksState
              .map(
                (task, idx) => `
                <div class="card" style="padding:11px 13px;background:#fcfdff;" data-tidx="${idx}">
                  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
                    <strong style="font-size:13px;">待排任务 #${idx + 1}</strong>
                    ${
                      tasksState.length > 1
                        ? `<button type="button" class="btn btn-danger btn-sm ort-remove-task" data-idx="${idx}">移除</button>`
                        : ""
                    }
                  </div>
                  <div style="display:grid;grid-template-columns:1fr 1fr auto;gap:10px;align-items:center;margin-bottom:8px;">
                    <select class="select ort-teacher" data-idx="${idx}">
                      ${teachersCache
                        .map(
                          (t) =>
                            `<option value="${t.id}" data-subj="${escapeHtml(t.subject)}" ${t.id === task.teacher_id ? "selected" : ""}>${escapeHtml(t.name)} (${escapeHtml(t.subject)})</option>`
                        )
                        .join("")}
                    </select>
                    <input class="input ort-subject" data-idx="${idx}" value="${escapeHtml(task.subject)}" placeholder="科目" />
                    <label style="display:flex;align-items:center;gap:5px;font-size:12.5px;cursor:pointer;">
                      <input type="checkbox" class="ort-mm" data-idx="${idx}" ${task.requires_multimedia ? "checked" : ""} />
                      <span>需投屏</span>
                    </label>
                  </div>
                  <div style="display:flex;flex-wrap:wrap;gap:6px;">
                    ${studentsCache
                      .map(
                        (s) => `
                        <label style="display:inline-flex;align-items:center;gap:4px;font-size:12px;background:#fff;border:1px solid var(--border);padding:3px 7px;border-radius:6px;cursor:pointer;">
                          <input type="checkbox" class="ort-stu" data-idx="${idx}" value="${s.id}" ${task.student_ids.includes(s.id) ? "checked" : ""} />
                          <span>${escapeHtml(s.name)}</span>
                        </label>
                      `
                      )
                      .join("")}
                  </div>
                </div>
              `
              )
              .join("");

            tasksHolder.querySelectorAll(".ort-teacher").forEach((sel) => {
              sel.addEventListener("change", () => {
                const i = Number(sel.dataset.idx);
                tasksState[i].teacher_id = Number(sel.value);
                const subj = sel.selectedOptions[0]?.dataset.subj;
                if (subj) {
                  tasksState[i].subject = subj;
                  renderTaskCards();
                }
              });
            });
            tasksHolder.querySelectorAll(".ort-subject").forEach((inp) => {
              inp.addEventListener("input", () => {
                tasksState[Number(inp.dataset.idx)].subject = inp.value.trim();
              });
            });
            tasksHolder.querySelectorAll(".ort-mm").forEach((chk) => {
              chk.addEventListener("change", () => {
                tasksState[Number(chk.dataset.idx)].requires_multimedia = chk.checked;
              });
            });
            tasksHolder.querySelectorAll(".ort-stu").forEach((chk) => {
              chk.addEventListener("change", () => {
                const i = Number(chk.dataset.idx);
                const checked = Array.from(
                  tasksHolder.querySelectorAll(`.ort-stu[data-idx="${i}"]:checked`)
                ).map((c) => Number(c.value));
                tasksState[i].student_ids = checked;
              });
            });
            tasksHolder.querySelectorAll(".ort-remove-task").forEach((btn) => {
              btn.addEventListener("click", () => {
                tasksState.splice(Number(btn.dataset.idx), 1);
                renderTaskCards();
              });
            });
          }

          async function runOptimize(commitFlag) {
            for (let i = 0; i < tasksState.length; i++) {
              if (!tasksState[i].student_ids.length) {
                showToast(`任务 #${i + 1} 至少需要选择 1 名学生`, "warning");
                return;
              }
            }
            const targetDate = root.querySelector("#ort-date").value;
            resultHolder.innerHTML = `<div style="color:var(--primary);font-size:13px;">正在运行 Google OR-Tools CP-SAT 求解器...</div>`;

            const res = await apiRequest("/schedules/optimize", {
              method: "POST",
              body: {
                target_date: targetDate,
                commit: commitFlag,
                tasks: tasksState,
              },
            });

            if (!res.feasible) {
              resultHolder.innerHTML = `<div style="background:var(--danger-soft);border:1px solid var(--danger-border);color:var(--danger);padding:11px 14px;border-radius:8px;font-size:13px;">❌ 无可行排课解：${escapeHtml(res.message || "请检查当日师生与教室冲突")}</div>`;
              return;
            }

            resultHolder.innerHTML = `
              <div style="background:var(--success-soft);border:1px solid var(--success-border);color:#065f46;padding:10px 14px;border-radius:8px;margin-bottom:10px;font-size:13px;font-weight:600;">
                ${commitFlag ? `✅ 已原子落库 ${res.committed_session_ids.length} 节课次！` : `✨ OR-Tools 求得全局最优无冲突方案（共 ${res.assignments.length} 节）：`}
              </div>
              <div class="table-wrap" style="border:1px solid var(--border);border-radius:8px;">
                <table class="data-table">
                  <thead>
                    <tr>
                      <th>标准槽位</th>
                      <th>分配教室</th>
                      <th>科目</th>
                      <th>老师</th>
                      <th>学生名单</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${res.assignments
                      .map(
                        (a) => `
                      <tr>
                        <td><code>${escapeHtml(a.time_window)}</code></td>
                        <td><strong>${escapeHtml(a.classroom_code)}</strong> ${a.requires_multimedia ? `<span class="badge badge-purple">投屏</span>` : ""}</td>
                        <td>${escapeHtml(a.subject)}</td>
                        <td>${escapeHtml(a.teacher_name)}</td>
                        <td>${escapeHtml((a.student_names || []).join("、"))}</td>
                      </tr>
                    `
                      )
                      .join("")}
                  </tbody>
                </table>
              </div>
            `;

            if (commitFlag) {
              selectedDate = targetDate;
              dateInput.value = selectedDate;
              showToast(`OR-Tools 批量排课完成，共创建 ${res.committed_session_ids.length} 节课`, "success");
              reloadBoard();
            }
          }

          root.querySelector("#ort-add-task-btn")?.addEventListener("click", () => {
            tasksState.push({
              subject: teachersCache[0]?.subject || "数学",
              teacher_id: teachersCache[0]?.id,
              student_ids: studentsCache.slice(0, 2).map((s) => s.id),
              requires_multimedia: false,
            });
            renderTaskCards();
          });

          root.querySelector("#ort-preview-btn")?.addEventListener("click", () => runOptimize(false));
          root.querySelector("#ort-commit-btn")?.addEventListener("click", () => runOptimize(true));

          renderTaskCards();
        },
      }
    );
  }

  // 日期导航绑定
  dateInput.addEventListener("change", () => {
    if (dateInput.value) {
      selectedDate = dateInput.value;
      reloadBoard();
    }
  });
  container.querySelector("#date-prev-btn")?.addEventListener("click", () => {
    selectedDate = shiftDateStr(selectedDate, -1);
    dateInput.value = selectedDate;
    reloadBoard();
  });
  container.querySelector("#date-next-btn")?.addEventListener("click", () => {
    selectedDate = shiftDateStr(selectedDate, 1);
    dateInput.value = selectedDate;
    reloadBoard();
  });
  container.querySelector("#date-today-btn")?.addEventListener("click", () => {
    selectedDate = todayStr(0);
    dateInput.value = selectedDate;
    reloadBoard();
  });
  container.querySelector("#date-tomorrow-btn")?.addEventListener("click", () => {
    selectedDate = todayStr(1);
    dateInput.value = selectedDate;
    reloadBoard();
  });

  container.querySelector("#export-csv-btn")?.addEventListener("click", () => {
    const url = `/api/v1/sessions/export.csv?start_date=${encodeURIComponent(selectedDate)}&end_date=${encodeURIComponent(selectedDate)}`;
    window.open(url, "_blank");
    showToast(`正在导出 ${selectedDate} 排课与课酬 CSV 台账（兼容 Excel）`, "success");
  });
  container.querySelector("#open-rental-modal-btn")?.addEventListener("click", openExternalRentalModal);
  container.querySelector("#open-ortools-modal-btn")?.addEventListener("click", openOrToolsBatchModal);

  reloadBoard();
}
