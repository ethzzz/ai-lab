"""双通道知识检索器：BM25/FTS5 + 可选稠密向量 + RRF 融合 + 父块去重 + 置信度拒答判别。

设计亮点：
1. 始终以子块（~400 字）做精准召回，返回时附带对应父块正文（~1100 字）喂给模型（Small-to-Big）；
2. 单篇文档最多占 2 个席位，避免同一篇文章的重叠片段占满 Top 5；
3. 显式计算查询词覆盖率（term coverage）与最高相关性分数，对明显库外问题（如天气/八卦）
   直接标记 `grounded=False`，阻止模型拿低分噪声强行编造回答。
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import kb_store
from .tokenizer import extract_query_terms


@dataclass
class RetrievedHit:
    ref: int
    chunk_id: str
    parent_id: str
    slug: str
    title: str
    category: str
    heading_path: str
    anchor: str
    url: str
    score: float
    channel: str
    snippet: str
    parent_content: str

    def full_url(self) -> str:
        return f"{self.url}#{self.anchor}" if self.anchor else self.url

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "chunk_id": self.chunk_id,
            "parent_id": self.parent_id,
            "slug": self.slug,
            "title": self.title,
            "category": self.category,
            "heading_path": self.heading_path,
            "anchor": self.anchor,
            "url": self.full_url(),
            "score": self.score,
            "channel": self.channel,
            "snippet": self.snippet,
        }


@dataclass
class RetrievalResult:
    hits: list[RetrievedHit]
    mode: str  # "bm25" | "hybrid"
    retrieval_ms: int
    grounded: bool
    query_terms: list[str]
    best_coverage: float


def rrf_merge(
    ranked_lists: list[list[dict[str, Any]]],
    *,
    weights: list[float] | None = None,
    k: int = 60,
) -> list[dict[str, Any]]:
    """倒数排名融合（Reciprocal Rank Fusion），天然抗量纲差异。"""
    if not ranked_lists:
        return []
    w_list = weights or [1.0] * len(ranked_lists)
    scores: dict[str, float] = defaultdict(float)
    meta: dict[str, dict[str, Any]] = {}
    channels: dict[str, set[str]] = defaultdict(set)

    for items, weight in zip(ranked_lists, w_list):
        for rank, item in enumerate(items, start=1):
            cid = str(item["chunk_id"])
            scores[cid] += weight / (k + rank)
            channels[cid].add(str(item.get("channel") or "bm25"))
            if cid not in meta:
                meta[cid] = dict(item)

    merged: list[dict[str, Any]] = []
    for cid, sc in sorted(scores.items(), key=lambda x: x[1], reverse=True):
        entry = dict(meta[cid])
        entry["score"] = round(sc, 5)
        entry["channel"] = "+".join(sorted(channels[cid]))
        merged.append(entry)
    return merged


def _term_coverage(query_terms: list[str], candidate: dict[str, Any]) -> float:
    """计算高信息量查询词在候选切片（标题 + 章节 + 正文）中的覆盖比例。"""
    if not query_terms:
        return 0.0
    hay = (
        f"{candidate.get('title', '')} "
        f"{candidate.get('heading_path', '')} "
        f"{candidate.get('text', '')}"
    ).lower()
    matched = sum(1 for t in query_terms if t.lower() in hay)
    return matched / len(query_terms)


def _dedup_and_select(
    candidates: list[dict[str, Any]],
    *,
    top_k: int,
    max_per_doc: int = 2,
) -> list[dict[str, Any]]:
    """按 parent_id 去重并限制单篇文档最多占 max_per_doc 个结果，保持证据多样性。"""
    seen_parents: set[str] = set()
    doc_counts: dict[str, int] = defaultdict(int)
    selected: list[dict[str, Any]] = []

    for cand in candidates:
        pid = str(cand["parent_id"])
        slug = str(cand["slug"])
        if pid in seen_parents:
            continue
        if doc_counts[slug] >= max_per_doc:
            continue
        seen_parents.add(pid)
        doc_counts[slug] += 1
        selected.append(cand)
        if len(selected) >= top_k:
            break
    return selected


def retrieve_sync(
    query: str,
    *,
    category: str | None = None,
    top_k: int = 5,
    query_vec: list[float] | None = None,
    embed_model: str = "",
    db_path: str | Path | None = None,
    min_bm25_score: float = 1.6,
    min_term_coverage: float = 0.28,
    min_vector_sim: float = 0.48,
) -> RetrievalResult:
    """同步检索核心（便于单测与离线评测脚本直接调用）。"""
    t0 = time.perf_counter()
    query_terms = extract_query_terms(query)
    bm25_hits = kb_store.search_bm25(query, category=category, top_k=24, db_path=db_path)

    vec_hits: list[dict[str, Any]] = []
    if query_vec and embed_model:
        vec_hits = kb_store.search_vector(
            query_vec,
            embed_model=embed_model,
            category=category,
            top_k=24,
            db_path=db_path,
        )

    if vec_hits:
        mode = "hybrid"
        candidates = rrf_merge([vec_hits, bm25_hits], weights=[1.15, 1.0])
    else:
        mode = "bm25"
        candidates = bm25_hits

    # 为 BM25 通道补充基于「查询词覆盖率 × BM25」的轻度重排，显著压低只命中单个高频字的噪声
    if mode == "bm25" and candidates and query_terms:
        for c in candidates:
            cov = _term_coverage(query_terms, c)
            c["_cov"] = cov
            c["_rank_score"] = float(c["score"]) * (0.45 + 0.85 * cov)
        candidates.sort(key=lambda x: x["_rank_score"], reverse=True)
    else:
        for c in candidates:
            c["_cov"] = _term_coverage(query_terms, c)

    picked = _dedup_and_select(candidates, top_k=max(1, min(top_k, 10)), max_per_doc=2)

    best_cov = max((float(c.get("_cov", 0.0)) for c in picked), default=0.0)
    top_bm25 = max((float(h["score"]) for h in bm25_hits[:3]), default=0.0)
    top_vec = max((float(h["score"]) for h in vec_hits[:3]), default=0.0)

    if not picked:
        grounded = False
    elif mode == "hybrid":
        grounded = (top_vec >= min_vector_sim) or (top_bm25 >= min_bm25_score and best_cov >= min_term_coverage)
    else:
        # 严格校验：既要有足够 BM25 区分度，又必须覆盖合理比例的查询技术词
        grounded = (top_bm25 >= min_bm25_score) and (best_cov >= min_term_coverage)

    hits: list[RetrievedHit] = []
    for idx, c in enumerate(picked, start=1):
        snippet = str(c["text"]).strip()
        if len(snippet) > 360:
            snippet = snippet[:360].rstrip() + "…"
        hits.append(
            RetrievedHit(
                ref=idx,
                chunk_id=str(c["chunk_id"]),
                parent_id=str(c["parent_id"]),
                slug=str(c["slug"]),
                title=str(c["title"]),
                category=str(c["category"]),
                heading_path=str(c["heading_path"]),
                anchor=str(c["anchor"]),
                url=str(c["url"]),
                score=round(float(c["score"]), 4),
                channel=str(c.get("channel") or mode),
                snippet=snippet,
                parent_content=str(c["parent_content"]),
            )
        )

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return RetrievalResult(
        hits=hits,
        mode=mode,
        retrieval_ms=elapsed_ms,
        grounded=grounded,
        query_terms=query_terms,
        best_coverage=round(best_cov, 3),
    )


async def retrieve_async(
    query: str,
    *,
    category: str | None = None,
    top_k: int = 5,
    db_path: str | Path | None = None,
) -> RetrievalResult:
    """异步在线检索入口：若已配置 Embedding 且索引存在向量，自动并行启用混合检索。"""
    import asyncio

    from .embeddings import EmbeddingClient

    stats = kb_store.get_stats(db_path)
    embed_client = EmbeddingClient()
    query_vec: list[float] | None = None
    embed_model = ""

    if embed_client.is_enabled() and stats.get("embedded_chunks", 0) > 0:
        embed_model = embed_client.model
        query_vec = await embed_client.embed_one(query)

    return await asyncio.to_thread(
        retrieve_sync,
        query,
        category=category,
        top_k=top_k,
        query_vec=query_vec,
        embed_model=embed_model,
        db_path=db_path,
    )
