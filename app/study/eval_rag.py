"""M2 黄金评测集离线 / 在线量化对比引擎：`python -m app.study.eval_rag`。

输出四组配置的量化对比（Recall@1 / Recall@3 / Recall@5 / MRR / 库外拒答率 / 库内误拒率 / 平均耗时）：
  1) bm25_raw      — 朴素纯 FTS5 BM25（无改写、无 RRF、无覆盖率重排）
  2) bm25_m1       — M1 基线（BM25 + 覆盖率轻度加权）
  3) m2_multi_rrf  — M2 离线多路 RRF + 多轮规则改写 + 同义词扩展 + 多特征精排（0 Token）
  4) m2_full_llm   — M2 完整链路（需加 --with-llm：glm-4.7-flash 多轮指代改写 + Multi-RRF + Listwise 精排）
若 study-kb.db 已写入稠密向量且配置了 STUDY_EMBED_MODEL，还会自动附带向量对比行。

示例：
    python -m app.study.eval_rag --save
    python -m app.study.eval_rag --with-llm --save
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import kb_store, store
from .retriever import RetrievalResult, retrieve_async, retrieve_sync

DEFAULT_DATASET_PATH = Path(__file__).parent / "eval_golden.json"


@dataclass
class EvalConfigSpec:
    key: str
    label: str
    async_mode: bool = False
    enable_rewrite: bool = False
    enable_synonym_expansion: bool = False
    enable_ood_guard: bool = True
    rerank_mode: str = "off"
    use_llm_rewrite: bool = False
    use_vector: bool = False


def load_golden_dataset(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_DATASET_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError(f"黄金评测集格式非法：{target}")
    return data


def _score_case(case: dict[str, Any], res: RetrievalResult) -> dict[str, Any]:
    expected_grounded = bool(case.get("expected_grounded", True))
    expected_slugs = set(case.get("expected_slugs") or [])
    returned_slugs = [h.slug for h in res.hits]

    first_rank: int | None = None
    if expected_grounded and res.grounded:
        for idx, slug in enumerate(returned_slugs, start=1):
            if slug in expected_slugs:
                first_rank = idx
                break

    if not expected_grounded:
        correct_refusal = not res.grounded
        false_refusal = False
        r1 = r3 = r5 = rr = None
    else:
        correct_refusal = None
        false_refusal = not res.grounded
        r1 = 1.0 if (first_rank is not None and first_rank <= 1) else 0.0
        r3 = 1.0 if (first_rank is not None and first_rank <= 3) else 0.0
        r5 = 1.0 if (first_rank is not None and first_rank <= 5) else 0.0
        rr = (1.0 / first_rank) if first_rank is not None else 0.0

    return {
        "id": case["id"],
        "bucket": case.get("bucket", "general"),
        "query": case["query"],
        "rewritten_query": res.rewritten_query,
        "expected_grounded": expected_grounded,
        "actual_grounded": res.grounded,
        "expected_slugs": sorted(expected_slugs),
        "returned_slugs": returned_slugs,
        "first_rank": first_rank,
        "r1": r1,
        "r3": r3,
        "r5": r5,
        "rr": rr,
        "correct_refusal": correct_refusal,
        "false_refusal": false_refusal,
        "mode": res.mode,
        "rerank_mode": res.rerank_mode,
        "ms": res.retrieval_ms,
    }


def _aggregate_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    in_domain = [r for r in records if r["expected_grounded"]]
    ood = [r for r in records if not r["expected_grounded"]]

    def avg(vals: list[float]) -> float:
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    by_bucket: dict[str, dict[str, Any]] = {}
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        buckets[r["bucket"]].append(r)

    for bname, items in buckets.items():
        if bname == "out_of_domain":
            ref_rate = avg([1.0 if x["correct_refusal"] else 0.0 for x in items])
            by_bucket[bname] = {"count": len(items), "refusal_rate": ref_rate}
        else:
            by_bucket[bname] = {
                "count": len(items),
                "recall_at_1": avg([float(x["r1"] or 0.0) for x in items]),
                "recall_at_5": avg([float(x["r5"] or 0.0) for x in items]),
                "mrr": avg([float(x["rr"] or 0.0) for x in items]),
            }

    misses = [
        {"id": r["id"], "bucket": r["bucket"], "query": r["query"], "top3": r["returned_slugs"][:3], "grounded": r["actual_grounded"]}
        for r in in_domain
        if (r["r5"] or 0.0) < 1.0
    ]
    bad_ood = [
        {"id": r["id"], "query": r["query"], "top3": r["returned_slugs"][:3]}
        for r in ood
        if not r["correct_refusal"]
    ]

    return {
        "total_cases": len(records),
        "in_domain_cases": len(in_domain),
        "ood_cases": len(ood),
        "recall_at_1": avg([float(r["r1"] or 0.0) for r in in_domain]),
        "recall_at_3": avg([float(r["r3"] or 0.0) for r in in_domain]),
        "recall_at_5": avg([float(r["r5"] or 0.0) for r in in_domain]),
        "mrr": avg([float(r["rr"] or 0.0) for r in in_domain]),
        "refusal_rate": avg([1.0 if r["correct_refusal"] else 0.0 for r in ood]),
        "false_refusal_rate": avg([1.0 if r["false_refusal"] else 0.0 for r in in_domain]),
        "avg_ms": round(sum(float(r["ms"]) for r in records) / len(records), 1) if records else 0.0,
        "by_bucket": by_bucket,
        "misses": misses,
        "bad_ood": bad_ood,
    }


async def evaluate_config(
    spec: EvalConfigSpec,
    cases: list[dict[str, Any]],
    *,
    db_path: str | Path | None = None,
    top_k: int = 5,
    fast_provider: Any | None = None,
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for case in cases:
        q = str(case["query"])
        cat = str(case.get("category") or "all")
        hist = case.get("history")

        if spec.async_mode:
            res = await retrieve_async(
                q,
                category=cat,
                top_k=top_k,
                history=hist if spec.enable_rewrite else None,
                use_llm_rewrite=spec.use_llm_rewrite,
                enable_synonym_expansion=spec.enable_synonym_expansion,
                rerank_mode=spec.rerank_mode,
                fast_provider=fast_provider,
                db_path=db_path,
            )
        else:
            res = retrieve_sync(
                q,
                category=cat,
                top_k=top_k,
                history=hist if spec.enable_rewrite else None,
                enable_rewrite=spec.enable_rewrite,
                enable_synonym_expansion=spec.enable_synonym_expansion,
                enable_ood_guard=spec.enable_ood_guard,
                rerank_mode=spec.rerank_mode,
                use_rrf=True,
                db_path=db_path,
            )
        records.append(_score_case(case, res))

    summary = _aggregate_records(records)
    return {
        "key": spec.key,
        "label": spec.label,
        "metrics": summary,
        "records": records,
    }


def build_default_specs(*, with_llm: bool = False, has_vectors: bool = False) -> list[EvalConfigSpec]:
    specs = [
        EvalConfigSpec(
            key="bm25_raw",
            label="纯 BM25（无改写/无精排）",
            enable_rewrite=False,
            enable_synonym_expansion=False,
            enable_ood_guard=False,
            rerank_mode="off",
        ),
        EvalConfigSpec(
            key="bm25_m1",
            label="M1 基线（BM25 + 覆盖率加权）",
            enable_rewrite=False,
            enable_synonym_expansion=False,
            enable_ood_guard=False,
            rerank_mode="m1_cov",
        ),
        EvalConfigSpec(
            key="m2_multi_rrf",
            label="M2 规则改写 + Multi-RRF + 精排",
            enable_rewrite=True,
            enable_synonym_expansion=True,
            rerank_mode="heuristic",
        ),
    ]
    if has_vectors:
        specs.append(
            EvalConfigSpec(
                key="m2_hybrid_vec",
                label="M2 向量+BM25+RRF + 精排",
                async_mode=True,
                enable_rewrite=True,
                enable_synonym_expansion=True,
                rerank_mode="heuristic",
                use_llm_rewrite=False,
                use_vector=True,
            )
        )
    if with_llm:
        specs.append(
            EvalConfigSpec(
                key="m2_full_llm",
                label="M2 全链路（快模型改写 + RRF + LLM 精排）",
                async_mode=True,
                enable_rewrite=True,
                enable_synonym_expansion=True,
                rerank_mode="llm",
                use_llm_rewrite=True,
                use_vector=has_vectors,
            )
        )
    return specs


async def run_benchmark(
    *,
    dataset_path: str | Path | None = None,
    kb_db_path: str | Path | None = None,
    with_llm: bool = False,
    top_k: int = 5,
    fast_provider: Any | None = None,
) -> dict[str, Any]:
    dataset = load_golden_dataset(dataset_path)
    cases = dataset["cases"]
    stats = kb_store.get_stats(kb_db_path)
    has_vectors = bool(stats.get("embedded_chunks", 0) > 0)

    specs = build_default_specs(with_llm=with_llm, has_vectors=has_vectors)
    rows: list[dict[str, Any]] = []
    for spec in specs:
        res = await evaluate_config(
            spec,
            cases,
            db_path=kb_db_path,
            top_k=top_k,
            fast_provider=fast_provider,
        )
        rows.append(res)

    return {
        "dataset_version": str(dataset.get("version") or "v1"),
        "kb_docs": stats["docs_count"],
        "kb_chunks": stats["chunks_count"],
        "kb_embedded_chunks": stats["embedded_chunks"],
        "with_llm": with_llm,
        "top_k": top_k,
        "configs": [
            {"key": r["key"], "label": r["label"], "metrics": r["metrics"]}
            for r in rows
        ],
        "latest_records": rows[-1]["records"] if rows else [],
    }


def format_markdown_table(report: dict[str, Any]) -> str:
    lines = [
        f"### Study Copilot M2 评测对比（dataset={report['dataset_version']} · docs={report['kb_docs']} · chunks={report['kb_chunks']}）",
        "",
        "| 配置 | Recall@1 | Recall@3 | Recall@5 | MRR | 多轮 R@5 | 库外拒答率 | 误拒率 | 平均耗时 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cfg in report["configs"]:
        m = cfg["metrics"]
        mt = m.get("by_bucket", {}).get("multi_turn", {}).get("recall_at_5", 0.0)
        lines.append(
            f"| {cfg['label']} "
            f"| {m['recall_at_1']*100:.1f}% "
            f"| {m['recall_at_3']*100:.1f}% "
            f"| {m['recall_at_5']*100:.1f}% "
            f"| {m['mrr']:.4f} "
            f"| {mt*100:.1f}% "
            f"| {m['refusal_rate']*100:.1f}% "
            f"| {m['false_refusal_rate']*100:.1f}% "
            f"| {m['avg_ms']:.1f}ms |"
        )
    return "\n".join(lines)


def main() -> None:
    try:
        from ..config import get_settings

        s = get_settings()
        default_kb_db = s.study_kb_db_path
        default_user_db = s.db_path
    except Exception:
        default_kb_db = "data/study-kb.db"
        default_user_db = "data/ai-lab.db"

    ap = argparse.ArgumentParser(description="NoteLab Study Copilot M2 黄金评测集离线/在线基准测试")
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH), help="黄金评测集 JSON 路径")
    ap.add_argument("--kb-db", default=default_kb_db, help="study-kb.db 路径")
    ap.add_argument("--user-db", default=default_user_db, help="保存评测结果的 ai-lab.db 路径")
    ap.add_argument("--with-llm", action="store_true", help="附加运行 glm-4.7-flash 多轮改写 + Listwise 精排对比")
    ap.add_argument("--save", action="store_true", help="将评测对比结果写入 study_eval_runs 供前端展示")
    ap.add_argument("--show-misses", action="store_true", help="打印各配置未命中的题目便于分析")
    args = ap.parse_args()

    report = asyncio.run(
        run_benchmark(
            dataset_path=args.dataset,
            kb_db_path=args.kb_db,
            with_llm=args.with_llm,
        )
    )
    print(format_markdown_table(report))

    if args.show_misses:
        for cfg in report["configs"]:
            misses = cfg["metrics"].get("misses") or []
            bad_ood = cfg["metrics"].get("bad_ood") or []
            print(f"\n[{cfg['key']}] misses={len(misses)} bad_ood={len(bad_ood)}")
            for it in misses:
                print(f"  MISS {it['id']} ({it['bucket']}): {it['query']} -> {it['top3']} (grounded={it['grounded']})")
            for it in bad_ood:
                print(f"  BAD_OOD {it['id']}: {it['query']} -> {it['top3']}")

    if args.save:
        eid = store.save_eval_run(
            dataset_version=report["dataset_version"],
            config={
                "kb_docs": report["kb_docs"],
                "kb_chunks": report["kb_chunks"],
                "kb_embedded_chunks": report["kb_embedded_chunks"],
                "with_llm": report["with_llm"],
                "top_k": report["top_k"],
            },
            metrics={"configs": report["configs"]},
            details=report["latest_records"],
            db_path=args.user_db,
        )
        print(f"\n[study-eval] saved eval_run id={eid} -> {args.user_db}")


if __name__ == "__main__":
    main()
