"""M3 Study Copilot LangGraph 状态图引擎：Checkpoint 断点续跑、HITL 人工审批与硬熔断闸门。

显式状态图拓扑（严格对齐 M0 蓝图 §4.2 & §5 M3）：
    START → route → rewrite_and_retrieve → agent_reason
                                             ├─(只读工具)─► run_readonly_tools ─► agent_reason
                                             ├─(高危写工具)► approval_write_tool (interrupt) ─► finalize
                                             └─(直接完成/熔断)───────────────────────────────► finalize → END

关键工程纪律：
1. 严格把「只读工具执行节点」与「含 interrupt() 的高危写审批节点」拆开，保证 resume 重入节点时绝不重复执行只读工具；
2. Checkpoint 状态字典 100% 纯 JSON 可序列化，绝不把用户 Cookie、HTTP 客户端或模型连接存进 SQLite Checkpoint；
   Cookie 每次在运行时通过 `config["configurable"]["ctx"]` 注入，重启进程后依然安全续跑；
3. 三道硬熔断闸门：`MAX_AGENT_STEPS = 6`、单 Run Token 上限 `MAX_RUN_TOKENS = 28000`、工具调用指纹去重防死循环；
4. 写操作受双重保护：上层路由乐观锁 CAS（version）+ 节点内 `study_tool_executions` 幂等键原子争抢，并发连点绝不双写。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from . import store
from .context_manager import (
    canonical_tool_schemas,
    enrich_query_with_chapter,
    format_active_chapter_block,
    format_learner_memory_block,
    format_runtime_meta_tag,
    prepare_agent_messages,
    sanitize_chapter_context,
)
from .memory_engine import recall_memories
from .memory_sync import CorruptedCloudMemoryError, normalize_flashcard_drafts
from .notelab_client import NotelabAuthError, NotelabClient
from .prompts import STUDY_SYSTEM_PROMPT
from .retriever import RetrievalResult, retrieve_async
from .rewriter import is_non_tech_ood
from .tools import (
    TOOL_SCHEMAS,
    WRITE_CONFIRM_TOOLS,
    ToolRuntimeContext,
    exec_generate_quiz_card,
    exec_get_my_study_progress,
    exec_search_blog_kb,
    prepare_flashcard_proposal,
)

log = logging.getLogger("ai-lab.study.graph")

MAX_AGENT_STEPS = 6
MAX_RUN_TOKENS = 28_000
CANONICAL_TOOL_SCHEMAS = canonical_tool_schemas(TOOL_SCHEMAS)

_AGENT_INTENT_RE = re.compile(
    r"(学习进度|学到哪|进度|薄弱|下一步.{0,4}学|学习计划|复习计划|"
    r"随堂测验|出.{0,4}题|考考我|自测|测验卡|练习题|"
    r"闪卡|速查卡|记忆卡|生成.{0,4}卡片|存成.{0,4}卡|记下来复习|加入.{0,4}速查卡|写入.{0,4}闪卡)"
)

_AGENT_SYSTEM_PROMPT = (
    STUDY_SYSTEM_PROMPT
    + "\n\n【M3 伴学 Agent 工具使用规范】\n"
    "你可以自主调用工具辅助伴学：\n"
    "1. `search_blog_kb`：当前初始上下文不足或需要补充对比其他章节时检索博客原文；\n"
    "2. `get_my_study_progress`：用户问个人进度、薄弱环节或学习规划时，读取 NoteLab 学习中心真实进度；\n"
    "3. `generate_quiz_card`：用户要随堂自测/出题考考我时调用，直接生成交互式测验卡；\n"
    "4. `propose_flashcards`：仅在用户明确要求生成/保存闪卡或速查卡时调用，系统会暂停并把卡片草案交给用户编辑确认后才写入。\n"
    "【防失控约束】已有足够信息时立即给出清晰带 `[1]` 引用的最终答复，绝不重复调用相同参数的工具。"
)


class StudyAgentState(TypedDict, total=False):
    run_uuid: str
    uid: str
    query: str
    category: str
    rerank_mode: str
    history: list[dict[str, str]]
    chapter_context: dict[str, str]
    force_agent: bool
    intent: str  # "agent_tools" | "rag_qa"
    grounded: bool
    retrieval_mode: str
    rerank_mode_used: str
    rewritten_query: str
    best_coverage: float
    steps: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    parent_excerpts: list[dict[str, Any]]
    recalled_memories: list[dict[str, Any]]
    context_stats: dict[str, Any]
    messages: list[dict[str, Any]]
    pending_tool_calls: list[dict[str, Any]]
    tool_calls_log: list[dict[str, Any]]
    quizzes: list[dict[str, Any]]
    seen_fingerprints: list[str]
    step_count: int
    total_tokens: int
    usage: dict[str, int]
    answer: str
    status: str  # "running" | "waiting_approval" | "completed" | "failed"
    approval_outcome: dict[str, Any] | None


def should_use_agent_graph(query: str, *, force_agent: bool = False) -> bool:
    """路由判定：显式开启 Agent 模式或命中进度/测验/闪卡等工具意图时走 LangGraph 工具循环。"""
    if force_agent:
        return True
    q = (query or "").strip()
    if not q or is_non_tech_ood(q):
        return False
    return bool(_AGENT_INTENT_RE.search(q))


def _tool_fingerprint(name: str, args: dict[str, Any]) -> str:
    canonical = json.dumps({"n": name, "a": args}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _safe_parse_args(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _merge_usage(acc: dict[str, int], delta: dict[str, Any]) -> dict[str, int]:
    out = {
        "prompt_tokens": int(acc.get("prompt_tokens") or 0) + int(delta.get("prompt_tokens") or 0),
        "completion_tokens": int(acc.get("completion_tokens") or 0) + int(delta.get("completion_tokens") or 0),
        "total_tokens": int(acc.get("total_tokens") or 0) + int(delta.get("total_tokens") or 0),
        "cached_tokens": int(acc.get("cached_tokens") or 0) + int(delta.get("cached_tokens") or 0),
    }
    return out


@dataclass(frozen=True)
class _GraphRuntimeBundle:
    ctx: ToolRuntimeContext
    provider: Any
    user_db_path: str | None = None


_GRAPH_RUNTIME: contextvars.ContextVar[_GraphRuntimeBundle | None] = contextvars.ContextVar(
    "study_graph_runtime", default=None
)


def _get_runtime() -> tuple[ToolRuntimeContext, Any, str | None]:
    bundle = _GRAPH_RUNTIME.get()
    if bundle is None:
        raise RuntimeError("Study Agent 运行时上下文未初始化")
    return bundle.ctx, bundle.provider, bundle.user_db_path


async def _node_route(state: StudyAgentState) -> dict[str, Any]:
    q = state.get("query", "")
    intent = "agent_tools" if should_use_agent_graph(q, force_agent=bool(state.get("force_agent"))) else "rag_qa"
    return {
        "intent": intent,
        "status": "running",
        "step_count": int(state.get("step_count") or 0),
        "total_tokens": int(state.get("total_tokens") or 0),
        "usage": dict(state.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0}),
        "recalled_memories": list(state.get("recalled_memories") or []),
        "context_stats": dict(state.get("context_stats") or {}),
        "steps": list(state.get("steps") or []),
        "citations": list(state.get("citations") or []),
        "tool_calls_log": list(state.get("tool_calls_log") or []),
        "quizzes": list(state.get("quizzes") or []),
        "seen_fingerprints": list(state.get("seen_fingerprints") or []),
    }


async def _node_rewrite_and_retrieve(state: StudyAgentState) -> dict[str, Any]:
    ctx, _, user_db_path = _get_runtime()
    query = state["query"]
    history = state.get("history") or []
    cat_scope = state.get("category") or ctx.category
    chapter_ctx = sanitize_chapter_context(state.get("chapter_context"))
    retrieval_query = enrich_query_with_chapter(query, chapter_ctx) if not is_non_tech_ood(query) else query
    ret: RetrievalResult = await retrieve_async(
        retrieval_query,
        category=cat_scope,
        top_k=5,
        history=history,
        use_llm_rewrite=True,
        enable_synonym_expansion=True,
        rerank_mode=state.get("rerank_mode") or ctx.rerank_mode,
        fast_provider=ctx.fast_provider,
        db_path=ctx.kb_db_path,
    )

    # M4：按当前 uid 召回活跃长期记忆（fail-open，不阻塞问答主链路）
    recalled_memories: list[dict[str, Any]] = []
    t_mem = time.perf_counter()
    try:
        recalled_memories = recall_memories(
            state["uid"],
            ret.rewritten_query or retrieval_query,
            category=cat_scope,
            limit=6,
            db_path=user_db_path,
        )
    except Exception as exc:
        log.warning("Agent 召回学习者长期记忆失败（已 fail-open 忽略）：%s", exc)
    mem_ms = int((time.perf_counter() - t_mem) * 1000)

    steps = list(state.get("steps") or [])
    if chapter_ctx.get("chapter_title"):
        steps.append(
            {
                "stage": "chapter",
                "label": f"已联动学习中心章节：《{chapter_ctx['chapter_title']}》",
                "ms": 0,
            }
        )
    if recalled_memories:
        steps.append(
            {
                "stage": "memory",
                "label": f"已挂载 {len(recalled_memories)} 条学习者长期记忆（尾部注入，保护前缀缓存）",
                "ms": mem_ms,
            }
        )
    if ret.rewrite_reason == "ood_guard":
        steps.append(
            {
                "stage": "rewrite",
                "label": "意图预检：识别为非技术/实时生活类问题，触发库外拒答保护",
                "ms": ret.rewrite_ms,
            }
        )
    elif (ret.rewritten_query or query).strip() != query.strip() or ret.expanded_queries:
        via = "快模型指代补全" if ret.rewrite_used_llm else (
            "多轮规则补全" if ret.rewrite_reason == "rule_coref" else "技术同义词多路扩展"
        )
        preview = (ret.rewritten_query or query)[:64]
        steps.append({"stage": "rewrite", "label": f"{via} →「{preview}」", "ms": ret.rewrite_ms})

    hits_dicts = [h.to_public_dict() for h in ret.hits]
    excerpts = [
        {
            "ref": h.ref,
            "title": h.title,
            "category": h.category,
            "heading_path": h.heading_path,
            "url": h.full_url(),
            "content": h.parent_content[:1200],
        }
        for h in ret.hits
    ]
    steps.append(
        {
            "stage": "retrieve",
            "label": (
                f"命中 {len(ret.hits)} 段原文（{ret.mode.upper()} · 词覆盖 {int(ret.best_coverage * 100)}%）"
                if ret.grounded
                else f"初始知识库未强命中（词覆盖 {int(ret.best_coverage * 100)}%，将视工具意图决定）"
            ),
            "ms": max(0, ret.retrieval_ms - ret.rewrite_ms - ret.rerank_ms),
            "mode": ret.mode,
            "grounded": ret.grounded,
            "hits_count": len(ret.hits),
        }
    )

    # 构造带初始检索证据与尾部动态记忆的 Agent 消息起点（Layer 1 System 100% 静态）
    messages: list[dict[str, Any]] = [{"role": "system", "content": _AGENT_SYSTEM_PROMPT}]
    for h in history[-4:]:
        role = str(h.get("role") or "")
        content = str(h.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:360]})

    if excerpts:
        kb_text = "\n\n---\n\n".join(
            f"[{e['ref']}] 《{e['title']}》 | {e['heading_path']} ({e['url']})\n{e['content']}"
            for e in excerpts[:4]
        )
    else:
        kb_text = "（首轮知识库检索未命中高相关片段；如问题涉及个人进度或需要换关键词检索，请调用对应工具）"

    tail_parts: list[str] = [format_runtime_meta_tag(category=cat_scope)]
    mem_block = format_learner_memory_block(recalled_memories)
    if mem_block:
        tail_parts.append(mem_block)
    chapter_block = format_active_chapter_block(chapter_ctx)
    if chapter_block:
        tail_parts.append(chapter_block)
    tail_parts.append(f"<knowledge_context>\n{kb_text}\n</knowledge_context>")
    tail_parts.append(f"用户需求：{query}")

    messages.append(
        {
            "role": "user",
            "content": "\n\n".join(tail_parts),
        }
    )

    effective_grounded = bool(ret.grounded or (chapter_ctx.get("excerpt") and ret.rewrite_reason != "ood_guard"))
    return {
        "grounded": effective_grounded,
        "retrieval_mode": ret.mode,
        "rerank_mode_used": ret.rerank_mode,
        "rewritten_query": ret.rewritten_query or query,
        "best_coverage": ret.best_coverage,
        "citations": hits_dicts,
        "parent_excerpts": excerpts,
        "recalled_memories": recalled_memories,
        "steps": steps,
        "messages": messages,
    }


async def _node_agent_reason(state: StudyAgentState) -> dict[str, Any]:
    _, provider, _ = _get_runtime()
    steps = list(state.get("steps") or [])
    raw_messages = list(state.get("messages") or [])
    step_count = int(state.get("step_count") or 0)
    usage_acc = dict(state.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0})
    total_tokens = int(state.get("total_tokens") or 0)
    recalled_count = len(state.get("recalled_memories") or [])
    prev_ctx_stats = dict(state.get("context_stats") or {})

    # M4 上下文工程治理：稳定前缀 + Observation 遮蔽 + 70% 预算原子块压缩 + 零孤儿 tool 防线
    messages, ctx_stats = prepare_agent_messages(
        raw_messages,
        tools=CANONICAL_TOOL_SCHEMAS,
        memories_attached=recalled_count,
    )
    merged_ctx_stats = ctx_stats.to_dict()
    merged_ctx_stats["masked_observations"] = (
        int(prev_ctx_stats.get("masked_observations") or 0) + ctx_stats.masked_observations
    )
    merged_ctx_stats["compacted_blocks"] = (
        int(prev_ctx_stats.get("compacted_blocks") or 0) + ctx_stats.compacted_blocks
    )
    merged_ctx_stats["orphan_tools_removed"] = (
        int(prev_ctx_stats.get("orphan_tools_removed") or 0) + ctx_stats.orphan_tools_removed
    )

    if ctx_stats.masked_observations > 0 or ctx_stats.compacted_blocks > 0:
        gov_parts: list[str] = []
        if ctx_stats.masked_observations > 0:
            gov_parts.append(f"遮蔽 {ctx_stats.masked_observations} 段旧工具输出")
        if ctx_stats.compacted_blocks > 0:
            gov_parts.append(f"压缩 {ctx_stats.compacted_blocks} 个历史原子块")
        steps.append(
            {
                "stage": "context",
                "label": f"上下文治理：{' · '.join(gov_parts)}（{ctx_stats.tokens_before} → {ctx_stats.tokens_after} tok）",
                "ms": 0,
            }
        )

    # 预算硬熔断：达到最大步数或 Token 上限时禁止继续调工具，强制收口总结
    budget_hit = step_count >= MAX_AGENT_STEPS or total_tokens >= MAX_RUN_TOKENS
    t0 = time.perf_counter()
    step_usage: dict[str, Any] = {}
    if budget_hit:
        messages.append(
            {
                "role": "user",
                "content": "【系统熔断提示】已达最大工具轮次或 Token 预算，请立即基于目前掌握的全部证据给出简洁准确的最终回答，不要再调用工具。",
            }
        )
        turn = await provider.chat_with_tools(messages, tools=None, usage_out=step_usage, enable_thinking=False)
    else:
        turn = await provider.chat_with_tools(
            messages,
            tools=CANONICAL_TOOL_SCHEMAS,
            tool_choice="auto",
            usage_out=step_usage,
            enable_thinking=False,
        )
    ms = int((time.perf_counter() - t0) * 1000)

    usage_acc = _merge_usage(usage_acc, step_usage)
    total_tokens = int(usage_acc.get("total_tokens") or 0)
    messages.append(turn.to_assistant_message())

    pending_calls = [
        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
        for tc in turn.tool_calls
    ]

    next_step = step_count + 1
    if pending_calls:
        names = ", ".join(c["name"] for c in pending_calls)
        steps.append({"stage": f"agent_{next_step}", "label": f"Agent 决策调用工具：{names}", "ms": ms})
    else:
        steps.append({"stage": "generate", "label": f"Agent 综合推理完成（共 {next_step} 步）", "ms": ms})

    return {
        "messages": messages,
        "pending_tool_calls": pending_calls,
        "step_count": next_step,
        "usage": usage_acc,
        "total_tokens": total_tokens,
        "context_stats": merged_ctx_stats,
        "steps": steps,
        "answer": (turn.content or "").strip() if not pending_calls else state.get("answer", ""),
    }


def _route_after_reason(state: StudyAgentState) -> str:
    pending = state.get("pending_tool_calls") or []
    if not pending:
        return "finalize"
    # 如果包含高危写工具，先保证只读工具（如有）跑完，再进入独立审批节点
    has_readonly = any(c["name"] not in WRITE_CONFIRM_TOOLS for c in pending)
    if has_readonly:
        return "run_readonly_tools"
    return "approval_write_tool"


async def _node_run_readonly_tools(state: StudyAgentState) -> dict[str, Any]:
    ctx, _, _ = _get_runtime()
    pending = list(state.get("pending_tool_calls") or [])
    messages = list(state.get("messages") or [])
    tool_calls_log = list(state.get("tool_calls_log") or [])
    citations = list(state.get("citations") or [])
    quizzes = list(state.get("quizzes") or [])
    seen_fps = list(state.get("seen_fingerprints") or [])
    steps = list(state.get("steps") or [])

    remaining_write_calls: list[dict[str, Any]] = []

    for tc in pending:
        name = tc["name"]
        if name in WRITE_CONFIRM_TOOLS:
            remaining_write_calls.append(tc)
            continue

        call_id = tc["id"]
        args = _safe_parse_args(tc.get("arguments", ""))
        fp = _tool_fingerprint(name, args)
        t0 = time.perf_counter()

        if fp in seen_fps:
            res: dict[str, Any] = {
                "ok": False,
                "error": "检测到相同参数的重复工具调用，已由防死循环闸门拦截，请直接基于已有结果作答。",
            }
            summary = "触发防重复指纹拦截"
        else:
            seen_fps.append(fp)
            if name == "search_blog_kb":
                res = await exec_search_blog_kb(args, ctx)
                new_hits = res.get("hits") or []
                if new_hits:
                    # 合并新召回的引用卡片并去重
                    existing_ids = {c.get("chunk_id") for c in citations}
                    for h in new_hits:
                        if h.get("chunk_id") not in existing_ids:
                            h_copy = dict(h)
                            h_copy["ref"] = len(citations) + 1
                            citations.append(h_copy)
                            existing_ids.add(h.get("chunk_id"))
                summary = f"检索命中 {len(new_hits)} 条博客片段"
            elif name == "get_my_study_progress":
                res = await exec_get_my_study_progress(args, ctx)
                prog = res.get("progress") or {}
                summary = (
                    f"读取学习进度：已完成 {prog.get('done_count', 0)} 节 / 进行中 {prog.get('learning_count', 0)} 节"
                    if res.get("ok")
                    else str(res.get("error") or "读取学习进度失败")
                )
            elif name == "generate_quiz_card":
                res = await exec_generate_quiz_card(args, ctx)
                q_list = res.get("quizzes") or []
                if q_list:
                    quizzes.extend(q_list)
                summary = f"生成 {len(q_list)} 道随堂自测卡" if res.get("ok") else str(res.get("error") or "出题失败")
            else:
                res = {"ok": False, "error": f"未知只读工具：{name}"}
                summary = res["error"]

        ms = int((time.perf_counter() - t0) * 1000)
        tool_calls_log.append(
            {
                "call_id": call_id,
                "name": name,
                "risk": "READ_ONLY",
                "args": args,
                "ok": bool(res.get("ok")),
                "summary": summary,
                "ms": ms,
            }
        )
        steps.append({"stage": f"tool_{name}", "label": f"工具 {name}：{summary}", "ms": ms})
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(res, ensure_ascii=False)[:6000],
            }
        )

    return {
        "messages": messages,
        "pending_tool_calls": remaining_write_calls,
        "tool_calls_log": tool_calls_log,
        "citations": citations,
        "quizzes": quizzes,
        "seen_fingerprints": seen_fps,
        "steps": steps,
        "grounded": bool(state.get("grounded") or citations or quizzes),
    }


def _route_after_readonly(state: StudyAgentState) -> str:
    if state.get("pending_tool_calls"):
        return "approval_write_tool"
    return "agent_reason"


async def _node_approval_write_tool(state: StudyAgentState) -> dict[str, Any]:
    """高危写工具专属节点：纯校验 → `interrupt()` 挂起落盘 → resume 后幂等 LWW 合并写云端。"""
    from langgraph.types import interrupt

    ctx, _, user_db_path = _get_runtime()
    pending = list(state.get("pending_tool_calls") or [])
    messages = list(state.get("messages") or [])
    tool_calls_log = list(state.get("tool_calls_log") or [])
    steps = list(state.get("steps") or [])

    if not pending:
        return {"pending_tool_calls": []}

    tc = pending[0]
    call_id = tc["id"]
    name = tc["name"]
    args = _safe_parse_args(tc.get("arguments", ""))

    prepared = prepare_flashcard_proposal(args, fallback_hits=state.get("citations") or [])
    if not prepared["ok"]:
        err_msg = str(prepared.get("error") or "闪卡草案参数无效")
        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(prepared, ensure_ascii=False)})
        tool_calls_log.append(
            {"call_id": call_id, "name": name, "risk": "WRITE_CONFIRM", "args": args, "ok": False, "summary": err_msg, "ms": 0}
        )
        return {
            "messages": messages,
            "pending_tool_calls": [],
            "tool_calls_log": tool_calls_log,
            "answer": f"闪卡草案未能通过校验：{err_msg}，请补充想保存的知识点后重试。",
        }

    idempotency_key = f"{state['run_uuid']}:{call_id}"
    approval_payload: dict[str, Any] = {
        "action_type": "save_flashcards",
        "tool_name": name,
        "call_id": call_id,
        "run_id": state["run_uuid"],
        "idempotency_key": idempotency_key,
        "items": prepared["cards"],
    }

    # ====== LangGraph HITL 核心挂起点：持久化 Checkpoint 并释放线程，等待人类审批 ======
    human_decision = interrupt(approval_payload)

    # ====== 以下代码仅在人类通过 POST /api/study/runs/{run_id}/resume 恢复后执行 ======
    t0 = time.perf_counter()
    decision_str = str((human_decision or {}).get("decision") or "reject").strip().lower()
    req_idem_key = str((human_decision or {}).get("idempotency_key") or idempotency_key).strip() or idempotency_key

    if decision_str == "reject":
        reason = str((human_decision or {}).get("reason") or "用户取消写入").strip()
        outcome = {"ok": True, "rejected": True, "reason": reason}
        ms = int((time.perf_counter() - t0) * 1000)
        tool_calls_log.append(
            {
                "call_id": call_id,
                "name": name,
                "risk": "WRITE_CONFIRM",
                "args": {"count": len(prepared["cards"])},
                "ok": True,
                "rejected": True,
                "summary": f"已取消写入速查卡（{reason}）",
                "ms": ms,
            }
        )
        steps.append({"stage": "approval", "label": f"人工驳回写入：{reason}", "ms": ms})
        messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(outcome, ensure_ascii=False)})
        return {
            "messages": messages,
            "pending_tool_calls": [],
            "tool_calls_log": tool_calls_log,
            "steps": steps,
            "approval_outcome": outcome,
            "answer": f"已按你的指令取消本次速查卡写入（原因：{reason}），云端与本地速查卡库未做任何改动。如需调整内容，可以继续追问。",
        }

    # 批准 / 编辑后批准
    approved_raw = (human_decision or {}).get("edited_cards")
    cards_to_save = normalize_flashcard_drafts(approved_raw) if isinstance(approved_raw, list) and approved_raw else prepared["cards"]
    if not cards_to_save:
        outcome = {"ok": False, "error": "审批提交的闪卡为空，未执行写入"}
        return {
            "pending_tool_calls": [],
            "approval_outcome": outcome,
            "answer": "未勾选有效闪卡，本次未向速查卡库写入任何内容。",
        }

    # 幂等表原子争抢：防止审批网络重试或并发请求双写
    claimed, existing = store.try_claim_tool_execution(
        idempotency_key=req_idem_key,
        run_uuid=state["run_uuid"],
        uid=ctx.uid,
        tool_name=name,
        args_payload=cards_to_save,
        db_path=user_db_path,
    )
    if not claimed:
        cached_res = (existing or {}).get("result") or {"ok": True, "deduplicated": True}
        ms = int((time.perf_counter() - t0) * 1000)
        summary = f"命中幂等保护（key={req_idem_key}），复用已写入结果"
        tool_calls_log.append(
            {
                "call_id": call_id,
                "name": name,
                "risk": "WRITE_CONFIRM",
                "args": {"count": len(cards_to_save)},
                "ok": True,
                "deduplicated": True,
                "summary": summary,
                "ms": ms,
                "result": cached_res,
            }
        )
        steps.append({"stage": "approval", "label": summary, "ms": ms})
        return {
            "pending_tool_calls": [],
            "tool_calls_log": tool_calls_log,
            "steps": steps,
            "approval_outcome": {**cached_res, "deduplicated": True},
            "answer": f"本次速查卡写入已由幂等保护去重（共 {cached_res.get('written_count', len(cards_to_save))} 张），打开 `/tools/flashcards` 即可开始 SM-2 复习。",
        }

    client = ctx.notelab_client or NotelabClient()
    try:
        save_res = await client.merge_and_save_flashcards(ctx.cookie, cards_to_save)
        store.finish_tool_execution(req_idem_key, status="succeeded", result=save_res, db_path=user_db_path)
    except (NotelabAuthError, CorruptedCloudMemoryError, Exception) as exc:
        # 临时错误/鉴权失败时释放幂等键，允许用户重新登录后重试；同时记录错误不静默吞掉
        store.delete_tool_execution(req_idem_key, db_path=user_db_path)
        ms = int((time.perf_counter() - t0) * 1000)
        err_out = {"ok": False, "error": str(exc)}
        tool_calls_log.append(
            {
                "call_id": call_id,
                "name": name,
                "risk": "WRITE_CONFIRM",
                "args": {"count": len(cards_to_save)},
                "ok": False,
                "summary": f"写入失败：{exc}",
                "ms": ms,
            }
        )
        steps.append({"stage": "approval", "label": f"写入速查卡失败：{exc}", "ms": ms})
        return {
            "pending_tool_calls": [],
            "tool_calls_log": tool_calls_log,
            "steps": steps,
            "approval_outcome": err_out,
            "answer": f"速查卡安全合并写入未完成：{exc}。云端原有数据已受保护未被覆盖，请稍后重试。",
        }

    ms = int((time.perf_counter() - t0) * 1000)
    summary = (
        f"已按 LWW+墓碑安全合并写入 {save_res['written_count']} 张速查卡"
        f"（新增 {save_res['added_count']} / 更新 {save_res['updated_count']}，"
        f"库总条数 {save_res['before_total']} → {save_res['after_total']}）"
    )
    tool_calls_log.append(
        {
            "call_id": call_id,
            "name": name,
            "risk": "WRITE_CONFIRM",
            "args": {"count": len(cards_to_save)},
            "ok": True,
            "summary": summary,
            "ms": ms,
            "result": {
                "written_count": save_res["written_count"],
                "added_count": save_res["added_count"],
                "updated_count": save_res["updated_count"],
                "before_total": save_res["before_total"],
                "after_total": save_res["after_total"],
                "written_items": save_res["written_items"],
                "tombstones": save_res["tombstones"],
            },
        }
    )
    steps.append({"stage": "approval", "label": summary, "ms": ms})
    messages.append(
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(
                {k: save_res[k] for k in ("ok", "written_count", "added_count", "updated_count", "before_total", "after_total")},
                ensure_ascii=False,
            ),
        }
    )
    titles_md = "\n".join(f"- **{c['title']}**" for c in cards_to_save)
    final_answer = (
        f"✅ {summary}。\n\n"
        f"已写入卡片：\n{titles_md}\n\n"
        "已同步更新云端存档与本机 `notelab.memory.v1`（保留全部既有摘录、闪卡、片段与习惯，零覆盖），"
        "现在打开 NoteLab **速查卡工具** 即可按 SM-2 间隔重复算法开始复习。"
    )
    return {
        "messages": messages,
        "pending_tool_calls": [],
        "tool_calls_log": tool_calls_log,
        "steps": steps,
        "approval_outcome": save_res,
        "answer": final_answer,
    }


async def _node_finalize(state: StudyAgentState) -> dict[str, Any]:
    return {"status": "completed"}


def build_study_state_graph():
    """构建未编译的 LangGraph StateGraph（便于挂载不同 Checkpointer 实例）。"""
    from langgraph.graph import END, START, StateGraph

    builder = StateGraph(StudyAgentState)
    builder.add_node("route", _node_route)
    builder.add_node("rewrite_and_retrieve", _node_rewrite_and_retrieve)
    builder.add_node("agent_reason", _node_agent_reason)
    builder.add_node("run_readonly_tools", _node_run_readonly_tools)
    builder.add_node("approval_write_tool", _node_approval_write_tool)
    builder.add_node("finalize", _node_finalize)

    builder.add_edge(START, "route")
    builder.add_edge("route", "rewrite_and_retrieve")
    builder.add_edge("rewrite_and_retrieve", "agent_reason")
    builder.add_conditional_edges(
        "agent_reason",
        _route_after_reason,
        {
            "run_readonly_tools": "run_readonly_tools",
            "approval_write_tool": "approval_write_tool",
            "finalize": "finalize",
        },
    )
    builder.add_conditional_edges(
        "run_readonly_tools",
        _route_after_readonly,
        {
            "approval_write_tool": "approval_write_tool",
            "agent_reason": "agent_reason",
        },
    )
    builder.add_edge("approval_write_tool", "finalize")
    builder.add_edge("finalize", END)
    return builder


def resolve_checkpoint_db_path(checkpoint_db_path: str | Path | None = None) -> str:
    if checkpoint_db_path is not None:
        return str(checkpoint_db_path)
    try:
        from ..config import get_settings

        base = Path(get_settings().db_path).parent
    except Exception:
        base = Path("data")
    base.mkdir(parents=True, exist_ok=True)
    return str(base / "study-checkpoints.db")


async def run_study_agent_graph(
    *,
    run_uuid: str,
    uid: str,
    query: str,
    category: str,
    rerank_mode: str,
    history: list[dict[str, str]],
    force_agent: bool,
    ctx: ToolRuntimeContext,
    provider: Any,
    chapter_context: dict[str, str] | None = None,
    checkpoint_db_path: str | Path | None = None,
    user_db_path: str | Path | None = None,
) -> dict[str, Any]:
    """启动一次 LangGraph 伴学 Agent 执行，返回最终状态或 `waiting_approval` 挂起快照。"""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    ckpt_path = resolve_checkpoint_db_path(checkpoint_db_path)
    thread_id = f"{uid}:{run_uuid}"
    # 仅向 LangGraph 传递纯 thread_id，运行时凭据/客户端经 ContextVar 注入，确保绝不序列化进 Checkpoint
    cfg = {"configurable": {"thread_id": thread_id}}
    initial: StudyAgentState = {
        "run_uuid": run_uuid,
        "uid": uid,
        "query": query,
        "category": category,
        "rerank_mode": rerank_mode,
        "history": history,
        "chapter_context": sanitize_chapter_context(chapter_context),
        "force_agent": force_agent,
    }

    token = _GRAPH_RUNTIME.set(_GraphRuntimeBundle(ctx=ctx, provider=provider, user_db_path=str(user_db_path) if user_db_path else None))
    try:
        async with AsyncSqliteSaver.from_conn_string(ckpt_path) as checkpointer:
            await checkpointer.setup()
            graph = build_study_state_graph().compile(checkpointer=checkpointer)
            result = await graph.ainvoke(initial, config=cfg)
            snapshot = await graph.aget_state(cfg)
    finally:
        _GRAPH_RUNTIME.reset(token)

    interrupts = []
    for task in getattr(snapshot, "tasks", ()) or ():
        for intr in getattr(task, "interrupts", ()) or ():
            interrupts.append(getattr(intr, "value", intr))

    if interrupts:
        return {
            "status": "waiting_approval",
            "thread_id": thread_id,
            "pending_approval": interrupts[0],
            "state": dict(result),
        }

    return {
        "status": "completed",
        "thread_id": thread_id,
        "pending_approval": None,
        "state": dict(result),
    }


async def resume_study_agent_graph(
    *,
    thread_id: str,
    decision: dict[str, Any],
    ctx: ToolRuntimeContext,
    provider: Any,
    checkpoint_db_path: str | Path | None = None,
    user_db_path: str | Path | None = None,
) -> dict[str, Any]:
    """从 SQLite Checkpoint 原地恢复挂起中的 LangGraph 审批单（支持跨进程重启续跑）。"""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.types import Command

    ckpt_path = resolve_checkpoint_db_path(checkpoint_db_path)
    cfg = {"configurable": {"thread_id": thread_id}}

    token = _GRAPH_RUNTIME.set(_GraphRuntimeBundle(ctx=ctx, provider=provider, user_db_path=str(user_db_path) if user_db_path else None))
    try:
        async with AsyncSqliteSaver.from_conn_string(ckpt_path) as checkpointer:
            await checkpointer.setup()
            graph = build_study_state_graph().compile(checkpointer=checkpointer)
            result = await graph.ainvoke(Command(resume=decision), config=cfg)
    finally:
        _GRAPH_RUNTIME.reset(token)

    return {
        "status": "completed",
        "thread_id": thread_id,
        "state": dict(result),
    }
