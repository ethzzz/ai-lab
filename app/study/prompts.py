"""Study Copilot 提示词与上下文装配（严格遵循 KV Cache 稳定前缀规范）。

关键纪律（对照 Agent 全栈路线第 02 章）：
- Layer 1 SYSTEM_PROMPT 完全静态（不含当前时间、不含用户变量、不含检索片段），最大化命中 Prompt Caching；
- 多轮追问的历史摘要放在中间对话轮次（严格截断防膨胀）；
- 检索命中的父块资料与用户最新问题统一放进最后一条 user 消息内，并带显式边界标签与编号 `[1]`、`[2]`。
"""
from __future__ import annotations

from typing import Any

from .context_manager import (
    ContextGovernanceStats,
    format_active_chapter_block,
    format_learner_memory_block,
    format_runtime_meta_tag,
    prepare_agent_messages,
)
from .retriever import RetrievedHit

STUDY_SYSTEM_PROMPT = """你是 NoteLab 技术伴学导师（Study Copilot），负责基于 NoteLab 博客知识库帮助开发者系统掌握技术原理与工程实战。

【核心规则】
1. 严格依据下方 `<knowledge_context>` 中的参考片段作答，严禁编造参考资料中未出现的数据、接口、命令或结论。
2. 每引用一条关键结论、代码模式或参数建议，必须在句末使用对应的引用编号标注来源，例如 `[1]` 或 `[1][2]`；禁止编造不存在的编号。
3. 回答结构清晰、适合学习消化：先给核心结论，再按机制/步骤展开（必要时附简洁代码或对比表），最后给 1 条实践自检建议。
4. 如果 `<knowledge_context>` 为空或不足以回答用户问题，必须坦诚说明「当前 NoteLab 博客知识库中未检索到与该问题直接相关的资料」，可给出建议改问的技术关键词，绝不强行编造。"""

STARTER_PRESETS: list[dict[str, str]] = [
    {
        "title": "提炼知识存速查卡（HITL 审批）",
        "category": "Java学习路线",
        "query": "帮我总结 Java 21 虚拟线程 Pinning 的排查参数和锁替换要点，并生成 2 张速查卡待我确认后写入速查卡库。",
    },
    {
        "title": "随堂自测（出 3 道单选题）",
        "category": "Agent全栈学习路线",
        "query": "围绕生产级 RAG 的混合检索 RRF 和多租户 ACL 前置过滤，出 3 道随堂测验题考考我。",
    },
    {
        "title": "结合学习进度规划下一步",
        "category": "all",
        "query": "读取我当前的 NoteLab 学习进度，看看我正在学什么、还有哪些薄弱环节，并给我下一步学习建议。",
    },
    {
        "title": "边界拒答测试（库外问题）",
        "category": "all",
        "query": "今天上海实时气温多少度？明天会下雨吗？",
    },
]


def build_rag_messages(
    query: str,
    hits: list[RetrievedHit],
    *,
    grounded: bool,
    history: list[dict[str, str]] | None = None,
    rewritten_query: str | None = None,
    memories: list[dict[str, Any]] | None = None,
    chapter_context: dict[str, str] | None = None,
    category: str = "all",
    today_str: str | None = None,
    max_context_chars: int = 7200,
) -> list[dict[str, str]]:
    """装配静态 System + 可选精简历史轮次 + 尾部动态元信息/长期记忆/当前阅读章节/带编号父块证据的 User 消息。"""
    messages: list[dict[str, str]] = [{"role": "system", "content": STUDY_SYSTEM_PROMPT}]

    # 多轮追问：仅保留最近 4 条（2 轮问答）精简摘要，防止早期长回答挤占证据预算
    for turn in (history or [])[-4:]:
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            cap = 260 if role == "user" else 420
            if len(content) > cap:
                content = content[:cap].rstrip() + "…"
            messages.append({"role": role, "content": content})

    # 动态标签、学习者长期记忆与学习中心当前章节统一下沉至最新 user 尾部，严禁污染 Layer 1 静态 System 前缀
    tail_prefix_parts: list[str] = [format_runtime_meta_tag(category=category, today_str=today_str)]
    memory_block = format_learner_memory_block(memories or [])
    if memory_block:
        tail_prefix_parts.append(memory_block)
    chapter_block = format_active_chapter_block(chapter_context)
    if chapter_block:
        tail_prefix_parts.append(chapter_block)
    tail_prefix = "\n\n".join(tail_prefix_parts) + "\n\n"

    if not grounded or (not hits and not chapter_block):
        user_content = (
            f"{tail_prefix}"
            "<knowledge_context>\n"
            "（未检索到与该问题高相关的博客资料）\n"
            "</knowledge_context>\n\n"
            f"用户问题：{query}"
        )
        messages.append({"role": "user", "content": user_content})
        return messages

    blocks: list[str] = []
    used = 0
    for h in hits:
        body = h.parent_content.strip()
        remain = max_context_chars - used
        if remain < 240:
            break
        if len(body) > min(1600, remain):
            body = body[: min(1600, remain)].rstrip() + "\n…（已按上下文预算截断）"
        block = (
            f"[{h.ref}] 标题：《{h.title}》 | 分类：{h.category} | 章节：{h.heading_path}\n"
            f"链接：{h.full_url()}\n"
            f"{body}"
        )
        blocks.append(block)
        used += len(block)

    rewrite_note = ""
    if rewritten_query and rewritten_query.strip() != query.strip():
        rewrite_note = f"（已结合上下文补全检索意图：{rewritten_query.strip()}）\n"

    kb_inner = (
        "\n\n---\n\n".join(blocks)
        if blocks
        else "（当前以学习中心联动章节 `<active_chapter>` 作为主要一手参考依据）"
    )
    cite_hint = (
        "请严格基于以上参考片段与当前阅读章节回答，引用知识库片段时在句末用 [1]、[2] 标注来源。"
        if blocks
        else "请严格基于上方 `<active_chapter>` 中的当前阅读章节原文作答，避免编造未提及的结论。"
    )
    user_content = (
        f"{tail_prefix}"
        "<knowledge_context>\n"
        + kb_inner
        + "\n</knowledge_context>\n\n"
        f"{rewrite_note}"
        f"用户问题：{query}\n"
        f"{cite_hint}"
    )
    messages.append({"role": "user", "content": user_content})
    return messages


def build_rag_messages_with_stats(
    query: str,
    hits: list[RetrievedHit],
    *,
    grounded: bool,
    history: list[dict[str, str]] | None = None,
    rewritten_query: str | None = None,
    memories: list[dict[str, Any]] | None = None,
    chapter_context: dict[str, str] | None = None,
    category: str = "all",
    today_str: str | None = None,
    max_context_chars: int = 7200,
) -> tuple[list[dict[str, Any]], ContextGovernanceStats]:
    """装配 RAG 消息并经过 M4 上下文治理，返回消息序列与前缀指纹/Token 预算指标。"""
    raw_messages = build_rag_messages(
        query,
        hits,
        grounded=grounded,
        history=history,
        rewritten_query=rewritten_query,
        memories=memories,
        chapter_context=chapter_context,
        category=category,
        today_str=today_str,
        max_context_chars=max_context_chars,
    )
    return prepare_agent_messages(
        raw_messages,
        tools=None,
        memories_attached=len(memories or []),
    )
