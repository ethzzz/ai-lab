"""M6 Study Copilot Trace 观测与单次/汇总成本诊断引擎。

对齐线上网关 DeepSeek / OpenAI 兼容模型计费模型（元/百万 Token）：
- 输入缓存未命中（uncached prompt）：¥2.00 / 1M tokens
- 输入缓存命中（cached prompt）：¥0.04 / 1M tokens（节省 98%）
- 输出补全（completion）：¥8.00 / 1M tokens
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import store

# 估算单价（RMB 元 / 1,000,000 tokens，与线上网关 DeepSeek 高峰标准口径一致）
PRICE_PROMPT_UNCACHED_PER_M = 2.00
PRICE_PROMPT_CACHED_PER_M = 0.04
PRICE_COMPLETION_PER_M = 8.00


def estimate_run_cost(usage: dict[str, Any] | None, cached_tokens_override: int = 0) -> dict[str, float]:
    """根据单次 Run 的 Token 用量与缓存命中数折算估算成本（人民币元）及缓存节省金额。"""
    u = usage or {}
    prompt = max(0, int(u.get("prompt_tokens") or 0))
    completion = max(0, int(u.get("completion_tokens") or 0))
    cached = max(0, int(cached_tokens_override or u.get("cached_tokens") or 0))
    cached = min(cached, prompt) if prompt > 0 else cached
    uncached = max(0, prompt - cached)

    cost_uncached = (uncached / 1_000_000.0) * PRICE_PROMPT_UNCACHED_PER_M
    cost_cached = (cached / 1_000_000.0) * PRICE_PROMPT_CACHED_PER_M
    cost_completion = (completion / 1_000_000.0) * PRICE_COMPLETION_PER_M
    total_cny = cost_uncached + cost_cached + cost_completion

    cost_without_cache = (prompt / 1_000_000.0) * PRICE_PROMPT_UNCACHED_PER_M + cost_completion
    savings_cny = max(0.0, cost_without_cache - total_cny)
    hit_rate = round(cached / prompt, 4) if prompt > 0 else 0.0

    return {
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "uncached_prompt_tokens": uncached,
        "completion_tokens": completion,
        "total_tokens": max(prompt + completion, int(u.get("total_tokens") or 0)),
        "cache_hit_rate": hit_rate,
        "est_cost_cny": round(total_cny, 6),
        "cache_savings_cny": round(savings_cny, 6),
    }


def extract_stage_timings(steps: list[dict[str, Any]] | None) -> dict[str, int]:
    """将单次 Run 的步骤列表聚合为检索 / 工具 / 生成 / 其他四段耗时（ms）。"""
    out = {"retrieve_ms": 0, "tool_ms": 0, "generate_ms": 0, "other_ms": 0}
    for st in steps or []:
        stage = str(st.get("stage") or "")
        ms = max(0, int(st.get("ms") or 0))
        if stage in ("rewrite", "retrieve", "rerank"):
            out["retrieve_ms"] += ms
        elif stage.startswith("tool_") or stage == "approval":
            out["tool_ms"] += ms
        elif stage == "generate" or stage.startswith("agent_"):
            out["generate_ms"] += ms
        else:
            out["other_ms"] += ms
    return out


def _percentile(values: list[int], q: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return int(ordered[idx])


def build_user_diagnostics(
    uid: str,
    *,
    limit: int = 30,
    quota_snapshot: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """聚合当前用户的最近 Run 全链路 Trace、延迟水位、缓存命中率、估算成本与历史 Eval 趋势。"""
    runs = store.list_runs_detailed(uid, limit=max(1, min(limit, 80)), db_path=db_path)

    total_runs = len(runs)
    grounded_runs = 0
    guardrail_blocks = 0
    ttfts: list[int] = []
    totals: list[int] = []
    sum_prompt = 0
    sum_cached = 0
    sum_completion = 0
    sum_tokens = 0
    sum_cost = 0.0
    sum_savings = 0.0
    total_invalid_cites = 0

    trace_rows: list[dict[str, Any]] = []
    for r in runs:
        status = str(r.get("status") or "completed")
        if status == "blocked":
            guardrail_blocks += 1
        if r.get("grounded"):
            grounded_runs += 1
        ttft = int(r.get("ttft_ms") or 0)
        tot_ms = int(r.get("total_ms") or 0)
        if ttft > 0:
            ttfts.append(ttft)
        if tot_ms > 0:
            totals.append(tot_ms)

        cost = estimate_run_cost(r.get("usage"), int(r.get("cached_tokens") or 0))
        sum_prompt += int(cost["prompt_tokens"])
        sum_cached += int(cost["cached_tokens"])
        sum_completion += int(cost["completion_tokens"])
        sum_tokens += int(cost["total_tokens"])
        sum_cost += float(cost["est_cost_cny"])
        sum_savings += float(cost["cache_savings_cny"])

        ctx = r.get("context_stats") or {}
        cite_audit = ctx.get("citation_audit") if isinstance(ctx, dict) else None
        inv_cites = len((cite_audit or {}).get("invalid_refs_removed") or [])
        total_invalid_cites += inv_cites

        timings = extract_stage_timings(r.get("steps"))
        tool_names = [str(tc.get("name") or "") for tc in (r.get("tool_calls") or []) if tc.get("name")]

        trace_rows.append(
            {
                "id": r["id"],
                "run_uuid": r.get("run_uuid") or "",
                "session_id": int(r.get("session_id") or 0),
                "query": str(r.get("query") or "")[:90],
                "category": str(r.get("category") or "all"),
                "retrieval_mode": str(r.get("retrieval_mode") or "multi_rrf"),
                "status": status,
                "grounded": bool(r.get("grounded")),
                "ttft_ms": ttft,
                "total_ms": tot_ms,
                "timings": timings,
                "prompt_tokens": int(cost["prompt_tokens"]),
                "cached_tokens": int(cost["cached_tokens"]),
                "completion_tokens": int(cost["completion_tokens"]),
                "total_tokens": int(cost["total_tokens"]),
                "cache_hit_rate": float(cost["cache_hit_rate"]),
                "est_cost_cny": float(cost["est_cost_cny"]),
                "memories_attached": int(ctx.get("memories_attached") or 0) if isinstance(ctx, dict) else 0,
                "masked_observations": int(ctx.get("masked_observations") or 0) if isinstance(ctx, dict) else 0,
                "compacted_blocks": int(ctx.get("compacted_blocks") or 0) if isinstance(ctx, dict) else 0,
                "invalid_citations_removed": inv_cites,
                "guardrail_reason": str(ctx.get("guardrail_reason") or "") if isinstance(ctx, dict) else "",
                "tools": tool_names,
                "created_at": r.get("created_at") or "",
            }
        )

    eval_history = store.list_eval_runs(limit=10, db_path=db_path)
    rag_eval_trend: list[dict[str, Any]] = []
    latest_m6_eval: dict[str, Any] | None = None
    for ev in eval_history:
        ver = str(ev.get("dataset_version") or "")
        metrics = ev.get("metrics") or {}
        if ver.startswith("m6-"):
            if latest_m6_eval is None:
                latest_m6_eval = {
                    "id": ev["id"],
                    "dataset_version": ver,
                    "created_at": ev["created_at"],
                    "trajectory": metrics.get("trajectory") or {},
                    "redteam": metrics.get("redteam") or {},
                }
        else:
            configs = metrics.get("configs") or []
            best = configs[-1] if configs else None
            bm = (best or {}).get("metrics") or {}
            rag_eval_trend.append(
                {
                    "id": ev["id"],
                    "dataset_version": ver,
                    "created_at": ev["created_at"],
                    "best_label": (best or {}).get("label", ""),
                    "recall_at_5": bm.get("recall_at_5"),
                    "mrr": bm.get("mrr"),
                    "refusal_rate": bm.get("refusal_rate"),
                    "avg_ms": bm.get("avg_ms"),
                }
            )

    summary = {
        "total_runs": total_runs,
        "grounded_rate": round(grounded_runs / total_runs, 4) if total_runs else 0.0,
        "guardrail_blocks": guardrail_blocks,
        "invalid_citations_removed": total_invalid_cites,
        "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else 0.0,
        "p95_ttft_ms": _percentile(ttfts, 0.95),
        "avg_total_ms": round(sum(totals) / len(totals), 1) if totals else 0.0,
        "total_prompt_tokens": sum_prompt,
        "total_cached_tokens": sum_cached,
        "total_completion_tokens": sum_completion,
        "total_tokens": sum_tokens,
        "overall_cache_hit_rate": round(sum_cached / sum_prompt, 4) if sum_prompt > 0 else 0.0,
        "est_total_cost_cny": round(sum_cost, 4),
        "est_cache_savings_cny": round(sum_savings, 4),
        "pricing_per_million_cny": {
            "prompt_uncached": PRICE_PROMPT_UNCACHED_PER_M,
            "prompt_cached": PRICE_PROMPT_CACHED_PER_M,
            "completion": PRICE_COMPLETION_PER_M,
        },
    }

    return {
        "summary": summary,
        "quota": quota_snapshot,
        "runs": trace_rows,
        "rag_eval_trend": rag_eval_trend,
        "m6_eval": latest_m6_eval,
    }
