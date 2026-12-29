"""Study Copilot 路由：/api/study/*（状态与知识库指标、标准化 SSE 伴学问答、历史回放 CRUD）。

安全与配额约束：
- 全部业务端点强制走 `guard(req)` + `get_c_user(req)`，数据按 `uid` 严格隔离；
- 问答请求复用全站 `quota.reserve(uid)` / `quota.record_tokens(...)`；
- SSE 帧严格对齐 M0 蓝图协议：`run_started → step_status → retrieval → token → done / error`。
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


@router.get("/status")
async def study_status(req: Request):
    """返回知识库规模、当前检索模式、可选分类与示范问题。"""
    denied = guard(req)
    if denied:
        return denied
    s = get_settings()
    stats = kb_store.get_stats()
    embed_ready = EmbeddingClient().is_enabled() and stats["embedded_chunks"] > 0
    return {
        "model": get_model_alias(),
        "fast_model": s.study_fast_model,
        "retrieval_mode": "hybrid" if embed_ready else "bm25",
        "embed_configured": EmbeddingClient().is_enabled(),
        "kb": stats,
        "presets": STARTER_PRESETS,
    }


@router.post("/runs")
async def run_study_qa(req: Request):
    """执行 M1 RAG 伴学问答，按标准化 SSE 协议流式推送检索证据与生成答案。"""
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

    # 先检查知识库是否已入库，避免白白消耗一次请求配额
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
        grounded = False
        prompt_text = query

        def sse(payload: dict[str, Any]) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        try:
            yield sse({"type": "run_started", "run_id": run_uuid, "model": model_alias})

            # 1) 知识库检索（BM25 / Hybrid）
            yield sse({"type": "step_status", "stage": "retrieve", "label": "正在检索 Haolo Space 博客知识库…"})
            ret = await retrieve_async(query, category=category, top_k=top_k)
            retrieval_mode = ret.mode
            grounded = ret.grounded
            citations = [h.to_public_dict() for h in ret.hits]

            retrieve_label = (
                f"命中 {len(ret.hits)} 段原文（{ret.mode.upper()} · 词覆盖 {int(ret.best_coverage * 100)}%）"
                if ret.grounded
                else f"未命中高相关资料（最高词覆盖 {int(ret.best_coverage * 100)}%，将触发边界拒答）"
            )
            step_ret = {
                "stage": "retrieve",
                "label": retrieve_label,
                "ms": ret.retrieval_ms,
                "mode": ret.mode,
                "grounded": ret.grounded,
                "hits_count": len(ret.hits),
            }
            steps.append(step_ret)
            yield sse({"type": "step_status", **step_ret})
            yield sse(
                {
                    "type": "retrieval",
                    "mode": ret.mode,
                    "grounded": ret.grounded,
                    "ms": ret.retrieval_ms,
                    "hits": citations,
                }
            )

            # 2) 无高相关证据时直接确定性拒答（0 LLM 幻觉风险，极速响应）
            if not ret.grounded:
                refusal = (
                    "当前 **Haolo Space 博客知识库** 中未检索到与该问题直接相关的技术文章，无法基于原文作答。\n\n"
                    "- 如果你在排查特定技术问题，建议补充更明确的技术关键词（如 `Java 21 虚拟线程`、`pgvector`、`LangGraph`、`Redis 分布式锁`）；\n"
                    "- 或者在上方将「知识领域」切回 **全部路线** 后重试。"
                )
                answer = refusal
                ttft_ms = int((time.perf_counter() - t_start) * 1000)
                yield sse({"type": "token", "delta": refusal})
                total_ms = int((time.perf_counter() - t_start) * 1000)
                step_refuse = {
                    "stage": "generate",
                    "label": "触发低置信度拒答保护（未调用模型编造）",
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
                        "ttft_ms": ttft_ms,
                        "total_ms": total_ms,
                        "usage": {},
                    }
                )
                yield "data: [DONE]\n\n"
                return

            # 3) 装配 KV Cache 友好提示词并流式生成带引用答复
            yield sse({"type": "step_status", "stage": "generate", "label": "正在基于原文片段生成带引用讲解…"})
            messages = build_rag_messages(query, ret.hits, grounded=True)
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
