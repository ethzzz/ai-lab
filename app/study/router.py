"""Study Copilot 路由：/api/study/*（状态与知识库/评测指标、M2 多轮 SSE 伴学问答、历史回放 CRUD）。

安全与配额约束：
- 全部业务端点强制走 `guard(req)` + `get_c_user(req)`，数据按 `uid` 严格隔离；
- 问答请求复用全站 `quota.reserve(uid)` / `quota.record_tokens(...)`；
- SSE 帧严格对齐 M0 蓝图协议：`run_started → step_status(rewrite/retrieve/rerank/generate) → retrieval → token → done / error`。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import quota
from ..config import get_settings
from ..llm.gateway import get_model_alias, get_model_provider
from ..security import get_c_user, guard
from . import kb_store, store
from .embeddings import EmbeddingClient
from .prompts import STARTER_PRESETS, build_rag_messages
from .retriever import retrieve_async

log = logging.getLogger("ai-lab.study")

router = APIRouter(prefix="/api/study", tags=["study"])

MAX_QUERY_LEN = 1200
MAX_HISTORY_ITEMS = 6
ALLOWED_RERANK_MODES = frozenset({"off", "heuristic", "llm", "api"})


def _sanitize_history(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw[-MAX_HISTORY_ITEMS:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        content = str(item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content[:500]})
    return out


def _compact_eval_summary(latest: dict[str, Any] | None) -> dict[str, Any] | None:
    if not latest:
        return None
    configs = (latest.get("metrics") or {}).get("configs") or []
    best = configs[-1] if configs else None
    return {
        "id": latest.get("id"),
        "dataset_version": latest.get("dataset_version", ""),
        "created_at": latest.get("created_at", ""),
        "configs_count": len(configs),
        "best_label": best.get("label", "") if best else "",
        "best_recall_at_5": (best.get("metrics") or {}).get("recall_at_5") if best else None,
        "best_mrr": (best.get("metrics") or {}).get("mrr") if best else None,
        "best_refusal_rate": (best.get("metrics") or {}).get("refusal_rate") if best else None,
    }


@router.get("/status")
async def study_status(req: Request):
    """返回知识库规模、当前检索/精排模式、可选分类、最新评测摘要与示范问题。"""
    denied = guard(req)
    if denied:
        return denied
    s = get_settings()
    stats = kb_store.get_stats()
    embed_ready = EmbeddingClient().is_enabled() and stats["embedded_chunks"] > 0
    latest_eval = store.get_latest_eval_run()
    return {
        "model": get_model_alias(),
        "fast_model": s.study_fast_model,
        "retrieval_mode": "hybrid" if embed_ready else "multi_rrf",
        "rerank_mode": s.study_rerank_mode,
        "embed_configured": EmbeddingClient().is_enabled(),
        "kb": stats,
        "eval_summary": _compact_eval_summary(latest_eval),
        "presets": STARTER_PRESETS,
    }


@router.get("/eval/latest")
async def study_eval_latest(req: Request):
    """返回最近一次 30 题黄金评测集的完整多配置对比结果（只读）。"""
    denied = guard(req)
    if denied:
        return denied
    latest = store.get_latest_eval_run()
    if not latest:
        return {"eval": None}
    return {
        "eval": {
            "id": latest["id"],
            "dataset_version": latest["dataset_version"],
            "config": latest["config"],
            "configs": (latest.get("metrics") or {}).get("configs") or [],
            "created_at": latest["created_at"],
        }
    }


@router.post("/runs")
async def run_study_qa(req: Request):
    """执行 M2 多路混合 RAG + 多轮改写 + 精排伴学问答，按标准化 SSE 协议流式推送。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要 C 端账号登录后使用"}, status_code=401)

    body = await req.json()
    query = str(body.get("query") or "").strip()
    if not query:
        return JSONResponse({"error": "请输入你想学习或排查的技术问题"}, status_code=400)
    if len(query) > MAX_QUERY_LEN:
        return JSONResponse({"error": f"问题过长（最多 {MAX_QUERY_LEN} 字）"}, status_code=400)

    category = str(body.get("category") or "all").strip() or "all"
    try:
        top_k = max(1, min(int(body.get("top_k") or 5), 8))
    except (TypeError, ValueError):
        top_k = 5

    history = _sanitize_history(body.get("history"))
    req_rerank = str(body.get("rerank_mode") or "").strip().lower()
    rerank_override = req_rerank if req_rerank in ALLOWED_RERANK_MODES else None

    kb_stats = kb_store.get_stats()
    if kb_stats["docs_count"] == 0:
        return JSONResponse(
            {"error": "博客知识库尚未构建索引，请先在服务端执行 python -m app.study.ingest"},
            status_code=503,
        )

    try:
        quota.reserve(uid)
    except quota.QuotaExceeded as e:
        return JSONResponse({"error": str(e)}, status_code=429)

    run_uuid = uuid.uuid4().hex[:12]
    model_alias = get_model_alias()
    provider = get_model_provider()

    async def event_stream():
        t_start = time.perf_counter()
        ttft_ms = 0
        answer = ""
        usage: dict[str, Any] = {}
        steps: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        retrieval_mode = "bm25"
        rerank_mode_used = rerank_override or get_settings().study_rerank_mode
        rewritten_query = query
        grounded = False
        prompt_text = query

        def sse(payload: dict[str, Any]) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        try:
            yield sse({"type": "run_started", "run_id": run_uuid, "model": model_alias})

            # 1) 多轮改写 + 多路 RRF 检索 + 精排
            init_label = (
                "正在结合上文改写指代并检索 NoteLab 博客知识库…"
                if history
                else "正在多路检索 NoteLab 博客知识库…"
            )
            yield sse({"type": "step_status", "stage": "retrieve", "label": init_label})

            ret = await retrieve_async(
                query,
                category=category,
                top_k=top_k,
                history=history,
                use_llm_rewrite=True,
                enable_synonym_expansion=True,
                rerank_mode=rerank_override,
            )
            retrieval_mode = ret.mode
            rerank_mode_used = ret.rerank_mode
            rewritten_query = ret.rewritten_query or query
            grounded = ret.grounded
            citations = [h.to_public_dict() for h in ret.hits]

            # 若发生多轮指代补全或技术同义词扩展，向前端推送透明的 rewrite 步骤
            if ret.rewrite_reason == "ood_guard":
                step_rw = {
                    "stage": "rewrite",
                    "label": "意图预检：识别为非技术/实时生活类问题，触发库外拒答保护",
                    "ms": ret.rewrite_ms,
                }
                steps.append(step_rw)
                yield sse({"type": "step_status", **step_rw})
            elif rewritten_query.strip() != query.strip() or ret.expanded_queries:
                via = "快模型指代补全" if ret.rewrite_used_llm else (
                    "多轮规则补全" if ret.rewrite_reason == "rule_coref" else "技术同义词多路扩展"
                )
                extra_suffix = f"（+{len(ret.expanded_queries)} 路扩展 RRF）" if ret.expanded_queries else ""
                preview = rewritten_query if rewritten_query.strip() != query.strip() else query
                if len(preview) > 64:
                    preview = preview[:64].rstrip() + "…"
                step_rw = {
                    "stage": "rewrite",
                    "label": f"{via} →「{preview}」{extra_suffix}",
                    "ms": ret.rewrite_ms,
                }
                steps.append(step_rw)
                yield sse({"type": "step_status", **step_rw})

            retrieve_label = (
                f"命中 {len(ret.hits)} 段原文（{ret.mode.upper()} · 词覆盖 {int(ret.best_coverage * 100)}%）"
                if ret.grounded
                else f"未命中高相关资料（最高词覆盖 {int(ret.best_coverage * 100)}%，将触发边界拒答）"
            )
            step_ret = {
                "stage": "retrieve",
                "label": retrieve_label,
                "ms": max(0, ret.retrieval_ms - ret.rewrite_ms - ret.rerank_ms),
                "mode": ret.mode,
                "grounded": ret.grounded,
                "hits_count": len(ret.hits),
            }
            steps.append(step_ret)
            yield sse({"type": "step_status", **step_ret})

            if ret.hits:
                rr_via = (
                    f"LLM Listwise 精排（最高相关 {ret.top_relevance:.1f}/10）"
                    if ret.rerank_used_llm and ret.top_relevance is not None
                    else ("多特征确定性精排（标题/章节/标识符加权）" if ret.rerank_mode == "heuristic" else f"精排模式：{ret.rerank_mode}")
                )
                step_rr = {
                    "stage": "rerank",
                    "label": rr_via,
                    "ms": ret.rerank_ms,
                    "mode": ret.rerank_mode,
                }
                steps.append(step_rr)
                yield sse({"type": "step_status", **step_rr})

            yield sse(
                {
                    "type": "retrieval",
                    "mode": ret.mode,
                    "rerank_mode": ret.rerank_mode,
                    "rewritten_query": rewritten_query,
                    "grounded": ret.grounded,
                    "ms": ret.retrieval_ms,
                    "hits": citations,
                }
            )

            # 2) 无高相关证据时直接确定性拒答（0 主模型幻觉风险，极速响应）
            if not ret.grounded:
                refusal = (
                    "当前 **NoteLab 博客知识库** 中未检索到与该问题直接相关的技术文章，无法基于原文作答。\n\n"
                    "- 如果你在排查特定技术问题，建议补充更明确的技术关键词（如 `Java 21 虚拟线程`、`pgvector`、`LangGraph`、`Redis 分布式锁`）；\n"
                    "- 或者在上方将「知识领域」切回 **全部路线** 后重试。"
                )
                answer = refusal
                ttft_ms = int((time.perf_counter() - t_start) * 1000)
                yield sse({"type": "token", "delta": refusal})
                total_ms = int((time.perf_counter() - t_start) * 1000)
                step_refuse = {
                    "stage": "generate",
                    "label": "触发低置信度拒答保护（未调用主模型编造）",
                    "ms": 0,
                }
                steps.append(step_refuse)
                yield sse({"type": "step_status", **step_refuse})
                rid = store.create_run(
                    uid=uid,
                    query=query,
                    category=category,
                    retrieval_mode=retrieval_mode,
                    grounded=False,
                    steps=steps,
                    citations=citations,
                    answer=answer,
                    status="completed",
                    ttft_ms=ttft_ms,
                    total_ms=total_ms,
                    usage={},
                    model=model_alias,
                )
                yield sse(
                    {
                        "type": "done",
                        "id": rid,
                        "run_id": run_uuid,
                        "grounded": False,
                        "retrieval_mode": retrieval_mode,
                        "rerank_mode": rerank_mode_used,
                        "rewritten_query": rewritten_query,
                        "ttft_ms": ttft_ms,
                        "total_ms": total_ms,
                        "usage": {},
                    }
                )
                yield "data: [DONE]\n\n"
                return

            # 3) 装配 KV Cache 友好提示词（含精简多轮上下文）并流式生成带引用答复
            yield sse({"type": "step_status", "stage": "generate", "label": "正在基于精排父块原文生成带引用讲解…"})
            messages = build_rag_messages(
                query,
                ret.hits,
                grounded=True,
                history=history,
                rewritten_query=rewritten_query,
            )
            prompt_text = "\n".join(m["content"] for m in messages)

            t_gen = time.perf_counter()
            async for delta in provider.chat_stream(messages, usage, enable_thinking=False):
                if not ttft_ms and delta:
                    ttft_ms = int((time.perf_counter() - t_start) * 1000)
                answer += delta
                yield sse({"type": "token", "delta": delta})

            gen_ms = int((time.perf_counter() - t_gen) * 1000)
            total_ms = int((time.perf_counter() - t_start) * 1000)
            if not ttft_ms:
                ttft_ms = total_ms

            step_gen = {
                "stage": "generate",
                "label": f"完成讲解生成（首字 {ttft_ms}ms · 总计 {gen_ms}ms）",
                "ms": gen_ms,
            }
            steps.append(step_gen)
            yield sse({"type": "step_status", **step_gen})

            rid = store.create_run(
                uid=uid,
                query=query,
                category=category,
                retrieval_mode=retrieval_mode,
                grounded=True,
                steps=steps,
                citations=citations,
                answer=answer,
                status="completed",
                ttft_ms=ttft_ms,
                total_ms=total_ms,
                usage=usage,
                model=model_alias,
            )
            yield sse(
                {
                    "type": "done",
                    "id": rid,
                    "run_id": run_uuid,
                    "grounded": True,
                    "retrieval_mode": retrieval_mode,
                    "rerank_mode": rerank_mode_used,
                    "rewritten_query": rewritten_query,
                    "ttft_ms": ttft_ms,
                    "total_ms": total_ms,
                    "usage": usage,
                }
            )
            yield "data: [DONE]\n\n"
        except Exception as e:
            log.warning("Study QA 流式执行失败：%s", e)
            total_ms = int((time.perf_counter() - t_start) * 1000)
            if answer or citations:
                try:
                    store.create_run(
                        uid=uid,
                        query=query,
                        category=category,
                        retrieval_mode=retrieval_mode,
                        grounded=grounded,
                        steps=steps,
                        citations=citations,
                        answer=answer,
                        status="error",
                        ttft_ms=ttft_ms,
                        total_ms=total_ms,
                        usage=usage,
                        model=model_alias,
                    )
                except Exception:
                    pass
            yield sse({"type": "error", "code": "STREAM_ERROR", "message": str(e), "retryable": True})
        finally:
            if grounded:
                try:
                    quota.record_tokens(uid, usage, prompt_text, answer)
                except Exception as e:
                    log.warning("记录 Study AI 用量失败：%s", e)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/history")
async def history_list(req: Request):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    return {"items": store.list_runs(uid)}


@router.get("/history/{rid}")
async def history_detail(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    detail = store.get_run(rid, uid)
    if detail is None:
        return JSONResponse({"error": "记录不存在"}, status_code=404)
    return detail


@router.delete("/history/{rid}")
async def history_delete(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    if not store.delete_run(rid, uid):
        return JSONResponse({"error": "记录不存在"}, status_code=404)
    return {"ok": True}
