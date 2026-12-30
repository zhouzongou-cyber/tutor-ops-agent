"""
V3 制度知识库全链路混合检索 RAG 引擎：
1. Markdown 标题感知语义切片（Structure-Aware Chunking + 滑动重叠窗口），保留章节标题元数据避免条款被拦腰截断
2. 双模式稠密向量化（支持配置外部 OpenAI-Compatible Embedding API；默认零密钥本地 256 维领域语义增强稠密向量，CI 100% 可复现）
3. 双路混合检索：Dense 向量余弦相似度（numpy） + Sparse 中文 Okapi BM25 关键词检索
4. RRF（Reciprocal Rank Fusion, k=60）倒数排名融合 + 多信号精排（Cross-Signal Rerank）
5. 精确引用溯源标签 `[文档标题 § 章节]`，支持 `hybrid_rerank` / `dense` / `bm25` 消融评测对比
"""
from collections import Counter
import hashlib
import math
from pathlib import Path
import re
from typing import Any

import numpy as np
import requests
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.domain import KnowledgeChunk, KnowledgeDocument

POLICIES_DIR = Path(__file__).resolve().parents[2] / "data" / "policies"
LOCAL_EMBED_DIM = 256

# 教培垂域高频术语词典与同义词簇（用于 BM25 精准切词与本地语义稠密向量对齐）
DOMAIN_LEXICON = [
    "学生", "老师", "请假", "提前", "报备", "时限", "小时", "旷课", "补进度", "补课", "退费", "退款", "红冲", "作废", "void",
    "结算", "账单", "后付费", "免计费", "计费", "扣费", "出勤", "迟到", "早退", "考勤",
    "兼职", "大学生", "专业老师", "固定课酬", "阶梯课酬", "均摊", "尾差", "0.01",
    "代课", "涨价", "预警", "价格变动", "家长同意", "课时费",
    "外租", "出租", "租金", "押金", "取消", "占坑费", "爽约", "24小时", "30%",
    "空调", "故障", "报修", "broken", "多媒体", "投屏", "102-外", "白板", "降级", "同套房",
    "营业时间", "08:00", "20:00", "午饭", "12:00", "13:00", "晚饭", "17:00", "18:00",
    "禁排", "标准槽位", "半开区间", "背靠背", "连排", "or-tools", "cp-sat", "软目标", "硬约束",
    "hitl", "审批", "草案", "interrupt", "rbac", "管理员", "姑姑", "任课老师", "审计", "403",
    "4小时", "2小时", "3个工作日", "200元", "80元", "120元", "180元",
]

SYNONYM_GROUPS: list[tuple[str, ...]] = [
    ("请假", "缺课", "缺勤", "没来", "旷课"),
    ("提前", "时限", "报备", "4 小时", "4小时"),
    ("补进度", "补课", "补讲", "missed_topic", "知识点"),
    ("退费", "退款", "退钱", "红冲", "void", "作废", "改账"),
    ("课酬", "工资", "薪水", "课时费", "收费", "学费", "计费", "免计费", "扣费", "均摊", "尾差"),
    ("兼职", "大学生", "part_time", "阶梯"),
    ("专业老师", "在职", "pro", "固定课酬"),
    ("代课", "顶班", "替课", "换老师", "涨价", "价格变动", "预警"),
    ("外租", "出租", "租教室", "借用", "租金", "押金", "占坑费", "爽约"),
    ("空调", "坏了", "故障", "报修", "维修", "broken"),
    ("多媒体", "投屏", "投影", "102-外", "白板", "降级", "板书"),
    ("午饭", "中午", "午休", "晚饭", "傍晚", "禁排", "饭点", "营业"),
    ("审批", "批准", "拍板", "hitl", "interrupt", "草案", "权限", "rbac", "403"),
]

_STOPWORDS = {
    "的", "了", "吗", "呢", "吧", "啊", "哦", "呀", "么", "是", "在", "和", "与", "或",
    "把", "被", "给", "对", "于", "及", "以", "按", "将", "若", "则", "但", "而", "如",
    "什么", "怎么", "如何", "多少", "请问", "一下", "可以", "能否", "需要", "应该",
    "规则", "规定", "制度", "要求", "我们", "机构", "系统",
    "临时", "有事", "因病", "如果", "时候", "不会", "会不会", "会不",
}


def tokenize_zh_en(text: str) -> list[str]:
    """轻量中英文混合分词器：领域词典最长匹配 + 英文/数字整词 + 中文双字 n-gram"""
    if not text:
        return []
    lowered = text.lower()
    tokens: list[str] = []

    # 1. 领域专有词命中（显著提升 BM25 对专有名词与数字条款的召回）
    for term in DOMAIN_LEXICON:
        if term in lowered:
            cnt = lowered.count(term)
            tokens.extend([term] * min(cnt, 4))

    # 2. 英文/数字/时间表达式（如 102-外, 12:00, 30%, 24, void, hitl）
    for m in re.findall(r"[a-z0-9]+(?:[-:./%][a-z0-9]+)*", lowered):
        if len(m) >= 1 and m not in _STOPWORDS:
            tokens.append(m)

    # 3. 中文连续片段提取双字 bigram + 三字 trigram（保留语义粒度）
    for zh_seg in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(zh_seg) == 1:
            if zh_seg not in _STOPWORDS:
                tokens.append(zh_seg)
            continue
        for i in range(len(zh_seg) - 1):
            bg = zh_seg[i : i + 2]
            if bg not in _STOPWORDS:
                tokens.append(bg)
        if len(zh_seg) >= 3:
            for i in range(len(zh_seg) - 2):
                tg = zh_seg[i : i + 3]
                if tg not in _STOPWORDS:
                    tokens.append(tg)

    return tokens


def _expand_semantic_concepts(tokens: list[str], raw_lower: str) -> list[str]:
    """为本地稠密向量注入同义词簇概念特征，解决“问退款找退费”“问顶班找代课”等语义鸿沟"""
    concepts: list[str] = []
    for idx, group in enumerate(SYNONYM_GROUPS):
        if any(term in raw_lower for term in group):
            concepts.append(f"__concept_{idx}__")
    return concepts


def _local_dense_embedding(text: str, dim: int = LOCAL_EMBED_DIM) -> list[float]:
    """确定性本地 256 维语义特征哈希稠密向量（L2 归一化），零外部密钥、毫秒级生成、CI 100% 稳定"""
    vec = np.zeros(dim, dtype=np.float32)
    tokens = tokenize_zh_en(text)
    concepts = _expand_semantic_concepts(tokens, text.lower())

    def _add_feature(feat: str, weight: float) -> None:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        h1 = int.from_bytes(digest[:4], "little")
        h2 = int.from_bytes(digest[4:], "little")
        idx = h1 % dim
        sign = 1.0 if (h2 & 1) == 0 else -1.0
        vec[idx] += sign * weight

    for tok, cnt in Counter(tokens).items():
        tf_w = 1.0 + math.log(1.0 + cnt)
        if tok in DOMAIN_LEXICON:
            tf_w *= 1.8
        _add_feature(tok, tf_w)

    for c in concepts:
        _add_feature(c, 3.2)

    norm = float(np.linalg.norm(vec))
    if norm > 1e-9:
        vec /= norm
    return [round(float(x), 6) for x in vec.tolist()]


def compute_embedding(text: str) -> list[float]:
    """双模式 Embedding：优先调用外部 OpenAI-Compatible Embedding API（若已配置），否则平滑回退至本地稠密向量"""
    if settings.embedding_api_key and settings.embedding_model:
        base = (settings.embedding_base_url or "https://api.openai.com/v1").rstrip("/")
        try:
            resp = requests.post(
                f"{base}/embeddings",
                headers={
                    "Authorization": f"Bearer {settings.embedding_api_key}",
                    "Content-Type": "application/json",
                },
                json={"model": settings.embedding_model, "input": text},
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                emb = data["data"][0]["embedding"]
                arr = np.asarray(emb, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if norm > 1e-9:
                    arr /= norm
                return arr.tolist()
        except Exception:
            pass
    return _local_dense_embedding(text)


def chunk_markdown_document(
    content_md: str,
    max_chars: int = 260,
    overlap_chars: int = 45,
) -> list[dict[str, Any]]:
    """
    Markdown 标题感知语义切块器：
    1. 优先按二级/三级标题（## / ###）自然切分章节，确保同主题条款完整保留
    2. 对超长章节按段落/换行进行滑动重叠切分（overlap），避免边界上下文断裂
    3. 每个 chunk 携带 section_title，用于重排加权与精确引用溯源
    """
    lines = content_md.strip().splitlines()
    doc_title = ""
    sections: list[tuple[str, list[str]]] = []
    current_section = "总则"
    current_buf: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if current_buf and current_buf[-1] != "":
                current_buf.append("")
            continue
        if stripped.startswith("# ") and not doc_title:
            doc_title = stripped[2:].strip()
            continue
        if stripped.startswith("## ") or stripped.startswith("### "):
            if any(x.strip() for x in current_buf):
                sections.append((current_section, current_buf))
            current_section = stripped.lstrip("#").strip()
            current_buf = []
        else:
            current_buf.append(stripped)

    if any(x.strip() for x in current_buf):
        sections.append((current_section, current_buf))

    chunks: list[dict[str, Any]] = []
    idx = 0
    for sec_title, sec_lines in sections:
        paragraphs = [p.strip() for p in "\n".join(sec_lines).split("\n") if p.strip()]
        if not paragraphs:
            continue

        cur_text = ""
        for para in paragraphs:
            candidate = f"{cur_text}\n{para}".strip() if cur_text else para
            if len(candidate) <= max_chars or not cur_text:
                cur_text = candidate
            else:
                chunks.append(
                    {
                        "chunk_index": idx,
                        "section_title": sec_title,
                        "content": cur_text,
                        "token_count": len(tokenize_zh_en(cur_text)),
                    }
                )
                idx += 1
                tail = cur_text[-overlap_chars:] if overlap_chars > 0 and len(cur_text) > overlap_chars else ""
                cur_text = f"{tail}\n{para}".strip() if tail else para

        if cur_text:
            chunks.append(
                {
                    "chunk_index": idx,
                    "section_title": sec_title,
                    "content": cur_text,
                    "token_count": len(tokenize_zh_en(cur_text)),
                }
            )
            idx += 1

    return chunks


def upsert_knowledge_document(
    db: Session,
    *,
    doc_key: str,
    title: str,
    content_md: str,
    category: str = "policy",
    auto_commit: bool = True,
) -> KnowledgeDocument:
    """新增或更新制度文档，自动执行结构化切片与稠密向量化并入库"""
    doc = db.scalar(select(KnowledgeDocument).where(KnowledgeDocument.doc_key == doc_key))
    if doc is None:
        doc = KnowledgeDocument(
            doc_key=doc_key,
            title=title,
            category=category,
            content_md=content_md,
            chunk_count=0,
        )
        db.add(doc)
        db.flush()
    else:
        doc.title = title
        doc.category = category
        doc.content_md = content_md
        db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == doc.id))
        db.flush()

    raw_chunks = chunk_markdown_document(content_md)
    for ch in raw_chunks:
        # 重点对「章节标题 + 正文」向量化（弱化整篇 H1 标题对无关同级章节的干扰）
        embed_input = f"{ch['section_title']} {ch['section_title']} {ch['content']}"
        emb = compute_embedding(embed_input)
        db.add(
            KnowledgeChunk(
                document_id=doc.id,
                chunk_index=ch["chunk_index"],
                section_title=ch["section_title"],
                content=ch["content"],
                token_count=ch["token_count"],
                embedding_json=emb,
            )
        )

    doc.chunk_count = len(raw_chunks)
    if auto_commit:
        db.commit()
        db.refresh(doc)
    else:
        db.flush()
    return doc


def sync_default_policy_documents(db: Session, force: bool = False) -> dict[str, Any]:
    """幂等加载 data/policies/*.md 默认机构规章知识库至 PostgreSQL"""
    if not POLICIES_DIR.exists():
        return {"loaded_docs": 0, "total_chunks": 0}

    existing_keys = set(db.scalars(select(KnowledgeDocument.doc_key)).all())
    loaded = 0
    for md_file in sorted(POLICIES_DIR.glob("*.md")):
        doc_key = md_file.stem
        if not force and doc_key in existing_keys:
            continue
        raw = md_file.read_text(encoding="utf-8")
        first_h1 = next(
            (line.strip()[2:].strip() for line in raw.splitlines() if line.strip().startswith("# ")),
            doc_key,
        )
        upsert_knowledge_document(
            db,
            doc_key=doc_key,
            title=first_h1,
            content_md=raw,
            category="policy",
            auto_commit=False,
        )
        loaded += 1

    if loaded > 0:
        db.commit()

    total_docs = int(db.scalar(select(func.count(KnowledgeDocument.id))) or 0)
    total_chunks = int(db.scalar(select(func.count(KnowledgeChunk.id))) or 0)
    return {"loaded_docs": loaded, "total_docs": total_docs, "total_chunks": total_chunks}


def ensure_knowledge_base_ready(db: Session) -> None:
    """确保制度知识库至少完成首次加载（若为空则自动同步默认规章）"""
    count = int(db.scalar(select(func.count(KnowledgeChunk.id))) or 0)
    if count == 0:
        sync_default_policy_documents(db)


def list_knowledge_documents(db: Session) -> list[dict[str, Any]]:
    ensure_knowledge_base_ready(db)
    docs = list(db.scalars(select(KnowledgeDocument).order_by(KnowledgeDocument.doc_key.asc())).all())
    return [
        {
            "id": d.id,
            "doc_key": d.doc_key,
            "title": d.title,
            "category": d.category,
            "chunk_count": d.chunk_count,
            "content_md": d.content_md,
            "updated_at": d.updated_at.isoformat() if d.updated_at else None,
        }
        for d in docs
    ]


def _bm25_scores(query_tokens: list[str], corpus_tokens: list[list[str]], k1: float = 1.5, b: float = 0.75) -> list[float]:
    n_docs = len(corpus_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs

    avg_dl = sum(len(d) for d in corpus_tokens) / max(1, n_docs)
    df: Counter[str] = Counter()
    for doc_toks in corpus_tokens:
        for t in set(doc_toks):
            df[t] += 1

    unique_q = list(dict.fromkeys(query_tokens))
    scores: list[float] = []
    for doc_toks in corpus_tokens:
        tf_map = Counter(doc_toks)
        dl = len(doc_toks)
        s = 0.0
        for q in unique_q:
            tf = tf_map.get(q, 0)
            if tf == 0:
                continue
            n_q = df.get(q, 0)
            idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))
            s += idf * (tf * (k1 + 1.0)) / max(1e-9, denom)
        scores.append(s)
    return scores


def _remote_cross_encoder_rerank(query: str, items: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """
    可选外部真 Cross-Encoder 重排（兼容 SiliconFlow / Jina / Cohere `/rerank` 接口，如 BAAI/bge-reranker-v2-m3）：
    配置 RERANKER_API_KEY + RERANKER_MODEL 时自动启用；未配置或网络异常时平滑降级至本地多信号精排。
    """
    if not (settings.reranker_api_key and settings.reranker_model and items):
        return None
    base = (settings.reranker_base_url or "https://api.siliconflow.cn/v1").rstrip("/")
    try:
        resp = requests.post(
            f"{base}/rerank",
            headers={
                "Authorization": f"Bearer {settings.reranker_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.reranker_model,
                "query": query,
                "documents": [f"{it['section_title']}\n{it['content']}" for it in items],
                "top_n": len(items),
            },
            timeout=15,
        )
        if not resp.ok:
            return None
        results = resp.json().get("results") or []
        reranked = []
        for entry in results:
            idx = int(entry["index"])
            rel = float(entry.get("relevance_score", 0.0))
            if 0 <= idx < len(items):
                cloned = dict(items[idx])
                cloned["scores"] = {**cloned["scores"], "final": round(rel, 4), "rerank": round(rel, 4)}
                reranked.append(cloned)
        return reranked if reranked else None
    except Exception:
        return None


def search_knowledge_base(
    db: Session,
    query: str,
    *,
    top_k: int = 4,
    mode: str = "hybrid_rerank",  # hybrid_rerank | dense | bm25
    rrf_k: int = 60,
) -> dict[str, Any]:
    """
    制度知识库混合检索（Hybrid Search + RRF + Cross-Signal Rerank + Citation 溯源）：
    - mode="dense": 纯稠密向量余弦相似度检索（消融对照用）
    - mode="bm25": 纯 Okapi BM25 关键词检索（消融对照用）
    - mode="hybrid_rerank": Dense + BM25 双路召回 -> RRF 融合 -> 标题/领域词多信号精排（默认生产模式）
    """
    ensure_knowledge_base_ready(db)
    rows = db.execute(
        select(KnowledgeChunk, KnowledgeDocument)
        .join(KnowledgeDocument, KnowledgeChunk.document_id == KnowledgeDocument.id)
        .order_by(KnowledgeDocument.doc_key.asc(), KnowledgeChunk.chunk_index.asc())
    ).all()

    if not rows:
        return {"query": query, "mode": mode, "hits": [], "total_chunks_scanned": 0}

    q_tokens = tokenize_zh_en(query)
    q_vec = np.asarray(compute_embedding(query), dtype=np.float32)
    q_lower = query.lower()
    q_domain_terms = [t for t in DOMAIN_LEXICON if t in q_lower]

    corpus_tokens: list[list[str]] = []
    dense_scores: list[float] = []

    for ch, doc in rows:
        # BM25F 字段加权：章节标题权重 2x + 切片正文 1x，避免 H1 总标题污染同文档下无关章节
        sec_text = f"{ch.section_title} {ch.section_title} {ch.content}"
        corpus_tokens.append(tokenize_zh_en(sec_text))

        emb = ch.embedding_json or []
        if len(emb) == len(q_vec):
            c_vec = np.asarray(emb, dtype=np.float32)
            sim = float(np.dot(q_vec, c_vec))
        else:
            c_vec = np.asarray(compute_embedding(sec_text), dtype=np.float32)
            sim = float(np.dot(q_vec, c_vec)) if len(c_vec) == len(q_vec) else 0.0
        dense_scores.append(max(0.0, sim))

    bm25_list = _bm25_scores(q_tokens, corpus_tokens)

    # 计算双路排名（1-based）用于 RRF 融合
    dense_order = sorted(range(len(rows)), key=lambda i: dense_scores[i], reverse=True)
    bm25_order = sorted(range(len(rows)), key=lambda i: bm25_list[i], reverse=True)
    dense_rank = {idx: r + 1 for r, idx in enumerate(dense_order)}
    bm25_rank = {idx: r + 1 for r, idx in enumerate(bm25_order)}

    max_bm25 = max(bm25_list) if bm25_list else 1.0
    max_dense = max(dense_scores) if dense_scores else 1.0
    q_tok_set = set(q_tokens)

    scored_items: list[dict[str, Any]] = []
    for i, (ch, doc) in enumerate(rows):
        d_score = dense_scores[i]
        b_score = bm25_list[i]
        rrf_score = (1.0 / (rrf_k + dense_rank[i])) + (1.0 / (rrf_k + bm25_rank[i]))

        # Cross-Signal Rerank：章节标题命中加权 + 查询词集合重叠度 + 领域精确词覆盖 + 归一化双路分融合
        sec_only_lower = ch.section_title.lower()
        body_lower = ch.content.lower()
        full_lower = f"{sec_only_lower} {body_lower}"
        sec_toks = set(tokenize_zh_en(ch.section_title))
        sec_overlap_bonus = 0.34 * (len(q_tok_set & sec_toks) / max(1, min(len(q_tok_set), 6)))

        title_hit_bonus = 0.0
        body_term_bonus = 0.0
        if q_domain_terms:
            title_hits = sum(1 for t in q_domain_terms if t in sec_only_lower)
            body_hits = sum(1 for t in q_domain_terms if t in full_lower)
            title_hit_bonus = 0.32 * (title_hits / len(q_domain_terms))
            body_term_bonus = 0.22 * (body_hits / len(q_domain_terms))

        norm_dense = d_score / max(1e-6, max_dense)
        norm_bm25 = b_score / max(1e-6, max_bm25) if max_bm25 > 0 else 0.0
        rerank_score = (
            0.40 * (rrf_score * (rrf_k + 1) / 2.0)
            + 0.25 * norm_dense
            + 0.35 * norm_bm25
            + sec_overlap_bonus
            + title_hit_bonus
            + body_term_bonus
        )

        if mode == "dense":
            final_score = d_score
        elif mode == "bm25":
            final_score = b_score
        else:
            final_score = rerank_score

        citation = f"[{doc.title} § {ch.section_title}]"
        scored_items.append(
            {
                "chunk_id": ch.id,
                "doc_key": doc.doc_key,
                "doc_title": doc.title,
                "section_title": ch.section_title,
                "citation": citation,
                "content": ch.content,
                "scores": {
                    "final": round(float(final_score), 4),
                    "dense": round(float(d_score), 4),
                    "bm25": round(float(b_score), 4),
                    "rrf": round(float(rrf_score), 5),
                    "rerank": round(float(rerank_score), 4),
                },
            }
        )

    scored_items.sort(key=lambda x: x["scores"]["final"], reverse=True)
    reranker_backend = "local_cross_signal_rerank"
    if mode == "hybrid_rerank":
        remote_hits = _remote_cross_encoder_rerank(query, scored_items[: max(8, top_k * 2)])
        if remote_hits is not None:
            scored_items = remote_hits
            reranker_backend = f"remote_cross_encoder:{settings.reranker_model}"

    top_hits = scored_items[: max(1, min(top_k, 10))]
    top1 = top_hits[0] if top_hits else None
    # 置信度门控（Out-of-Scope Refusal Gate）：要求双路互相印证（防止单词偶发 BM25 误命中且语义为 0）
    grounded = bool(
        top1
        and (
            (top1["scores"]["bm25"] >= 2.0 and top1["scores"]["dense"] >= 0.12)
            or top1["scores"]["dense"] >= 0.35
        )
    )
    refusal_hint = (
        None
        if grounded
        else "制度知识库中未检索到高置信度匹配条款，请如实告知用户当前规章未覆盖该问题，严禁凭空编造规定。"
    )
    return {
        "query": query,
        "mode": mode,
        "grounded": grounded,
        "refusal_hint": refusal_hint,
        "total_chunks_scanned": len(rows),
        "embedding_backend": "remote_api" if (settings.embedding_api_key and settings.embedding_model) else f"local_semantic_{LOCAL_EMBED_DIM}d",
        "reranker_backend": reranker_backend,
        "hits": top_hits,
    }
