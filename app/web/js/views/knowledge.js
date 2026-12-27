import { apiRequest } from "../api.js";
import { escapeHtml, openModal, closeModal, showToast } from "../utils.js";

const SAMPLE_QUERIES = [
  "教室外租押金多少？提前取消怎么扣费？",
  "专业老师小班课除不尽多出 0.01 元尾差归谁承担？",
  "唯一的多媒体教室 102-外 空调坏了怎么办？",
  "学生请假要提前多久报备？缺课怎么补进度？",
  "跨档次代课为什么会触发价格变动预警？",
  "已经关联结算单的考勤记录算错了能直接改吗？",
];

export async function renderKnowledgeView(container) {
  const [docsData, archData, mcpData] = await Promise.all([
    apiRequest("/knowledge/docs"),
    apiRequest("/system/architecture"),
    apiRequest("/mcp/capabilities"),
  ]);

  const docs = docsData.documents || [];
  const specialists = archData.multi_agent?.specialists || [];
  const mcpTools = mcpData.tools || [];
  const mcpResources = mcpData.resources || [];

  container.innerHTML = `
    <div class="page-pad">
      <!-- V3 架构能力总览 4 卡 -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">制度知识库 (RAG)</div>
          <div class="kpi-value">${docsData.total_docs} 篇 / ${docsData.total_chunks} 块</div>
          <div class="kpi-sub">Dense 向量 + BM25 + RRF + 精排</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">标准 MCP 协议暴露</div>
          <div class="kpi-value">${mcpTools.length} Tools · ${mcpResources.length} Res</div>
          <div class="kpi-sub">${escapeHtml(mcpData.protocol || "MCP 2.x")} · stdio 可直连</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Multi-Agent Supervisor</div>
          <div class="kpi-value">${specialists.length} 专家路由</div>
          <div class="kpi-sub">单域最高削减 66.7% 工具 Schema</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">持久化与分布式基建</div>
          <div class="kpi-value">${escapeHtml(archData.checkpointer_backend || "postgres")}</div>
          <div class="kpi-sub">协调层：${escapeHtml(archData.coordinator?.mode || "memory_fallback")}</div>
        </div>
      </div>

      <!-- 交互式混合检索 RAG 调试台 -->
      <div class="card" style="margin-bottom:18px;">
        <div class="card-header">
          <span class="card-title">🔎 混合检索 RAG 实验室（Dense 向量 + BM25 + RRF 融合 + 引用溯源）</span>
          <button class="btn btn-sm btn-primary" id="kb-add-doc-btn">+ 新增/更新制度文档</button>
        </div>
        <div class="card-body">
          <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
            <input type="text" id="kb-query-input" class="input" style="flex:1;min-width:260px;"
              placeholder="输入任意教培规章问题，例如：教室外租押金多少？提前取消怎么扣费？" />
            <select id="kb-mode-select" class="input" style="width:190px;">
              <option value="hybrid_rerank" selected>混合检索 + RRF + 重排 (生产)</option>
              <option value="dense">纯 Dense 向量检索 (消融对照)</option>
              <option value="bm25">纯 BM25 关键词检索 (消融对照)</option>
            </select>
            <button class="btn btn-primary" id="kb-search-btn">执行检索</button>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px;">
            ${SAMPLE_QUERIES.map(
              (q) => `<button class="btn btn-sm kb-sample-btn" data-q="${escapeHtml(q)}" style="font-size:11.5px;">${escapeHtml(q)}</button>`
            ).join("")}
          </div>
          <div id="kb-search-results">
            <p style="color:var(--text-muted);font-size:13px;">点击上方示例或输入问题，实时查看每个召回片段的 <code>Dense</code> / <code>BM25</code> / <code>RRF</code> / <code>Rerank</code> 四维打分与精确出处。</p>
          </div>
        </div>
      </div>

      <!-- 中部双栏：制度文档库 + MCP 与多智能体架构明细 -->
      <div style="display:grid;grid-template-columns:1.15fr 1fr;gap:16px;align-items:start;">
        <div class="card">
          <div class="card-header">
            <span class="card-title">📚 已入库规章文档 (knowledge_documents)</span>
          </div>
          <div class="card-body" style="display:flex;flex-direction:column;gap:10px;">
            ${docs
              .map(
                (d) => `
                  <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;background:#fafcff;">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                      <strong style="font-size:13.5px;">${escapeHtml(d.title)}</strong>
                      <span class="badge badge-blue">${d.chunk_count} 个语义切片</span>
                    </div>
                    <div style="font-size:11.5px;color:var(--text-muted);margin:3px 0 6px;">
                      doc_key: <code>${escapeHtml(d.doc_key)}</code> · 分类: ${escapeHtml(d.category)}
                    </div>
                    <pre style="white-space:pre-wrap;font-size:12px;color:var(--text-secondary);max-height:110px;overflow-y:auto;background:#fff;border:1px solid #eef2f6;border-radius:6px;padding:8px;margin:0;">${escapeHtml(d.content_md)}</pre>
                  </div>
                `
              )
              .join("")}
          </div>
        </div>

        <div style="display:flex;flex-direction:column;gap:16px;">
          <div class="card">
            <div class="card-header">
              <span class="card-title">🤖 Multi-Agent Supervisor 分域专家矩阵</span>
            </div>
            <div class="card-body" style="display:flex;flex-direction:column;gap:8px;">
              ${specialists
                .map(
                  (sp) => `
                    <div style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;">
                      <div style="display:flex;justify-content:space-between;align-items:center;">
                        <strong style="font-size:13px;">${escapeHtml(sp.label)} <code style="font-size:11px;">${escapeHtml(sp.role)}</code></strong>
                        <span class="badge badge-green">挂载 ${sp.tool_count} 工具</span>
                      </div>
                      <div style="font-size:12px;color:var(--text-secondary);margin-top:3px;">${escapeHtml(sp.description)}</div>
                    </div>
                  `
                )
                .join("")}
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <span class="card-title">🔌 MCP Server 标准工具与资源清单</span>
            </div>
            <div class="card-body">
              <div style="font-size:12px;color:var(--text-secondary);margin-bottom:8px;">
                启动命令：<code>python -m app.mcp.server</code>（支持 Claude Desktop / Cursor 通过 stdio 接入）
              </div>
              <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;">
                ${mcpTools
                  .map((t) => `<span class="badge badge-purple" title="${escapeHtml(t.description)}">tool: ${escapeHtml(t.name)}</span>`)
                  .join("")}
              </div>
              <div style="display:flex;flex-direction:column;gap:5px;">
                ${mcpResources
                  .map(
                    (r) =>
                      `<div style="font-size:12px;color:var(--text-secondary);">📄 <code>${escapeHtml(r.uri)}</code> — ${escapeHtml(r.description)}</div>`
                  )
                  .join("")}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  `;

  const queryInput = container.querySelector("#kb-query-input");
  const modeSelect = container.querySelector("#kb-mode-select");
  const resultsEl = container.querySelector("#kb-search-results");

  async function runSearch() {
    const q = (queryInput.value || "").trim();
    if (!q) {
      showToast("请先输入检索问题", "warning");
      return;
    }
    resultsEl.innerHTML = `<p style="color:var(--text-muted);font-size:13px;">正在执行混合检索与精排...</p>`;
    try {
      const res = await apiRequest("/knowledge/search", {
        method: "POST",
        body: { query: q, top_k: 4, mode: modeSelect.value },
      });
      const hits = res.hits || [];
      if (hits.length === 0) {
        resultsEl.innerHTML = `<p style="color:var(--text-muted);font-size:13px;">未召回相关制度片段。</p>`;
        return;
      }
      resultsEl.innerHTML = `
        <div style="font-size:12px;color:var(--text-muted);margin-bottom:10px;">
          检索模式：<code>${escapeHtml(res.mode)}</code> · 向量引擎：<code>${escapeHtml(res.embedding_backend)}</code> · 扫描总切片：${res.total_chunks_scanned}
        </div>
        <div style="display:flex;flex-direction:column;gap:10px;">
          ${hits
            .map(
              (h, idx) => `
                <div style="border:1px solid var(--border);border-left:3px solid var(--primary);border-radius:8px;padding:10px 12px;background:#fff;">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
                    <strong style="font-size:13px;color:var(--primary);">#${idx + 1} ${escapeHtml(h.citation)}</strong>
                    <div style="display:flex;gap:5px;flex-wrap:wrap;">
                      <span class="badge badge-green">Final ${h.scores.final}</span>
                      <span class="badge badge-blue">Dense ${h.scores.dense}</span>
                      <span class="badge badge-amber">BM25 ${h.scores.bm25}</span>
                      <span class="badge badge-slate">RRF ${h.scores.rrf}</span>
                    </div>
                  </div>
                  <div style="font-size:12.5px;color:var(--text-primary);white-space:pre-wrap;line-height:1.55;">${escapeHtml(h.content)}</div>
                </div>
              `
            )
            .join("")}
        </div>
      `;
    } catch (err) {
      resultsEl.innerHTML = `<p style="color:var(--danger);font-size:13px;">检索失败：${escapeHtml(err.message)}</p>`;
    }
  }

  container.querySelector("#kb-search-btn")?.addEventListener("click", runSearch);
  queryInput?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
  });
  container.querySelectorAll(".kb-sample-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      queryInput.value = btn.dataset.q || "";
      runSearch();
    });
  });

  container.querySelector("#kb-add-doc-btn")?.addEventListener("click", () => {
    openModal(
      "新增或更新制度文档（自动语义切片与向量入库）",
      `
        <form id="kb-upsert-form" style="display:flex;flex-direction:column;gap:10px;">
          <div>
            <label class="form-label">文档标识 (doc_key)</label>
            <input class="input" name="doc_key" placeholder="例如 05_holiday_policy" required />
          </div>
          <div>
            <label class="form-label">文档标题</label>
            <input class="input" name="title" placeholder="例如 寒暑假调休与排课规定" required />
          </div>
          <div>
            <label class="form-label">Markdown 正文（支持 ## / ### 自动按章节语义切块）</label>
            <textarea class="input" name="content_md" rows="7" placeholder="## 1. 调休安排\n- ..." required></textarea>
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <button type="submit" class="btn btn-primary">保存并重新切片入库</button>
          </div>
        </form>
      `,
      {
        wide: true,
        onMount: (root) => {
          root.querySelector("#kb-upsert-form")?.addEventListener("submit", async (e) => {
            e.preventDefault();
            const fd = new FormData(e.target);
            try {
              const created = await apiRequest("/knowledge/docs", {
                method: "POST",
                body: {
                  doc_key: fd.get("doc_key"),
                  title: fd.get("title"),
                  category: "policy",
                  content_md: fd.get("content_md"),
                },
              });
              showToast(`制度文档《${created.title}》已入库（生成 ${created.chunk_count} 个语义块）`, "success");
              closeModal();
              renderKnowledgeView(container);
            } catch {
              // handled by apiRequest toast
            }
          });
        },
      }
    );
  });
}
