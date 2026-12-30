"""多策略检索精排器（M2 核心模块）：支持 off / heuristic / llm / api 四种模式与无感降级。

设计要点：
1. `heuristic`（默认、0ms 离线确定性）：融合 RRF/BM25 排名先验、标题/章节/正文分权查询词覆盖率、
   技术英文标识符精确命中奖励与连续短语奖励；
2. `llm`（glm-4.7-flash Listwise 精排）：将 RRF Top 10 压缩成紧凑证据清单一次性打分（0..10），
   兼顾深层语义相关性与 ~1s 级可控延迟；任何超时、限流或 JSON 异常自动 fail-open 回落 heuristic；
3. `api`（外部 Cohere / BGE / DashScope 兼容 `/rerank` 接口）：配置 `STUDY_RERANK_BASE_URL` 后零代码切换。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

from .tokenizer import extract_query_terms

log = logging.getLogger("ai-lab.study.reranker")

_ASCII_TECH_RE = re.compile(r"[a-z][a-z0-9_+#.-]{2,32}", re.I)

_RERANK_SYSTEM = """你是技术博客 RAG 精排裁判。根据用户问题，为每个候选文档片段打 0~10 的相关性整数分：
- 9~10：直接回答了核心问题，包含所需机制、命令、参数或代码方案；
- 6~8：同一主题且高度相关，提供重要背景或部分答案；
- 3~5：仅沾边同一技术领域，未直接回答问题；
- 0~2：完全无关（例如天气、股价、闲聊等非技术问题，所有候选一律给 0 分）。

只输出合法 JSON，不要输出解释或代码块标记：
{"scores": [{"idx": 1, "score": 9}, {"idx": 2, "score": 4}]}"""


@dataclass
class RerankResult:
    candidates: list[dict[str, Any]]
    mode: str  # "off" | "heuristic" | "llm" | "api"
    ms: int = 0
    used_llm: bool = False
    top_relevance: float | None = None  # LLM 0..10 最高相关性分或 API 0..1 分


def compute_field_coverage(
    query_terms: list[str],
    candidate: dict[str, Any],
) -> tuple[float, float, float]:
    """返回 `(plain_coverage, weighted_coverage, tech_identifier_bonus)`。"""
    if not query_terms:
        return 0.0, 0.0, 0.0
    title = str(candidate.get("title") or "").lower()
    heading = str(candidate.get("heading_path") or "").lower()
    body = str(candidate.get("text") or "").lower()
    full_hay = f"{title} {heading} {body}"

    matched_plain = 0
    weighted_sum = 0.0
    tech_total = 0
    tech_hits = 0

    for term in query_terms:
        tl = term.lower()
        is_tech = bool(_ASCII_TECH_RE.fullmatch(tl))
        if is_tech:
            tech_total += 1
        in_title = tl in title
        in_heading = tl in heading
        in_body = tl in body
        if in_title or in_heading or in_body:
            matched_plain += 1
            if is_tech:
                tech_hits += 1
            # 命中标题或小节标题通常意味着该片段就是核心讲解节，而非顺口提及
            if in_title:
                weighted_sum += 1.45
            elif in_heading:
                weighted_sum += 1.25
            else:
                weighted_sum += 0.90

    n = len(query_terms)
    plain_cov = matched_plain / n
    weighted_cov = min(1.5, weighted_sum / n)
    tech_bonus = (tech_hits / tech_total) if tech_total > 0 else 0.0
    return plain_cov, weighted_cov, tech_bonus


def _exact_phrase_bonus(query: str, candidate: dict[str, Any]) -> float:
    """检查关键连续子串（如 `virtual threads` / `prompt caching` / `游标分页`）是否原样出现。"""
    q = (query or "").strip().lower()
    if len(q) < 4:
        return 0.0
    hay = (
        f"{candidate.get('title', '')} "
        f"{candidate.get('heading_path', '')} "
        f"{candidate.get('text', '')}"
    ).lower()
    bonus = 0.0
    # 英文双词/带连字符专业短语
    for m in re.finditer(r"[a-z0-9]+(?:[-_.][a-z0-9]+)+|[a-z]{3,}\s+[a-z]{3,}", q):
        phrase = m.group(0).strip()
        if len(phrase) >= 5 and phrase in hay:
            bonus += 0.12
    # 连续中文 4 字技术词组（去除疑问句尾后抽样）
    for m in re.finditer(r"[\u3400-\u9fff]{4,8}", q):
        seg = m.group(0)
        if seg in hay:
            bonus += 0.10
    return min(0.30, bonus)


def heuristic_rerank(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    query_terms: list[str] | None = None,
    extra_terms: list[str] | None = None,
) -> list[dict[str, Any]]:
    """确定性多特征精排（0ms）：结合原始排名先验 + 分域词覆盖 + 技术标识符精准命中 + 短语奖励。"""
    if not candidates:
        return []
    q_terms = query_terms if query_terms is not None else extract_query_terms(query)
    all_terms = list(q_terms)
    if extra_terms:
        seen = {t.lower() for t in all_terms}
        for t in extra_terms:
            if t.lower() not in seen:
                seen.add(t.lower())
                all_terms.append(t)

    max_base = max((float(c.get("score") or 0.0) for c in candidates), default=1.0) or 1.0
    total = len(candidates)
    out: list[dict[str, Any]] = []

    for rank, item in enumerate(candidates):
        c = dict(item)
        base_norm = float(c.get("score") or 0.0) / max_base
        rank_prior = 1.0 / (1.0 + 0.18 * rank)

        plain_cov, weighted_cov, tech_bonus = compute_field_coverage(q_terms, c)
        # 扩展术语（来自同义词桥接）作为补充信号，防止原问用口语时覆盖率偏低
        if extra_terms:
            ext_plain, ext_weighted, _ = compute_field_coverage(all_terms, c)
            best_plain = max(plain_cov, ext_plain)
            best_weighted = max(weighted_cov, ext_weighted * 0.92)
        else:
            best_plain = plain_cov
            best_weighted = weighted_cov

        phrase_bonus = _exact_phrase_bonus(query, c)
        # 多路共鸣加分（同时被 BM25 与向量/改写通道召回）
        channel_str = str(c.get("channel") or "")
        multi_channel_bonus = 0.08 if "+" in channel_str else 0.0

        final_score = (
            0.34 * base_norm
            + 0.14 * rank_prior
            + 0.34 * min(1.0, best_weighted / 1.25)
            + 0.12 * tech_bonus
            + phrase_bonus
            + multi_channel_bonus
        )
        c["_cov"] = round(best_plain, 4)
        c["_orig_cov"] = round(plain_cov, 4)
        c["_rerank_score"] = round(final_score, 5)
        # 保留通道基础分便于排查，同时用可读精排分覆盖展示 score 时不破坏阈值判断
        c["_base_score"] = float(c.get("score") or 0.0)
        out.append(c)

    out.sort(key=lambda x: (x["_rerank_score"], x["_base_score"]), reverse=True)
    return out


def _parse_llm_scores(raw: str, count: int) -> dict[int, float]:
    text = (raw or "").strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        items = obj.get("scores") if isinstance(obj, dict) else None
        if not isinstance(items, list):
            return {}
        out: dict[int, float] = {}
        for it in items:
            if not isinstance(it, dict):
                continue
            idx = int(it.get("idx") or 0)
            sc = float(it.get("score"))
            if 1 <= idx <= count:
                out[idx] = max(0.0, min(10.0, sc))
        return out
    except Exception:
        return {}


async def llm_listwise_rerank(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    query_terms: list[str] | None = None,
    extra_terms: list[str] | None = None,
    top_n: int = 10,
    fast_provider: Any | None = None,
    timeout_sec: float = 10.0,
) -> RerankResult:
    """使用高速轻量模型（glm-4.7-flash）对候选 Top N 做 Listwise 语义精排，失败自动降级 heuristic。"""
    t0 = time.perf_counter()
    # 先跑一遍 0ms heuristic 拿到高质量 Top N 候选并算好覆盖率，减少送入 LLM 的噪声
    pre = heuristic_rerank(query, candidates, query_terms=query_terms, extra_terms=extra_terms)
    if not pre:
        return RerankResult(candidates=[], mode="llm", ms=0, used_llm=False)

    head = pre[: max(1, min(top_n, len(pre)))]
    tail = pre[len(head) :]

    digest_lines: list[str] = []
    for idx, c in enumerate(head, start=1):
        snippet = str(c.get("text") or "").replace("\n", " ").strip()[:220]
        digest_lines.append(
            f"[{idx}] 《{c.get('title', '')}》 | 分类：{c.get('category', '')} | "
            f"章节：{c.get('heading_path', '')}\n摘要：{snippet}"
        )

    messages = [
        {"role": "system", "content": _RERANK_SYSTEM},
        {
            "role": "user",
            "content": f"用户问题：{query}\n\n候选片段：\n" + "\n\n".join(digest_lines),
        },
    ]

    try:
        provider = fast_provider
        if provider is None:
            from ..llm.gateway import get_fast_model_provider

            provider = get_fast_model_provider()
        turn = await asyncio.wait_for(
            provider.chat_with_tools(messages, enable_thinking=False),
            timeout=timeout_sec,
        )
        score_map = _parse_llm_scores(turn.content, len(head))
        if not score_map:
            raise ValueError("LLM 精排未返回有效 scores JSON")

        top_rel = max(score_map.values(), default=0.0)
        reordered: list[dict[str, Any]] = []
        for idx, c in enumerate(head, start=1):
            item = dict(c)
            llm_sc = score_map.get(idx, 3.0)
            prior = float(item.get("_rerank_score") or 0.0)
            blended = 0.72 * (llm_sc / 10.0) + 0.28 * min(1.0, prior)
            item["_llm_score"] = round(llm_sc, 2)
            item["_rerank_score"] = round(blended, 5)
            item["score"] = round(llm_sc, 2)
            reordered.append(item)
        reordered.sort(key=lambda x: (x["_rerank_score"], x.get("_base_score", 0.0)), reverse=True)
        return RerankResult(
            candidates=reordered + tail,
            mode="llm",
            ms=int((time.perf_counter() - t0) * 1000),
            used_llm=True,
            top_relevance=round(top_rel, 2),
        )
    except Exception as e:
        log.warning("LLM Listwise 精排失败，已自动降级为 heuristic：%s", e)
        return RerankResult(
            candidates=pre,
            mode="heuristic",
            ms=int((time.perf_counter() - t0) * 1000),
            used_llm=False,
            top_relevance=None,
        )


def _call_rerank_api_sync(
    base_url: str,
    api_key: str,
    model: str,
    query: str,
    documents: list[str],
    timeout_sec: float = 10.0,
) -> dict[int, float]:
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/rerank"):
        endpoint += "/rerank"
    payload = json.dumps(
        {"model": model, "query": query, "documents": documents, "top_n": len(documents)},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    results = data.get("results") or data.get("data") or []
    out: dict[int, float] = {}
    for item in results:
        idx = int(item.get("index"))
        sc = float(item.get("relevance_score") or item.get("score") or 0.0)
        out[idx] = sc
    return out


async def rerank_async(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    mode: str = "heuristic",
    query_terms: list[str] | None = None,
    extra_terms: list[str] | None = None,
    top_n: int = 10,
    fast_provider: Any | None = None,
) -> RerankResult:
    """统一精排调度入口（off / heuristic / llm / api）。"""
    t0 = time.perf_counter()
    norm_mode = (mode or "heuristic").strip().lower()
    if not candidates or norm_mode == "off":
        # off 模式仍填充 _cov 以便下游拒答校验统一读取
        q_terms = query_terms if query_terms is not None else extract_query_terms(query)
        out = []
        for item in candidates:
            c = dict(item)
            plain_cov, _, _ = compute_field_coverage(q_terms, c)
            c["_cov"] = round(plain_cov, 4)
            c["_orig_cov"] = round(plain_cov, 4)
            c["_base_score"] = float(c.get("score") or 0.0)
            out.append(c)
        return RerankResult(candidates=out, mode="off", ms=int((time.perf_counter() - t0) * 1000))

    if norm_mode == "llm":
        return await llm_listwise_rerank(
            query,
            candidates,
            query_terms=query_terms,
            extra_terms=extra_terms,
            top_n=top_n,
            fast_provider=fast_provider,
        )

    if norm_mode == "api":
        from ..config import get_settings

        s = get_settings()
        if s.study_rerank_base_url and s.study_rerank_model:
            pre = heuristic_rerank(query, candidates, query_terms=query_terms, extra_terms=extra_terms)
            head = pre[: max(1, min(top_n, len(pre)))]
            tail = pre[len(head) :]
            docs = [f"{c.get('title', '')} > {c.get('heading_path', '')}\n{str(c.get('text', ''))[:500]}" for c in head]
            try:
                scores = await asyncio.to_thread(
                    _call_rerank_api_sync,
                    s.study_rerank_base_url,
                    s.study_rerank_api_key,
                    s.study_rerank_model,
                    query,
                    docs,
                )
                if scores:
                    reordered = []
                    for i, c in enumerate(head):
                        item = dict(c)
                        sc = scores.get(i, 0.0)
                        item["_rerank_score"] = round(sc, 5)
                        item["score"] = round(sc, 4)
                        reordered.append(item)
                    reordered.sort(key=lambda x: x["_rerank_score"], reverse=True)
                    return RerankResult(
                        candidates=reordered + tail,
                        mode="api",
                        ms=int((time.perf_counter() - t0) * 1000),
                        used_llm=False,
                        top_relevance=round(max(scores.values(), default=0.0), 4),
                    )
            except Exception as e:
                log.warning("外部 Rerank API 调用失败，已自动降级为 heuristic：%s", e)

    ranked = heuristic_rerank(query, candidates, query_terms=query_terms, extra_terms=extra_terms)
    return RerankResult(
        candidates=ranked,
        mode="heuristic",
        ms=int((time.perf_counter() - t0) * 1000),
        used_llm=False,
    )
