"""多路混合知识检索器（M2 升级）：多轮改写 + BM25/Multi-Query/向量 RRF 融合 + 多策略精排 + 置信度拒答。

设计亮点：
1. 始终以子块（~480 字）做精准召回，返回时附带对应父块正文（~1350 字）喂给模型（Small-to-Big）；
2. 多路召回融合：支持原问 BM25 + 改写/同义扩展 BM25 + 可选稠密向量，经 RRF（k=60）无量纲融合；
3. 两级精排：默认 0ms 多特征 Heuristic 精排，支持一键切换 glm-4.7-flash Listwise 精排或外部 Rerank API；
4. 单篇文档最多占 2 个席位，并显式校验查询词覆盖率与相关性分数，对明显库外问题（天气/股价等）
   直接标记 `grounded=False`，阻止模型拿低分噪声硬编。
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import kb_store
from .reranker import compute_field_coverage, heuristic_rerank, rerank_async
from .rewriter import RewriteResult, is_non_tech_ood, rewrite_query_async, rewrite_query_sync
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
    mode: str  # "bm25" | "multi_rrf" | "hybrid"
    retrieval_ms: int
    grounded: bool
    query_terms: list[str]
    best_coverage: float
    rewritten_query: str = ""
    expanded_queries: list[str] = field(default_factory=list)
    rewrite_used_llm: bool = False
    rewrite_reason: str = "original"
    rewrite_ms: int = 0
    rerank_mode: str = "heuristic"
    rerank_ms: int = 0
    rerank_used_llm: bool = False
    top_relevance: float | None = None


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
    plain_cov, _, _ = compute_field_coverage(query_terms, candidate)
    return plain_cov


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


def _build_hits(picked: list[dict[str, Any]], fallback_mode: str) -> list[RetrievedHit]:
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
                channel=str(c.get("channel") or fallback_mode),
                snippet=snippet,
                parent_content=str(c["parent_content"]),
            )
        )
    return hits


def _recall_candidates_sync(
    standalone_query: str,
    *,
    extra_queries: list[str] | None = None,
    category: str | None = None,
    query_vec: list[float] | None = None,
    embed_model: str = "",
    db_path: str | Path | None = None,
    use_rrf: bool = True,
) -> tuple[list[dict[str, Any]], str, float, float]:
    """执行多路召回并按需走 RRF 融合，返回 `(candidates, mode, top_bm25, top_vec)`。"""
    bm25_main = kb_store.search_bm25(standalone_query, category=category, top_k=28, db_path=db_path)
    ranked_lists: list[list[dict[str, Any]]] = []
    weights: list[float] = []

    if bm25_main:
        ranked_lists.append(bm25_main)
        weights.append(1.0)

    top_bm25 = max((float(h["score"]) for h in bm25_main[:3]), default=0.0)

    for eq in extra_queries or []:
        if not eq or eq.strip().lower() == standalone_query.strip().lower():
            continue
        sub_hits = kb_store.search_bm25(eq, category=category, top_k=24, db_path=db_path)
        if sub_hits:
            for item in sub_hits:
                item["channel"] = "bm25_exp"
            ranked_lists.append(sub_hits)
            weights.append(0.82)
            top_bm25 = max(top_bm25, max((float(h["score"]) for h in sub_hits[:3]), default=0.0))

    vec_hits: list[dict[str, Any]] = []
    if query_vec and embed_model:
        vec_hits = kb_store.search_vector(
            query_vec,
            embed_model=embed_model,
            category=category,
            top_k=28,
            db_path=db_path,
        )
        if vec_hits:
            ranked_lists.append(vec_hits)
            weights.append(1.2)

    top_vec = max((float(h["score"]) for h in vec_hits[:3]), default=0.0)

    if vec_hits and len(ranked_lists) >= 2 and use_rrf:
        mode = "hybrid"
        candidates = rrf_merge(ranked_lists, weights=weights)
    elif vec_hits and len(ranked_lists) == 1:
        mode = "hybrid"
        candidates = vec_hits
    elif len(ranked_lists) >= 2 and use_rrf:
        mode = "multi_rrf"
        candidates = rrf_merge(ranked_lists, weights=weights)
    else:
        mode = "bm25"
        candidates = bm25_main

    return candidates, mode, top_bm25, top_vec


def _evaluate_grounding(
    picked: list[dict[str, Any]],
    *,
    mode: str,
    top_bm25: float,
    top_vec: float,
    min_bm25_score: float,
    min_term_coverage: float,
    min_vector_sim: float,
    top_relevance: float | None = None,
) -> tuple[bool, float]:
    best_cov = max((float(c.get("_cov", 0.0)) for c in picked), default=0.0)
    if not picked:
        return False, 0.0
    # LLM 精排明确判为完全无关（<= 2.5 / 10）时强制拒答
    if top_relevance is not None and top_relevance <= 2.5:
        return False, best_cov
    if mode == "hybrid":
        grounded = (top_vec >= min_vector_sim) or (top_bm25 >= min_bm25_score and best_cov >= min_term_coverage)
    else:
        grounded = (top_bm25 >= min_bm25_score) and (best_cov >= min_term_coverage)
    return grounded, best_cov


def retrieve_sync(
    query: str,
    *,
    category: str | None = None,
    top_k: int = 5,
    query_vec: list[float] | None = None,
    embed_model: str = "",
    db_path: str | Path | None = None,
    history: list[dict[str, str]] | None = None,
    enable_rewrite: bool = False,
    enable_synonym_expansion: bool = False,
    extra_queries: list[str] | None = None,
    rerank_mode: str = "heuristic",
    use_rrf: bool = True,
    enable_ood_guard: bool = True,
    max_per_doc: int = 2,
    min_bm25_score: float = 1.6,
    min_term_coverage: float = 0.28,
    min_vector_sim: float = 0.48,
) -> RetrievalResult:
    """同步检索核心（便于单测与离线 30 题评测脚本按配置对比调用）。"""
    t0 = time.perf_counter()

    if enable_ood_guard and is_non_tech_ood(query):
        return RetrievalResult(
            hits=[],
            mode="bm25",
            retrieval_ms=int((time.perf_counter() - t0) * 1000),
            grounded=False,
            query_terms=extract_query_terms(query),
            best_coverage=0.0,
            rewritten_query=query,
            rewrite_reason="ood_guard",
            rerank_mode=(rerank_mode or "heuristic").strip().lower(),
        )

    rw = RewriteResult(original_query=query, standalone_query=query)
    if enable_rewrite or enable_synonym_expansion:
        rw = rewrite_query_sync(
            query,
            history if enable_rewrite else None,
            enable_synonym_expansion=enable_synonym_expansion,
        )

    standalone = rw.standalone_query or query
    merged_extras = list(rw.expanded_queries)
    for eq in extra_queries or []:
        if eq and eq not in merged_extras:
            merged_extras.append(eq)

    query_terms = extract_query_terms(standalone)
    extra_terms: list[str] = []
    for eq in merged_extras:
        extra_terms.extend(extract_query_terms(eq))

    candidates, mode, top_bm25, top_vec = _recall_candidates_sync(
        standalone,
        extra_queries=merged_extras,
        category=category,
        query_vec=query_vec,
        embed_model=embed_model,
        db_path=db_path,
        use_rrf=use_rrf,
    )

    t_rr = time.perf_counter()
    norm_rr = (rerank_mode or "heuristic").strip().lower()
    if norm_rr == "off":
        for c in candidates:
            c["_cov"] = _term_coverage(query_terms, c)
    elif norm_rr == "m1_cov":
        # 精确复现 M1 的 BM25 × 覆盖率轻度重排（用于离线评测对照）
        if mode == "bm25" and candidates and query_terms:
            for c in candidates:
                cov = _term_coverage(query_terms, c)
                c["_cov"] = cov
                c["_rank_score"] = float(c["score"]) * (0.45 + 0.85 * cov)
            candidates.sort(key=lambda x: x["_rank_score"], reverse=True)
        else:
            for c in candidates:
                c["_cov"] = _term_coverage(query_terms, c)
    else:
        candidates = heuristic_rerank(
            standalone,
            candidates,
            query_terms=query_terms,
            extra_terms=extra_terms,
        )
    rerank_ms = int((time.perf_counter() - t_rr) * 1000)

    picked = _dedup_and_select(candidates, top_k=max(1, min(top_k, 10)), max_per_doc=max_per_doc)
    grounded, best_cov = _evaluate_grounding(
        picked,
        mode=mode,
        top_bm25=top_bm25,
        top_vec=top_vec,
        min_bm25_score=min_bm25_score,
        min_term_coverage=min_term_coverage,
        min_vector_sim=min_vector_sim,
    )

    hits = _build_hits(picked, mode)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return RetrievalResult(
        hits=hits,
        mode=mode,
        retrieval_ms=elapsed_ms,
        grounded=grounded,
        query_terms=query_terms,
        best_coverage=round(best_cov, 3),
        rewritten_query=standalone,
        expanded_queries=merged_extras,
        rewrite_used_llm=rw.used_llm,
        rewrite_reason=rw.reason,
        rewrite_ms=rw.ms,
        rerank_mode=norm_rr,
        rerank_ms=rerank_ms,
    )


async def retrieve_async(
    query: str,
    *,
    category: str | None = None,
    top_k: int = 5,
    history: list[dict[str, str]] | None = None,
    use_llm_rewrite: bool = True,
    enable_synonym_expansion: bool = True,
    enable_ood_guard: bool = True,
    rerank_mode: str | None = None,
    fast_provider: Any | None = None,
    db_path: str | Path | None = None,
    min_bm25_score: float = 1.6,
    min_term_coverage: float = 0.28,
    min_vector_sim: float = 0.48,
) -> RetrievalResult:
    """异步在线检索入口：多轮改写 → 多路 RRF 召回（自动融合 Dense 向量）→ 多策略精排 → 拒答判别。"""
    import asyncio

    t0 = time.perf_counter()
    if rerank_mode:
        active_rerank_mode = rerank_mode.strip().lower()
    else:
        try:
            from ..config import get_settings

            active_rerank_mode = (get_settings().study_rerank_mode or "heuristic").strip().lower()
        except Exception:
            active_rerank_mode = "heuristic"

    if enable_ood_guard and is_non_tech_ood(query):
        return RetrievalResult(
            hits=[],
            mode="bm25",
            retrieval_ms=int((time.perf_counter() - t0) * 1000),
            grounded=False,
            query_terms=extract_query_terms(query),
            best_coverage=0.0,
            rewritten_query=query,
            rewrite_reason="ood_guard",
            rerank_mode=active_rerank_mode,
        )

    # 1) 多轮指代改写 + 技术同义词扩展
    rw = await rewrite_query_async(
        query,
        history=history,
        use_llm=use_llm_rewrite,
        fast_provider=fast_provider,
        enable_synonym_expansion=enable_synonym_expansion,
    )
    standalone = rw.standalone_query or query
    query_terms = extract_query_terms(standalone)
    extra_terms: list[str] = []
    for eq in rw.expanded_queries:
        extra_terms.extend(extract_query_terms(eq))

    # 2) 若已配置 Embedding 且库内存在向量，自动并行启用稠密向量通道
    stats = kb_store.get_stats(db_path)
    query_vec: list[float] | None = None
    embed_model = ""
    if stats.get("embedded_chunks", 0) > 0:
        from .embeddings import EmbeddingClient

        embed_client = EmbeddingClient()
        if embed_client.is_enabled():
            embed_model = embed_client.model
            query_vec = await embed_client.embed_one(standalone)

    candidates, mode, top_bm25, top_vec = await asyncio.to_thread(
        _recall_candidates_sync,
        standalone,
        extra_queries=rw.expanded_queries,
        category=category,
        query_vec=query_vec,
        embed_model=embed_model,
        db_path=db_path,
        use_rrf=True,
    )

    # 先按 parent_id 去重到 16 条以内再送精排，避免同一父块占满精排预算
    dedup_for_rerank = _dedup_and_select(candidates, top_k=16, max_per_doc=3)

    # 3) 精排（heuristic / llm / api / off）
    # 仅在词法或向量达到最起码召回信号时才调用 LLM 精排，避免对明显库外噪音浪费快模型调用
    prelim_cov = max((_term_coverage(query_terms, c) for c in dedup_for_rerank[:5]), default=0.0)
    should_call_llm_rerank = (
        active_rerank_mode == "llm"
        and bool(dedup_for_rerank)
        and (top_bm25 >= min_bm25_score * 0.7 or top_vec >= min_vector_sim * 0.8 or prelim_cov >= 0.25)
    )
    effective_rr_mode = active_rerank_mode if (active_rerank_mode != "llm" or should_call_llm_rerank) else "heuristic"

    rr = await rerank_async(
        standalone,
        dedup_for_rerank,
        mode=effective_rr_mode,
        query_terms=query_terms,
        extra_terms=extra_terms,
        top_n=10,
        fast_provider=fast_provider,
    )

    picked = _dedup_and_select(rr.candidates, top_k=max(1, min(top_k, 10)), max_per_doc=2)
    grounded, best_cov = _evaluate_grounding(
        picked,
        mode=mode,
        top_bm25=top_bm25,
        top_vec=top_vec,
        min_bm25_score=min_bm25_score,
        min_term_coverage=min_term_coverage,
        min_vector_sim=min_vector_sim,
        top_relevance=rr.top_relevance,
    )

    hits = _build_hits(picked, mode)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return RetrievalResult(
        hits=hits,
        mode=mode,
        retrieval_ms=elapsed_ms,
        grounded=grounded,
        query_terms=query_terms,
        best_coverage=round(best_cov, 3),
        rewritten_query=standalone,
        expanded_queries=rw.expanded_queries,
        rewrite_used_llm=rw.used_llm,
        rewrite_reason=rw.reason,
        rewrite_ms=rw.ms,
        rerank_mode=rr.mode,
        rerank_ms=rr.ms,
        rerank_used_llm=rr.used_llm,
        top_relevance=rr.top_relevance,
    )
