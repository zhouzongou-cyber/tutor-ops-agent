import { apiRequest } from "../api.js?v=5.0.1";
import { closeModal, escapeHtml, openModal, showToast } from "../utils.js?v=5.0.1";

let activeResTab = "classrooms";

function formatPayoutSummary(t) {
  const cfg = t.payout_config || {};
  if (t.payout_strategy === "fixed_per_session") {
    return `固定 ¥${cfg.fixed ?? 1200} / 节（专业小班由实到学生动态均摊）`;
  }
  const base1v1 = cfg.one_on_one ?? 200;
  const baseSmall = cfg.small_class_base ?? 250;
  const tiers = Array.isArray(cfg.tiers)
    ? cfg.tiers.map((x) => `${x.min}-${x.max}人:¥${x.amount}`).join("，")
    : "";
  return `1对1 ¥${base1v1} ｜ 小班基数 ¥${baseSmall}${tiers ? `（阶梯 ${tiers}）` : ""}`;
}

export async function renderResourcesView(container) {
  container.innerHTML = `
    <div class="page-pad">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
        <div class="tabs-bar" id="res-tabs">
          <button class="tab-btn ${activeResTab === "classrooms" ? "active" : ""}" data-tab="classrooms">教室资产</button>
          <button class="tab-btn ${activeResTab === "teachers" ? "active" : ""}" data-tab="teachers">师资与课酬</button>
          <button class="tab-btn ${activeResTab === "students" ? "active" : ""}" data-tab="students">学生档案</button>
        </div>
        <div id="res-primary-action"></div>
      </div>

      <div id="res-kpi-area"></div>
      <div class="card" id="res-table-card"></div>
    </div>
  `;

  const actionSlot = container.querySelector("#res-primary-action");
  const kpiArea = container.querySelector("#res-kpi-area");
  const tableCard = container.querySelector("#res-table-card");

  container.querySelectorAll("#res-tabs .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeResTab = btn.dataset.tab;
      renderResourcesView(container);
    });
  });

  if (activeResTab === "classrooms") {
    await loadClassroomsTab();
  } else if (activeResTab === "teachers") {
    await loadTeachersTab();
  } else {
    await loadStudentsTab();
  }

  // ==================== Tab 1: 教室资产 ====================
  async function loadClassroomsTab() {
    const rooms = await apiRequest("/classrooms");
    const totalSeats = rooms.reduce((s, r) => s + r.capacity, 0);
    const mmCount = rooms.filter((r) => r.has_multimedia).length;
    const brokenCount = rooms.filter((r) => r.ac_status !== "normal").length;

    actionSlot.innerHTML = `<button class="btn btn-primary" id="add-room-btn">+ 新增教室资产</button>`;
    kpiArea.innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">教室总规模</div>
          <div class="kpi-value">${rooms.length} 间</div>
          <div class="kpi-sub">支持动态扩缩套房与里/外间</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">总承载座位数</div>
          <div class="kpi-value">${totalSeats} 座</div>
          <div class="kpi-sub">含 >=10 人大班教室 ${rooms.filter((r) => r.capacity >= 10).length} 间</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">多媒体投屏教室</div>
          <div class="kpi-value">${mmCount} 间</div>
          <div class="kpi-sub">排课自动优先保护稀缺投屏资源</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">空调运行状态</div>
          <div class="kpi-value">${rooms.length - brokenCount} 正常 / ${brokenCount} 故障</div>
          <div class="kpi-sub">故障教室自动从排课候选池剔除</div>
        </div>
      </div>
    `;

    tableCard.innerHTML = `
      <div class="card-header">
        <span class="card-title">套房教室资产列表</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>ID</th>
              <th>教室编号</th>
              <th>所属套房</th>
              <th>里/外位置</th>
              <th>容量上限</th>
              <th>多媒体投屏</th>
              <th>空调状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${rooms
              .map(
                (r) => `
              <tr>
                <td>#${r.id}</td>
                <td><strong>${escapeHtml(r.code)}</strong></td>
                <td>${escapeHtml(r.suite_name)}</td>
                <td><span class="badge badge-slate">${r.room_position === "inner" ? "里间 (inner)" : "外间 (outer)"}</span></td>
                <td>${r.capacity} 人</td>
                <td>${r.has_multimedia ? `<span class="badge badge-purple">📽️ 已配备投屏</span>` : `<span class="badge badge-slate">无</span>`}</td>
                <td>${r.ac_status === "normal" ? `<span class="badge badge-green">正常运行</span>` : `<span class="badge badge-red">❄️ 故障报修中</span>`}</td>
                <td style="display:flex;gap:6px;flex-wrap:wrap;">
                  <button class="btn btn-sm ${r.ac_status === "normal" ? "btn-warning" : "btn-success"} toggle-ac-btn" data-code="${escapeHtml(r.code)}" data-next="${r.ac_status === "normal" ? "broken" : "normal"}">
                    ${r.ac_status === "normal" ? "标记空调故障" : "恢复空调正常"}
                  </button>
                  <button class="btn btn-sm edit-room-btn" data-id="${r.id}">编辑</button>
                  <button class="btn btn-sm btn-danger del-room-btn" data-id="${r.id}" data-code="${escapeHtml(r.code)}">删除</button>
                </td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    actionSlot.querySelector("#add-room-btn")?.addEventListener("click", () => openRoomModal(null));
    tableCard.querySelectorAll(".edit-room-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const room = rooms.find((x) => x.id === Number(btn.dataset.id));
        if (room) openRoomModal(room);
      });
    });
    tableCard.querySelectorAll(".toggle-ac-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const roomCode = btn.dataset.code;
        const nextStatus = btn.dataset.next;
        await apiRequest(`/classrooms/${encodeURIComponent(roomCode)}/ac-status`, {
          method: "PATCH",
          params: { ac_status: nextStatus },
        });
        showToast(`教室 ${roomCode} 空调状态已切换为 ${nextStatus}`, "success");
        if (nextStatus === "broken") {
          const scheduled = await apiRequest("/sessions", {
            params: { status: "scheduled" },
            silentError: true,
          });
          const affected = (scheduled || []).filter((s) => s.classroom_code === roomCode);
          if (affected.length > 0) {
            const detail = affected.map((s) => `#${s.id} ${s.date} ${s.time_window} ${s.subject}(${s.teacher_name})`).join("；");
            showToast(`⚠️ 排课冲突预警：故障教室 ${roomCode} 仍有 ${affected.length} 节待上课次（${detail}），请及时前往排课看板或 AI 助手调课！`, "warning", 7000);
          }
        }
        loadClassroomsTab();
      });
    });
    tableCard.querySelectorAll(".del-room-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiRequest(`/classrooms/${btn.dataset.id}`, { method: "DELETE" });
        showToast(`已删除教室 ${btn.dataset.code}`, "info");
        loadClassroomsTab();
      });
    });
  }

  function openRoomModal(room) {
    const isEdit = Boolean(room);
    openModal(
      isEdit ? `编辑教室 · ${room.code}` : "新增套房教室资产",
      `
        <form id="room-form" class="form-grid">
          <div class="form-group">
            <label class="form-label">教室编号 (如 301-外)</label>
            <input class="input" id="rm-code" value="${escapeHtml(room?.code || "")}" required placeholder="例如 301-外" />
          </div>
          <div class="form-group">
            <label class="form-label">所属套房名称</label>
            <input class="input" id="rm-suite" value="${escapeHtml(room?.suite_name || "")}" required placeholder="例如 3栋301" />
          </div>
          <div class="form-group">
            <label class="form-label">套房内位置 (用于里外间起止对齐优化)</label>
            <select class="select" id="rm-pos">
              <option value="outer" ${room?.room_position !== "inner" ? "selected" : ""}>外间 (outer)</option>
              <option value="inner" ${room?.room_position === "inner" ? "selected" : ""}>里间 (inner)</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">最大容纳人数</label>
            <input type="number" min="1" max="100" class="input" id="rm-cap" value="${room?.capacity ?? 8}" required />
          </div>
          <div class="form-group">
            <label class="form-label">空调状态</label>
            <select class="select" id="rm-ac">
              <option value="normal" ${room?.ac_status !== "broken" ? "selected" : ""}>正常运行 (normal)</option>
              <option value="broken" ${room?.ac_status === "broken" ? "selected" : ""}>故障维修 (broken)</option>
            </select>
          </div>
          <div class="form-group" style="justify-content:flex-end;">
            <label style="display:flex;align-items:center;gap:8px;padding-bottom:8px;cursor:pointer;">
              <input type="checkbox" id="rm-mm" ${room?.has_multimedia ? "checked" : ""} />
              <span>配备多媒体投屏设备</span>
            </label>
          </div>
          <div class="form-group full" style="display:flex;flex-direction:row;justify-content:flex-end;gap:10px;margin-top:6px;">
            <button type="button" class="btn" id="rm-cancel">取消</button>
            <button type="submit" class="btn btn-primary">${isEdit ? "保存修改" : "确认新增"}</button>
          </div>
        </form>
      `,
      {
        onMount: (root) => {
          root.querySelector("#rm-cancel")?.addEventListener("click", closeModal);
          root.querySelector("#room-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const body = {
              code: root.querySelector("#rm-code").value.trim(),
              suite_name: root.querySelector("#rm-suite").value.trim(),
              room_position: root.querySelector("#rm-pos").value,
              capacity: Number(root.querySelector("#rm-cap").value),
              ac_status: root.querySelector("#rm-ac").value,
              has_multimedia: Boolean(root.querySelector("#rm-mm").checked),
            };
            if (isEdit) {
              await apiRequest(`/classrooms/${room.id}`, { method: "PATCH", body });
              showToast(`教室 ${body.code} 已更新`, "success");
            } else {
              await apiRequest("/classrooms", { method: "POST", body });
              showToast(`已新增教室 ${body.code}`, "success");
            }
            closeModal();
            loadClassroomsTab();
          });
        },
      }
    );
  }

  function openCsvImportModal(kind) {
    const isTeacher = kind === "teachers";
    const title = isTeacher ? "批量导入老师（CSV / Excel）" : "批量导入学生（CSV / Excel）";
    const sample = isTeacher
      ? "name,subject,tier,fixed_or_base_fee\n王明远,数学,part_time,200\n赵敏,物理,pro,1200"
      : "name,grade_level,parent_contact\n陈一鸣,初二,13800138001\n林语桐,初三,13900139002";

    openModal(
      title,
      `
        <div style="display:flex;flex-direction:column;gap:12px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:10px 12px;border-radius:7px;background:var(--bg-elevated);border:1px solid var(--border);">
            <span style="font-size:12px;color:var(--text-secondary);">支持上传 Excel 另存的 UTF-8 CSV 文件，或直接粘贴表格文本（自动跳过重名存量记录）</span>
            <a class="btn btn-sm" href="/api/v1/import/template/${kind}" target="_blank">下载 CSV 模板</a>
          </div>
          <div class="form-group">
            <label class="form-label">选择本地 CSV 文件（可选）</label>
            <input type="file" id="csv-file-input" accept=".csv,text/csv" class="input" />
          </div>
          <div class="form-group">
            <label class="form-label">CSV 预览与编辑</label>
            <textarea class="textarea" id="csv-text-input" rows="6" style="font-family:Consolas,monospace;font-size:12px;">${escapeHtml(sample)}</textarea>
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <button type="button" class="btn" id="csv-cancel-btn">取消</button>
            <button type="button" class="btn btn-primary" id="csv-submit-btn">开始批量导入</button>
          </div>
        </div>
      `,
      {
        onMount: (root) => {
          const fileInput = root.querySelector("#csv-file-input");
          const textInput = root.querySelector("#csv-text-input");
          root.querySelector("#csv-cancel-btn")?.addEventListener("click", closeModal);
          fileInput?.addEventListener("change", () => {
            const f = fileInput.files?.[0];
            if (!f) return;
            const reader = new FileReader();
            reader.onload = () => {
              textInput.value = String(reader.result || "");
            };
            reader.readAsText(f, "utf-8");
          });
          root.querySelector("#csv-submit-btn")?.addEventListener("click", async () => {
            const csvText = (textInput.value || "").trim();
            if (!csvText) {
              showToast("请先上传或输入 CSV 内容", "warning");
              return;
            }
            const res = await apiRequest(`/import/${kind}`, {
              method: "POST",
              body: { csv_text: csvText },
            });
            showToast(
              `批量导入完成：成功新增 ${res.created_count} 条，跳过重复 ${(res.skipped || []).length} 条`,
              "success",
              4200
            );
            closeModal();
            if (isTeacher) loadTeachersTab();
            else loadStudentsTab();
          });
        },
      }
    );
  }

  // ==================== Tab 2: 老师与课酬策略 ====================
  async function loadTeachersTab() {
    const teachers = await apiRequest("/teachers");
    actionSlot.innerHTML = `
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="import-teachers-btn">批量导入 CSV</button>
        <button class="btn btn-primary" id="add-teacher-btn">+ 新增老师</button>
      </div>
    `;
    kpiArea.innerHTML = "";

    tableCard.innerHTML = `
      <div class="card-header">
        <span class="card-title">师资档案与双边计费策略 (${teachers.length} 位)</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>ID</th>
              <th>姓名</th>
              <th>主授科目</th>
              <th>师资档次</th>
              <th>课酬策略模型</th>
              <th>课酬参数明细</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${teachers
              .map(
                (t) => `
              <tr>
                <td>#${t.id}</td>
                <td><strong>${escapeHtml(t.name)}</strong></td>
                <td><span class="badge badge-blue">${escapeHtml(t.subject)}</span></td>
                <td>
                  <span class="badge ${t.tier === "pro" ? "badge-purple" : "badge-green"}">
                    ${t.tier === "pro" ? "专业初中老师 (pro)" : "兼职大学生 (part_time)"}
                  </span>
                </td>
                <td><code>${escapeHtml(t.payout_strategy)}</code></td>
                <td style="font-size:12.5px;color:var(--text-secondary);">${escapeHtml(formatPayoutSummary(t))}</td>
                <td style="display:flex;gap:6px;">
                  <button class="btn btn-sm edit-teacher-btn" data-id="${t.id}">编辑策略</button>
                  <button class="btn btn-sm btn-danger del-teacher-btn" data-id="${t.id}" data-name="${escapeHtml(t.name)}">删除</button>
                </td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    actionSlot.querySelector("#import-teachers-btn")?.addEventListener("click", () => openCsvImportModal("teachers"));
    actionSlot.querySelector("#add-teacher-btn")?.addEventListener("click", () => openTeacherModal(null));
    tableCard.querySelectorAll(".edit-teacher-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const t = teachers.find((x) => x.id === Number(btn.dataset.id));
        if (t) openTeacherModal(t);
      });
    });
    tableCard.querySelectorAll(".del-teacher-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiRequest(`/teachers/${btn.dataset.id}`, { method: "DELETE" });
        showToast(`已删除老师 ${btn.dataset.name}`, "info");
        loadTeachersTab();
      });
    });
  }

  function openTeacherModal(teacher) {
    const isEdit = Boolean(teacher);
    const cfg = teacher?.payout_config || {};
    const t1 = Array.isArray(cfg.tiers) && cfg.tiers[0] ? cfg.tiers[0].amount : 250;
    const t2 = Array.isArray(cfg.tiers) && cfg.tiers[1] ? cfg.tiers[1].amount : 300;

    openModal(
      isEdit ? `编辑师资与课酬策略 · ${teacher.name}` : "新增任课老师与课酬策略",
      `
        <form id="teacher-form" class="form-grid">
          <div class="form-group">
            <label class="form-label">老师姓名</label>
            <input class="input" id="tc-name" value="${escapeHtml(teacher?.name || "")}" required />
          </div>
          <div class="form-group">
            <label class="form-label">主授科目</label>
            <input class="input" id="tc-subj" value="${escapeHtml(teacher?.subject || "数学")}" required />
          </div>
          <div class="form-group">
            <label class="form-label">师资档次 (决定学生侧计费矩阵)</label>
            <select class="select" id="tc-tier">
              <option value="part_time" ${teacher?.tier !== "pro" ? "selected" : ""}>兼职大学生 (1v1收250 / 小班收150每人)</option>
              <option value="pro" ${teacher?.tier === "pro" ? "selected" : ""}>专业初中老师 (1v1收1000 / 小班按课酬实到均摊)</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">老师课酬计算策略</label>
            <select class="select" id="tc-strat">
              <option value="headcount_tiered" ${teacher?.payout_strategy !== "fixed_per_session" ? "selected" : ""}>人数阶梯课酬 (headcount_tiered)</option>
              <option value="fixed_per_session" ${teacher?.payout_strategy === "fixed_per_session" ? "selected" : ""}>按节固定课酬 (fixed_per_session)</option>
            </select>
          </div>

          <div class="form-group full" id="cfg-fixed-box">
            <label class="form-label">单节固定课酬金额 (元，推荐 1000~1500)</label>
            <input type="number" min="0" step="10" class="input" id="tc-fixed" value="${cfg.fixed ?? 1200}" />
          </div>

          <div class="form-group full" id="cfg-tiered-box">
            <div class="form-grid">
              <div class="form-group">
                <label class="form-label">一对一课酬 (元/节)</label>
                <input type="number" min="0" class="input" id="tc-1v1" value="${cfg.one_on_one ?? 200}" />
              </div>
              <div class="form-group">
                <label class="form-label">小班基础课酬 (元/节)</label>
                <input type="number" min="0" class="input" id="tc-small-base" value="${cfg.small_class_base ?? 250}" />
              </div>
              <div class="form-group">
                <label class="form-label">阶梯一：实到 1~4 人课酬 (元)</label>
                <input type="number" min="0" class="input" id="tc-tier1" value="${t1}" />
              </div>
              <div class="form-group">
                <label class="form-label">阶梯二：实到 5~10 人课酬 (元)</label>
                <input type="number" min="0" class="input" id="tc-tier2" value="${t2}" />
              </div>
            </div>
          </div>

          <div class="form-group full" style="display:flex;flex-direction:row;justify-content:flex-end;gap:10px;">
            <button type="button" class="btn" id="tc-cancel">取消</button>
            <button type="submit" class="btn btn-primary">${isEdit ? "保存配置" : "确认新增"}</button>
          </div>
        </form>
      `,
      {
        onMount: (root) => {
          const tierSel = root.querySelector("#tc-tier");
          const stratSel = root.querySelector("#tc-strat");
          const fixedBox = root.querySelector("#cfg-fixed-box");
          const tieredBox = root.querySelector("#cfg-tiered-box");

          function syncBoxes() {
            const isFixed = stratSel.value === "fixed_per_session";
            fixedBox.classList.toggle("hidden", !isFixed);
            tieredBox.classList.toggle("hidden", isFixed);
          }

          tierSel.addEventListener("change", () => {
            stratSel.value = tierSel.value === "pro" ? "fixed_per_session" : "headcount_tiered";
            syncBoxes();
          });
          stratSel.addEventListener("change", syncBoxes);
          syncBoxes();

          root.querySelector("#tc-cancel")?.addEventListener("click", closeModal);
          root.querySelector("#teacher-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const strategy = stratSel.value;
            const payout_config =
              strategy === "fixed_per_session"
                ? { fixed: Number(root.querySelector("#tc-fixed").value) }
                : {
                    one_on_one: Number(root.querySelector("#tc-1v1").value),
                    small_class_base: Number(root.querySelector("#tc-small-base").value),
                    tiers: [
                      { min: 1, max: 4, amount: Number(root.querySelector("#tc-tier1").value) },
                      { min: 5, max: 10, amount: Number(root.querySelector("#tc-tier2").value) },
                    ],
                  };

            const body = {
              name: root.querySelector("#tc-name").value.trim(),
              subject: root.querySelector("#tc-subj").value.trim(),
              tier: tierSel.value,
              payout_strategy: strategy,
              payout_config,
            };

            if (isEdit) {
              await apiRequest(`/teachers/${teacher.id}`, { method: "PATCH", body });
              showToast(`老师 ${body.name} 档案已更新`, "success");
            } else {
              await apiRequest("/teachers", { method: "POST", body });
              showToast(`已新增老师 ${body.name}`, "success");
            }
            closeModal();
            loadTeachersTab();
          });
        },
      }
    );
  }

  // ==================== Tab 3: 学生档案 ====================
  async function loadStudentsTab() {
    const students = await apiRequest("/students");
    actionSlot.innerHTML = `
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="import-students-btn">批量导入 CSV</button>
        <button class="btn btn-primary" id="add-stu-btn">+ 新增学生</button>
      </div>
    `;
    kpiArea.innerHTML = "";

    tableCard.innerHTML = `
      <div class="card-header">
        <span class="card-title">在读学生名册 (${students.length} 人)</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>ID</th>
              <th>学生姓名</th>
              <th>在读年级</th>
              <th>家长微信 / 联系方式</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${students
              .map(
                (s) => `
              <tr>
                <td>#${s.id}</td>
                <td><strong>${escapeHtml(s.name)}</strong></td>
                <td><span class="badge badge-blue">${escapeHtml(s.grade_level)}</span></td>
                <td>${escapeHtml(s.parent_contact || "-")}</td>
                <td style="display:flex;gap:6px;">
                  <button class="btn btn-sm edit-stu-btn" data-id="${s.id}">编辑</button>
                  <button class="btn btn-sm btn-danger del-stu-btn" data-id="${s.id}" data-name="${escapeHtml(s.name)}">删除</button>
                </td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    actionSlot.querySelector("#import-students-btn")?.addEventListener("click", () => openCsvImportModal("students"));
    actionSlot.querySelector("#add-stu-btn")?.addEventListener("click", () => openStudentModal(null));
    tableCard.querySelectorAll(".edit-stu-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = students.find((x) => x.id === Number(btn.dataset.id));
        if (s) openStudentModal(s);
      });
    });
    tableCard.querySelectorAll(".del-stu-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiRequest(`/students/${btn.dataset.id}`, { method: "DELETE" });
        showToast(`已删除学生 ${btn.dataset.name}`, "info");
        loadStudentsTab();
      });
    });
  }

  function openStudentModal(stu) {
    const isEdit = Boolean(stu);
    openModal(
      isEdit ? `编辑学生档案 · ${stu.name}` : "新增在读学生档案",
      `
        <form id="stu-form" class="form-grid">
          <div class="form-group">
            <label class="form-label">学生姓名</label>
            <input class="input" id="st-name" value="${escapeHtml(stu?.name || "")}" required />
          </div>
          <div class="form-group">
            <label class="form-label">年级</label>
            <input class="input" id="st-grade" value="${escapeHtml(stu?.grade_level || "初二")}" required />
          </div>
          <div class="form-group full">
            <label class="form-label">家长微信 / 电话备注</label>
            <input class="input" id="st-contact" value="${escapeHtml(stu?.parent_contact || "")}" placeholder="如：小明妈妈微信 138xxxx" />
          </div>
          <div class="form-group full" style="display:flex;flex-direction:row;justify-content:flex-end;gap:10px;">
            <button type="button" class="btn" id="st-cancel">取消</button>
            <button type="submit" class="btn btn-primary">${isEdit ? "保存修改" : "确认新增"}</button>
          </div>
        </form>
      `,
      {
        onMount: (root) => {
          root.querySelector("#st-cancel")?.addEventListener("click", closeModal);
          root.querySelector("#stu-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const body = {
              name: root.querySelector("#st-name").value.trim(),
              grade_level: root.querySelector("#st-grade").value.trim(),
              parent_contact: root.querySelector("#st-contact").value.trim() || null,
            };
            if (isEdit) {
              await apiRequest(`/students/${stu.id}`, { method: "PATCH", body });
              showToast(`学生 ${body.name} 档案已更新`, "success");
            } else {
              await apiRequest("/students", { method: "POST", body });
              showToast(`已新增学生 ${body.name}`, "success");
            }
            closeModal();
            loadStudentsTab();
          });
        },
      }
    );
  }
}
