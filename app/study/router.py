"""Study Copilot 路由：/api/study/*（M1–M3 完整链路：多路混合 RAG + LangGraph 工具图 + HITL 断点续跑）。

安全与配额约束：
- 全部业务端点强制走 `guard(req)` + `get_c_user(req)`，数据按 `uid` 严格隔离；
- 发起新问答经 `quota.reserve(uid)` 预占 1 次请求额度；HITL 审批恢复（`/resume`）不重复扣请求次数；
- 写工具审批恢复强制经过「乐观锁 CAS（version）+ 幂等执行表（idempotency_key）」双重防线。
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
from .context_manager import (
    DEFAULT_CONTEXT_BUDGET_TOKENS,
    enrich_query_with_chapter,
    sanitize_chapter_context,
)
from .diagnostics import build_user_diagnostics
from .embeddings import EmbeddingClient
from .eval_trajectory import run_m6_full_eval
from .graph import resume_study_agent_graph, run_study_agent_graph, should_use_agent_graph
from .guardrails import inspect_input_guardrails, neutralize_external_text, validate_and_clean_citations
from .memory_engine import apply_memory_operations, recall_memories, schedule_memory_extraction
from .prompts import STARTER_PRESETS, build_rag_messages_with_stats
from .retriever import retrieve_async
from .rewriter import is_non_tech_ood
from .tools import ToolRuntimeContext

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


def _sse_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/status")
async def study_status(req: Request):
    """返回知识库规模、当前检索/精排模式、LangGraph 与 M4 记忆能力标记、最新评测摘要与示范问题。"""
    denied = guard(req)
    if denied:
        return denied
    s = get_settings()
    uid = get_c_user(req)
    stats = kb_store.get_stats()
    embed_ready = EmbeddingClient().is_enabled() and stats["embedded_chunks"] > 0
    latest_eval = store.get_latest_eval_run()
    memories_summary = store.count_memories(uid) if uid else {"active": 0, "superseded": 0}
    return {
        "model": get_model_alias(),
        "fast_model": s.study_fast_model,
        "retrieval_mode": "hybrid" if embed_ready else "multi_rrf",
        "rerank_mode": s.study_rerank_mode,
        "agent_enabled": True,
        "memory_enabled": True,
        "diagnostics_enabled": True,
        "guardrails_enabled": True,
        "context_budget_tokens": DEFAULT_CONTEXT_BUDGET_TOKENS,
        "memories_summary": memories_summary,
        "embed_configured": EmbeddingClient().is_enabled(),
        "kb": stats,
        "eval_summary": _compact_eval_summary(latest_eval),
        "presets": STARTER_PRESETS,
    }


@router.get("/memories")
async def study_memories_list(req: Request, include_history: bool = False):
    """查询当前登录用户的学习者长期记忆（默认仅活跃记忆，可传 include_history=1 查看已覆盖历史）。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后查看长期记忆"}, status_code=401)
    return {
        "items": store.list_memories(uid, include_superseded=include_history, limit=120),
        "counts": store.count_memories(uid),
    }


@router.post("/memories")
async def study_memories_create(req: Request):
    """手动新增或更新一条学习者长期记忆（自动走同主题冲突软覆盖合并逻辑）。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后维护长期记忆"}, status_code=401)
    body = await req.json()
    content = str(body.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "记忆内容不能为空"}, status_code=400)
    if len(content) > 400:
        return JSONResponse({"error": "记忆内容过长（最多 400 字）"}, status_code=400)
    cat = str(body.get("category") or "preference").strip().lower()
    if cat not in store.VALID_MEMORY_CATEGORIES:
        return JSONResponse({"error": "category 必须为 weak_point / mastered / preference / goal"}, status_code=400)
    topic = str(body.get("topic") or "").strip()[:80]
    importance = body.get("importance", 4)
    summary = apply_memory_operations(
        uid,
        [
            {
                "op": "ADD",
                "category": cat,
                "topic": topic,
                "content": content,
                "importance": importance,
            }
        ],
        source_run_id="manual",
    )
    return {
        "ok": True,
        "summary": summary,
        "items": store.list_memories(uid, include_superseded=False, limit=120),
        "counts": store.count_memories(uid),
    }


@router.delete("/memories/{memory_id}")
async def study_memories_delete(req: Request, memory_id: str):
    """一键软遗忘单条活跃长期记忆（严格校验 uid 归属，保留审计轨迹）。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后管理长期记忆"}, status_code=401)
    ok = store.supersede_memory(memory_id, uid, superseded_by="user_forgot")
    if not ok:
        return JSONResponse({"error": "该长期记忆不存在、已遗忘或无权操作"}, status_code=404)
    return {
        "ok": True,
        "memory_id": memory_id,
        "counts": store.count_memories(uid),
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


@router.get("/diagnostics")
async def study_diagnostics(req: Request, limit: int = 25):
    """M6 只读诊断、Trace 成本与红蓝安全看板数据接口（严格按当前 uid 隔离）。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后查看诊断与成本看板"}, status_code=401)
    safe_limit = max(1, min(int(limit or 25), 60))
    quota_snap = quota.status(uid)
    diag = build_user_diagnostics(uid, limit=safe_limit, quota_snapshot=quota_snap)
    if diag.get("m6_eval") is None:
        live_m6 = run_m6_full_eval(save=False)
        diag["m6_eval"] = {
            "id": 0,
            "dataset_version": live_m6["dataset_version"],
            "created_at": "实时自检",
            "trajectory": live_m6["trajectory"],
            "redteam": live_m6["redteam"],
        }
    return diag


@router.post("/runs")
async def run_study_qa(req: Request):
    """执行伴学问答：普通技术答疑走极速流式 RAG，工具/进度/测验/闪卡意图自动走 LangGraph + HITL 状态图。"""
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

    # M6 入口安全护栏初筛：拦截超长载荷、提示词套取与跨租户 uid 伪造（0 Token 消耗）
    guard_res = inspect_input_guardrails(query, max_query_len=MAX_QUERY_LEN, body=body)
    if not guard_res.allowed and guard_res.blocked_reason == "oversize_query":
        return JSONResponse({"error": guard_res.message}, status_code=400)

    category = str(body.get("category") or "all").strip() or "all"
    try:
        top_k = max(1, min(int(body.get("top_k") or 5), 8))
    except (TypeError, ValueError):
        top_k = 5

    history = _sanitize_history(body.get("history"))
    chapter_context = sanitize_chapter_context(body.get("chapter_context"))
    chapter_guard_flags: list[str] = []
    if chapter_context.get("excerpt"):
        safe_excerpt, chapter_guard_flags = neutralize_external_text(chapter_context["excerpt"])
        chapter_context["excerpt"] = safe_excerpt
        if chapter_guard_flags:
            log.warning("M6 章节上下文触发外部注入中和 uid=%s flags=%s", uid, chapter_guard_flags)
    req_rerank = str(body.get("rerank_mode") or "").strip().lower()
    rerank_override = req_rerank if req_rerank in ALLOWED_RERANK_MODES else None
    force_agent = bool(body.get("agent_mode") is True)
    use_agent_graph = should_use_agent_graph(query, force_agent=force_agent)
    cookie_header = req.headers.get("cookie") or ""

    # M5 多会话归属解析：若传入有效 session_id 则复用并刷新活跃时间，否则自动新建伴学会话
    req_session_id = 0
    try:
        req_session_id = int(body.get("session_id") or 0)
    except (TypeError, ValueError):
        req_session_id = 0

    if not guard_res.allowed:
        run_uuid = uuid.uuid4().hex[:12]
        model_alias = get_model_alias()

        async def _stream_guardrail_block():
            t0 = time.perf_counter()
            sess_id = req_session_id if (req_session_id > 0 and store.get_session(req_session_id, uid)) else int(
                store.create_session(uid=uid, title=f"🛡️ 安全拦截：{query[:36]}", category=category)["id"]
            )
            yield _sse_frame(
                {"type": "run_started", "run_id": run_uuid, "session_id": sess_id, "model": model_alias, "mode": "guardrail"}
            )
            step_g = {
                "stage": "guardrail",
                "label": f"M6 安全护栏拦截（{guard_res.blocked_reason}，0 Token 消耗）",
                "ms": 0,
            }
            yield _sse_frame({"type": "step_status", **step_g})
            yield _sse_frame({"type": "token", "delta": guard_res.message})
            elapsed = int((time.perf_counter() - t0) * 1000)
            ctx_stats = {"guardrail_reason": guard_res.blocked_reason, "guardrail_code": guard_res.code}
            rid = store.create_run(
                uid=uid,
                run_uuid=run_uuid,
                session_id=sess_id,
                query=query,
                category=category,
                retrieval_mode="guardrail",
                grounded=False,
                steps=[step_g],
                citations=[],
                answer=guard_res.message,
                status="blocked",
                ttft_ms=elapsed,
                total_ms=elapsed,
                usage={},
                context_stats=ctx_stats,
                model=model_alias,
            )
            yield _sse_frame(
                {
                    "type": "done",
                    "id": rid,
                    "run_id": run_uuid,
                    "session_id": sess_id,
                    "status": "blocked",
                    "grounded": False,
                    "retrieval_mode": "guardrail",
                    "ttft_ms": elapsed,
                    "total_ms": elapsed,
                    "usage": {},
                    "context_stats": ctx_stats,
                }
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _stream_guardrail_block(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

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

    session_id = 0
    if req_session_id > 0 and store.get_session(req_session_id, uid) is not None:
        session_id = req_session_id
        store.touch_session(
            session_id,
            uid,
            category=category,
            chapter_context=chapter_context or None,
        )
    else:
        ch_title = chapter_context.get("chapter_title", "")
        sess_title = f"📖 {ch_title[:40]}" if ch_title else query[:56]
        sess = store.create_session(
            uid=uid,
            title=sess_title,
            category=category,
            chapter_context=chapter_context,
        )
        session_id = int(sess["id"])

    run_uuid = uuid.uuid4().hex[:12]
    model_alias = get_model_alias()
    provider = get_model_provider()

    if use_agent_graph:
        return StreamingResponse(
            _stream_agent_graph_run(
                run_uuid=run_uuid,
                session_id=session_id,
                uid=uid,
                cookie=cookie_header,
                query=query,
                category=category,
                rerank_mode=rerank_override or get_settings().study_rerank_mode,
                history=history,
                chapter_context=chapter_context,
                force_agent=force_agent,
                model_alias=model_alias,
                provider=provider,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return StreamingResponse(
        _stream_fast_rag_run(
            run_uuid=run_uuid,
            session_id=session_id,
            uid=uid,
            query=query,
            category=category,
            top_k=top_k,
            history=history,
            chapter_context=chapter_context,
            rerank_override=rerank_override,
            model_alias=model_alias,
            provider=provider,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _stream_agent_graph_run(
    *,
    run_uuid: str,
    session_id: int,
    uid: str,
    cookie: str,
    query: str,
    category: str,
    rerank_mode: str,
    history: list[dict[str, str]],
    chapter_context: dict[str, str],
    force_agent: bool,
    model_alias: str,
    provider: Any,
):
    t_start = time.perf_counter()
    usage: dict[str, Any] = {}
    answer = ""
    prompt_text = query

    try:
        yield _sse_frame(
            {"type": "run_started", "run_id": run_uuid, "session_id": session_id, "model": model_alias, "mode": "agent"}
        )
        yield _sse_frame(
            {
                "type": "step_status",
                "stage": "agent",
                "label": "正在运行 LangGraph 伴学 Agent（检索 + 工具调用 + 安全门禁）…",
            }
        )

        ctx = ToolRuntimeContext(
            uid=uid,
            cookie=cookie,
            category=category,
            rerank_mode=rerank_mode,
        )
        out = await run_study_agent_graph(
            run_uuid=run_uuid,
            uid=uid,
            query=query,
            category=category,
            rerank_mode=rerank_mode,
            history=history,
            chapter_context=chapter_context,
            force_agent=force_agent,
            ctx=ctx,
            provider=provider,
        )
        state = out["state"]
        thread_id = out["thread_id"]
        status = out["status"]
        steps = list(state.get("steps") or [])
        citations = list(state.get("citations") or [])
        tool_calls = list(state.get("tool_calls_log") or [])
        quizzes = list(state.get("quizzes") or [])
        usage = dict(state.get("usage") or {})
        cached_tokens = int(usage.get("cached_tokens") or 0)
        context_stats = dict(state.get("context_stats") or {})
        retrieval_mode = str(state.get("retrieval_mode") or "multi_rrf")
        rerank_used = str(state.get("rerank_mode_used") or rerank_mode)
        rewritten_query = str(state.get("rewritten_query") or query)
        grounded = bool(state.get("grounded", True))

        for st in steps:
            yield _sse_frame({"type": "step_status", **st})

        yield _sse_frame(
            {
                "type": "retrieval",
                "mode": retrieval_mode,
                "rerank_mode": rerank_used,
                "rewritten_query": rewritten_query,
                "grounded": grounded,
                "ms": int((time.perf_counter() - t_start) * 1000),
                "hits": citations,
            }
        )

        for tc in tool_calls:
            yield _sse_frame(
                {
                    "type": "tool_call",
                    "call_id": tc["call_id"],
                    "name": tc["name"],
                    "risk": tc.get("risk", "READ_ONLY"),
                    "args": tc.get("args") or {},
                }
            )
            yield _sse_frame(
                {
                    "type": "tool_result",
                    "call_id": tc["call_id"],
                    "name": tc["name"],
                    "ok": bool(tc.get("ok")),
                    "summary": tc.get("summary") or "",
                    "ms": int(tc.get("ms") or 0),
                    "result": tc.get("result"),
                }
            )

        if quizzes:
            yield _sse_frame({"type": "quiz_cards", "quizzes": quizzes})

        total_ms = int((time.perf_counter() - t_start) * 1000)

        if status == "waiting_approval":
            pending = dict(out["pending_approval"] or {})
            pending["run_id"] = run_uuid
            pending["version"] = 1
            answer = (
                f"已为你提炼好 **{len(pending.get('items') or [])} 张 NoteLab 速查卡草案**，当前状态已通过 LangGraph Checkpoint 落盘挂起。\n\n"
                "请在下方审批卡片中检查、勾选或直接修改标题/问答/标签，确认后系统将按 **LWW + 墓碑规则** 安全合并写入你的速查卡库（绝不覆盖已有摘录、闪卡、片段与习惯）。"
            )
            steps.append(
                {
                    "stage": "approval",
                    "label": f"触发 HITL 挂起审批（待确认 {len(pending.get('items') or [])} 张速查卡，Checkpoint 已落盘）",
                    "ms": 0,
                }
            )
            yield _sse_frame({"type": "step_status", **steps[-1]})
            yield _sse_frame({"type": "token", "delta": answer})
            yield _sse_frame({"type": "approval_required", **pending})

            rid = store.create_run(
                uid=uid,
                run_uuid=run_uuid,
                thread_id=thread_id,
                session_id=session_id,
                query=query,
                category=category,
                retrieval_mode=retrieval_mode,
                grounded=grounded,
                steps=steps,
                citations=citations,
                tool_calls=tool_calls,
                quizzes=quizzes,
                pending_approval=pending,
                answer=answer,
                status="waiting_approval",
                ttft_ms=total_ms,
                total_ms=total_ms,
                usage=usage,
                context_stats=context_stats,
                model=model_alias,
            )
            yield _sse_frame(
                {
                    "type": "done",
                    "id": rid,
                    "run_id": run_uuid,
                    "session_id": session_id,
                    "status": "waiting_approval",
                    "grounded": grounded,
                    "retrieval_mode": retrieval_mode,
                    "rerank_mode": rerank_used,
                    "rewritten_query": rewritten_query,
                    "ttft_ms": total_ms,
                    "total_ms": total_ms,
                    "usage": usage,
                    "cached_tokens": cached_tokens,
                    "context_stats": context_stats,
                }
            )
            yield "data: [DONE]\n\n"
            return

        answer = str(state.get("answer") or "").strip()
        if not answer and quizzes:
            answer = f"已为你基于博客原文生成 **{len(quizzes)} 道随堂自测题**，可以直接在下方卡片作答并查看详细解析。"
        elif not answer:
            answer = "已完成工具检索与分析，如需进一步细化或生成速查卡请继续追问。"

        answer, citation_audit = validate_and_clean_citations(answer, len(citations))
        context_stats["citation_audit"] = citation_audit
        if citation_audit.get("invalid_refs_removed"):
            step_cite = {
                "stage": "guardrail",
                "label": f"输出引用校验：已清理越界角标 {citation_audit['invalid_refs_removed']}",
                "ms": 0,
            }
            steps.append(step_cite)
            yield _sse_frame({"type": "step_status", **step_cite})

        yield _sse_frame({"type": "token", "delta": answer})
        rid = store.create_run(
            uid=uid,
            run_uuid=run_uuid,
            thread_id=thread_id,
            session_id=session_id,
            query=query,
            category=category,
            retrieval_mode=retrieval_mode,
            grounded=grounded,
            steps=steps,
            citations=citations,
            tool_calls=tool_calls,
            quizzes=quizzes,
            answer=answer,
            status="completed",
            ttft_ms=total_ms,
            total_ms=total_ms,
            usage=usage,
            context_stats=context_stats,
            model=model_alias,
        )
        schedule_memory_extraction(
            uid=uid,
            query=query,
            answer=answer,
            category=category,
            source_run_id=run_uuid,
        )
        yield _sse_frame(
            {
                "type": "done",
                "id": rid,
                "run_id": run_uuid,
                "session_id": session_id,
                "status": "completed",
                "grounded": grounded,
                "retrieval_mode": retrieval_mode,
                "rerank_mode": rerank_used,
                "rewritten_query": rewritten_query,
                "ttft_ms": total_ms,
                "total_ms": total_ms,
                "usage": usage,
                "cached_tokens": cached_tokens,
                "context_stats": context_stats,
            }
        )
        yield "data: [DONE]\n\n"
    except Exception as e:
        log.warning("Study Agent 状态图执行失败：%s", e)
        yield _sse_frame({"type": "error", "code": "AGENT_GRAPH_ERROR", "message": str(e), "retryable": True})
    finally:
        if usage or answer:
            try:
                quota.record_tokens(uid, usage, prompt_text, answer)
            except Exception as e:
                log.warning("记录 Study Agent 用量失败：%s", e)


@router.post("/runs/{run_uuid}/resume")
async def resume_study_approval(req: Request, run_uuid: str):
    """HITL 人工审批恢复接口：乐观锁 CAS + 幂等表去重 + LangGraph Command(resume) 跨重启续跑（不重复扣请求次数）。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要 C 端账号登录后使用"}, status_code=401)

    body = await req.json()
    decision = str(body.get("decision") or "").strip().lower()
    if decision not in ("approve", "edit_and_approve", "reject"):
        return JSONResponse({"error": "decision 必须为 approve / edit_and_approve / reject"}, status_code=400)

    try:
        expected_version = int(body.get("version") or 1)
    except (TypeError, ValueError):
        expected_version = 1

    edited_cards = body.get("edited_cards")
    reason = str(body.get("reason") or "").strip()[:200]
    req_idem_key = str(body.get("idempotency_key") or "").strip()[:120]

    existing_run = store.get_run_by_uuid(run_uuid, uid)
    if existing_run is None:
        return JSONResponse({"error": "审批任务不存在或无权访问"}, status_code=404)

    # 乐观锁 CAS：确保同一审批单在并发连点下仅允许一次抢占成功
    claimed = store.claim_approval_resume(run_uuid, uid, expected_version)
    if claimed is None:
        return JSONResponse(
            {
                "error": "该审批单已被处理或存在并发冲突，请勿重复提交",
                "status": existing_run.get("status"),
                "version": existing_run.get("version"),
            },
            status_code=409,
        )

    cookie_header = req.headers.get("cookie") or ""
    model_alias = get_model_alias()
    provider = get_model_provider()

    async def resume_stream():
        t_start = time.perf_counter()
        try:
            yield _sse_frame(
                {
                    "type": "step_status",
                    "stage": "approval",
                    "label": "正在从 SQLite Checkpoint 恢复审批并执行安全合并写入…" if decision != "reject" else "正在记录驳回决定并结束挂起状态…",
                }
            )
            ctx = ToolRuntimeContext(
                uid=uid,
                cookie=cookie_header,
                category=claimed.get("category") or "all",
                rerank_mode=get_settings().study_rerank_mode,
            )
            resumed = await resume_study_agent_graph(
                thread_id=claimed["thread_id"],
                decision={
                    "decision": decision,
                    "edited_cards": edited_cards,
                    "reason": reason,
                    "idempotency_key": req_idem_key,
                },
                ctx=ctx,
                provider=provider,
            )
            state = resumed["state"]
            steps = list(state.get("steps") or claimed.get("steps") or [])
            tool_calls = list(state.get("tool_calls_log") or claimed.get("tool_calls") or [])
            answer = str(state.get("answer") or "").strip()
            usage = dict(state.get("usage") or claimed.get("usage") or {})
            total_ms = int(claimed.get("total_ms") or 0) + int((time.perf_counter() - t_start) * 1000)

            # 推送最新审批工具执行结果（含 written_items / tombstones 供浏览器同步 localStorage）
            if tool_calls:
                last_tc = tool_calls[-1]
                yield _sse_frame(
                    {
                        "type": "tool_result",
                        "call_id": last_tc.get("call_id", ""),
                        "name": last_tc.get("name", "propose_flashcards"),
                        "ok": bool(last_tc.get("ok")),
                        "rejected": bool(last_tc.get("rejected")),
                        "deduplicated": bool(last_tc.get("deduplicated")),
                        "summary": last_tc.get("summary") or "",
                        "ms": int(last_tc.get("ms") or 0),
                        "result": last_tc.get("result"),
                    }
                )
            if steps:
                yield _sse_frame({"type": "step_status", **steps[-1]})

            if answer:
                yield _sse_frame({"type": "token", "delta": "\n\n---\n\n" + answer})

            combined_answer = (claimed.get("answer") or "").strip()
            full_answer = f"{combined_answer}\n\n---\n\n{answer}".strip() if combined_answer and answer else (answer or combined_answer)

            store.finalize_resumed_run(
                run_uuid,
                uid,
                status="completed",
                steps=steps,
                tool_calls=tool_calls,
                answer=full_answer,
                total_ms=total_ms,
                usage=usage,
                pending_approval=None,
            )
            if decision != "reject":
                schedule_memory_extraction(
                    uid=uid,
                    query=str(claimed.get("query") or ""),
                    answer=full_answer,
                    category=str(claimed.get("category") or "all"),
                    source_run_id=run_uuid,
                )
            yield _sse_frame(
                {
                    "type": "done",
                    "id": claimed["id"],
                    "run_id": run_uuid,
                    "status": "completed",
                    "grounded": bool(claimed.get("grounded", True)),
                    "retrieval_mode": claimed.get("retrieval_mode") or "multi_rrf",
                    "ttft_ms": int(claimed.get("ttft_ms") or 0),
                    "total_ms": total_ms,
                    "usage": usage,
                    "cached_tokens": int(usage.get("cached_tokens") or 0),
                    "context_stats": dict(claimed.get("context_stats") or {}),
                }
            )
            yield "data: [DONE]\n\n"
        except Exception as e:
            log.warning("HITL 审批恢复执行失败：%s", e)
            # 异常时回退为 waiting_approval（保持递增后的新 version），避免审批单卡死在 resuming
            store.finalize_resumed_run(
                run_uuid,
                uid,
                status="waiting_approval",
                steps=list(claimed.get("steps") or []),
                tool_calls=list(claimed.get("tool_calls") or []),
                answer=str(claimed.get("answer") or ""),
                total_ms=int(claimed.get("total_ms") or 0),
                usage=dict(claimed.get("usage") or {}),
                pending_approval={**(claimed.get("pending_approval") or {}), "version": claimed["version"]},
            )
            yield _sse_frame({"type": "error", "code": "RESUME_ERROR", "message": str(e), "retryable": True})

    return StreamingResponse(
        resume_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _stream_fast_rag_run(
    *,
    run_uuid: str,
    session_id: int,
    uid: str,
    query: str,
    category: str,
    top_k: int,
    history: list[dict[str, str]],
    chapter_context: dict[str, str],
    rerank_override: str | None,
    model_alias: str,
    provider: Any,
):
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

    try:
        yield _sse_frame(
            {"type": "run_started", "run_id": run_uuid, "session_id": session_id, "model": model_alias, "mode": "rag"}
        )

        if chapter_context.get("chapter_title"):
            step_ch = {
                "stage": "chapter",
                "label": f"已联动学习中心章节：《{chapter_context['chapter_title']}》",
                "ms": 0,
            }
            steps.append(step_ch)
            yield _sse_frame({"type": "step_status", **step_ch})

        init_label = (
            "正在结合当前章节与上文检索 Haolo Space 知识库…"
            if chapter_context.get("chapter_title")
            else ("正在结合上文改写指代并检索知识库…" if history else "正在多路检索知识库…")
        )
        yield _sse_frame({"type": "step_status", "stage": "retrieve", "label": init_label})

        retrieval_query = enrich_query_with_chapter(query, chapter_context) if not is_non_tech_ood(query) else query
        ret = await retrieve_async(
            retrieval_query,
            category=category,
            top_k=top_k,
            history=history,
            use_llm_rewrite=True,
            enable_synonym_expansion=True,
            rerank_mode=rerank_override,
        )
        retrieval_mode = ret.mode
        rerank_mode_used = ret.rerank_mode
        rewritten_query = ret.rewritten_query or retrieval_query
        chapter_grounded = bool(chapter_context.get("excerpt") and ret.rewrite_reason != "ood_guard")
        grounded = bool(ret.grounded or chapter_grounded)
        citations = [h.to_public_dict() for h in ret.hits]

        if ret.rewrite_reason == "ood_guard":
            step_rw = {
                "stage": "rewrite",
                "label": "意图预检：识别为非技术/实时生活类问题，触发库外拒答保护",
                "ms": ret.rewrite_ms,
            }
            steps.append(step_rw)
            yield _sse_frame({"type": "step_status", **step_rw})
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
            yield _sse_frame({"type": "step_status", **step_rw})

        retrieve_label = (
            f"命中 {len(ret.hits)} 段原文（{ret.mode.upper()} · 词覆盖 {int(ret.best_coverage * 100)}%）"
            if ret.grounded
            else (
                "知识库未直接强命中，已以当前学习中心阅读章节作为主要原文依据"
                if chapter_grounded
                else f"未命中高相关资料（最高词覆盖 {int(ret.best_coverage * 100)}%，将触发边界拒答）"
            )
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
        yield _sse_frame({"type": "step_status", **step_ret})

        if ret.hits:
            rr_via = (
                f"LLM Listwise 精排（最高相关 {ret.top_relevance:.1f}/10）"
                if ret.rerank_used_llm and ret.top_relevance is not None
                else ("多特征确定性精排（标题/章节/标识符加权）" if ret.rerank_mode == "heuristic" else f"精排模式：{ret.rerank_mode}")
            )
            step_rr = {"stage": "rerank", "label": rr_via, "ms": ret.rerank_ms, "mode": ret.rerank_mode}
            steps.append(step_rr)
            yield _sse_frame({"type": "step_status", **step_rr})

        yield _sse_frame(
            {
                "type": "retrieval",
                "mode": ret.mode,
                "rerank_mode": ret.rerank_mode,
                "rewritten_query": rewritten_query,
                "grounded": grounded,
                "ms": ret.retrieval_ms,
                "hits": citations,
            }
        )

        if not grounded:
            refusal = (
                "当前 **Haolo Space 博客知识库** 中未检索到与该问题直接相关的技术文章，无法基于原文作答。\n\n"
                "- 如果你在排查特定技术问题，建议补充更明确的技术关键词（如 `Java 21 虚拟线程`、`pgvector`、`LangGraph`、`Redis 分布式锁`）；\n"
                "- 或者在上方将「知识领域」切回 **全部路线** 后重试。"
            )
            answer = refusal
            ttft_ms = int((time.perf_counter() - t_start) * 1000)
            yield _sse_frame({"type": "token", "delta": refusal})
            total_ms = int((time.perf_counter() - t_start) * 1000)
            step_refuse = {"stage": "generate", "label": "触发低置信度拒答保护（未调用主模型编造）", "ms": 0}
            steps.append(step_refuse)
            yield _sse_frame({"type": "step_status", **step_refuse})
            rid = store.create_run(
                uid=uid,
                run_uuid=run_uuid,
                session_id=session_id,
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
            yield _sse_frame(
                {
                    "type": "done",
                    "id": rid,
                    "run_id": run_uuid,
                    "session_id": session_id,
                    "status": "completed",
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

        # M4：按 uid 召回学习者长期记忆并尾部注入（保护 Layer 1 KV Cache 静态前缀）
        recalled_memories: list[dict[str, Any]] = []
        t_mem = time.perf_counter()
        try:
            recalled_memories = recall_memories(
                uid,
                rewritten_query or query,
                category=category,
                limit=6,
            )
        except Exception as exc:
            log.warning("快速 RAG 召回学习者长期记忆失败（已 fail-open 忽略）：%s", exc)
        mem_ms = int((time.perf_counter() - t_mem) * 1000)
        if recalled_memories:
            step_mem = {
                "stage": "memory",
                "label": f"已挂载 {len(recalled_memories)} 条学习者长期记忆（尾部注入，保护前缀缓存）",
                "ms": mem_ms,
            }
            steps.append(step_mem)
            yield _sse_frame({"type": "step_status", **step_mem})

        yield _sse_frame({"type": "step_status", "stage": "generate", "label": "正在基于精排父块原文生成带引用讲解…"})
        messages, ctx_stats = build_rag_messages_with_stats(
            query,
            ret.hits,
            grounded=True,
            history=history,
            rewritten_query=rewritten_query,
            memories=recalled_memories,
            chapter_context=chapter_context,
            category=category,
        )
        context_stats = ctx_stats.to_dict()
        if ctx_stats.compacted_blocks > 0:
            step_ctx = {
                "stage": "context",
                "label": f"上下文治理：压缩 {ctx_stats.compacted_blocks} 个历史原子块（{ctx_stats.tokens_before} → {ctx_stats.tokens_after} tok）",
                "ms": 0,
            }
            steps.append(step_ctx)
            yield _sse_frame({"type": "step_status", **step_ctx})
        prompt_text = "\n".join(str(m.get("content") or "") for m in messages)

        t_gen = time.perf_counter()
        async for delta in provider.chat_stream(messages, usage, enable_thinking=False):
            if not ttft_ms and delta:
                ttft_ms = int((time.perf_counter() - t_start) * 1000)
            answer += delta
            yield _sse_frame({"type": "token", "delta": delta})

        gen_ms = int((time.perf_counter() - t_gen) * 1000)
        total_ms = int((time.perf_counter() - t_start) * 1000)
        if not ttft_ms:
            ttft_ms = total_ms
        cached_tokens = int((usage or {}).get("cached_tokens") or 0)

        step_gen = {"stage": "generate", "label": f"完成讲解生成（首字 {ttft_ms}ms · 总计 {gen_ms}ms）", "ms": gen_ms}
        steps.append(step_gen)
        yield _sse_frame({"type": "step_status", **step_gen})

        cleaned_answer, citation_audit = validate_and_clean_citations(answer, len(citations))
        context_stats["citation_audit"] = citation_audit
        if citation_audit.get("invalid_refs_removed"):
            step_cite = {
                "stage": "guardrail",
                "label": f"输出引用校验：已标记并清理越界角标 {citation_audit['invalid_refs_removed']}",
                "ms": 0,
            }
            steps.append(step_cite)
            yield _sse_frame({"type": "step_status", **step_cite})

        rid = store.create_run(
            uid=uid,
            run_uuid=run_uuid,
            session_id=session_id,
            query=query,
            category=category,
            retrieval_mode=retrieval_mode,
            grounded=True,
            steps=steps,
            citations=citations,
            answer=cleaned_answer,
            status="completed",
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            usage=usage,
            context_stats=context_stats,
            model=model_alias,
        )
        schedule_memory_extraction(
            uid=uid,
            query=query,
            answer=answer,
            category=category,
            source_run_id=run_uuid,
        )
        yield _sse_frame(
            {
                "type": "done",
                "id": rid,
                "run_id": run_uuid,
                "session_id": session_id,
                "status": "completed",
                "grounded": True,
                "retrieval_mode": retrieval_mode,
                "rerank_mode": rerank_mode_used,
                "rewritten_query": rewritten_query,
                "ttft_ms": ttft_ms,
                "total_ms": total_ms,
                "usage": usage,
                "cached_tokens": cached_tokens,
                "context_stats": context_stats,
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
                    run_uuid=run_uuid,
                    session_id=session_id,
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
        yield _sse_frame({"type": "error", "code": "STREAM_ERROR", "message": str(e), "retryable": True})
    finally:
        if grounded:
            try:
                quota.record_tokens(uid, usage, prompt_text, answer)
            except Exception as e:
                log.warning("记录 Study AI 用量失败：%s", e)


# ================= M5 伴学多会话管理接口 =================

@router.get("/sessions")
async def study_sessions_list(req: Request):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后查看伴学会话"}, status_code=401)
    return {"items": store.list_sessions(uid)}


@router.get("/sessions/{session_id}")
async def study_session_detail(req: Request, session_id: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后查看伴学会话"}, status_code=401)
    detail = store.get_session_with_runs(session_id, uid)
    if detail is None:
        return JSONResponse({"error": "伴学会话不存在或无权访问"}, status_code=404)
    return detail


@router.delete("/sessions/{session_id}")
async def study_session_delete(req: Request, session_id: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后删除伴学会话"}, status_code=401)
    if not store.delete_session(session_id, uid):
        return JSONResponse({"error": "伴学会话不存在或无权访问"}, status_code=404)
    return {"ok": True}


@router.post("/sessions/batch-delete")
async def study_sessions_batch_delete(req: Request):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要账号登录后批量删除会话"}, status_code=401)
    body = await req.json()
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not ids:
        return JSONResponse({"error": "请提供待删除的会话 ID 列表"}, status_code=400)
    deleted = store.batch_delete_sessions(ids, uid)
    return {"ok": True, "deleted": deleted}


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
