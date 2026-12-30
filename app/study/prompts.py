"""Study Copilot 提示词与上下文装配（严格遵循 KV Cache 稳定前缀规范）。

关键纪律（对照 Agent 全栈路线第 02 章）：
- Layer 1 SYSTEM_PROMPT 完全静态（不含当前时间、不含用户变量、不含检索片段），最大化命中 Prompt Caching；
- 多轮追问的历史摘要放在中间对话轮次（严格截断防膨胀）；
- 检索命中的父块资料与用户最新问题统一放进最后一条 user 消息内，并带显式边界标签与编号 `[1]`、`[2]`。
"""
from __future__ import annotations

from .retriever import RetrievedHit

STUDY_SYSTEM_PROMPT = """你是 NoteLab 技术伴学导师（Study Copilot），负责基于 NoteLab 博客知识库帮助开发者系统掌握技术原理与工程实战。

【核心规则】
1. 严格依据下方 `<knowledge_context>` 中的参考片段作答，严禁编造参考资料中未出现的数据、接口、命令或结论。
2. 每引用一条关键结论、代码模式或参数建议，必须在句末使用对应的引用编号标注来源，例如 `[1]` 或 `[1][2]`；禁止编造不存在的编号。
3. 回答结构清晰、适合学习消化：先给核心结论，再按机制/步骤展开（必要时附简洁代码或对比表），最后给 1 条实践自检建议。
4. 如果 `<knowledge_context>` 为空或不足以回答用户问题，必须坦诚说明「当前 NoteLab 博客知识库中未检索到与该问题直接相关的资料」，可给出建议改问的技术关键词，绝不强行编造。"""

STARTER_PRESETS: list[dict[str, str]] = [
    {
        "title": "Java 21 虚拟线程 Pinning",
        "category": "Java学习路线",
        "query": "Java 21 虚拟线程为什么会发生 Pinning？生产环境怎么排查和规避？",
    },
    {
        "title": "Prompt Caching 缓存失效",
        "category": "Agent全栈学习路线",
        "query": "Agent 多轮循环中为什么 Prompt Caching 命中率会突然归零？上下文应该怎么分层布局？",
    },
    {
        "title": "生产级 RAG 混合检索与权限",
        "category": "Agent全栈学习路线",
        "query": "生产级 RAG 为什么要做 BM25 + 向量 RRF 融合，多租户 ACL 为什么必须前置过滤？",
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
    max_context_chars: int = 7200,
) -> list[dict[str, str]]:
    """装配静态 System + 可选精简历史轮次 + 带编号父块证据的 User 消息（受字符预算保护）。"""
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

    if not grounded or not hits:
        user_content = (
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

    user_content = (
        "<knowledge_context>\n"
        + "\n\n---\n\n".join(blocks)
        + "\n</knowledge_context>\n\n"
        f"{rewrite_note}"
        f"用户问题：{query}\n"
        "请严格基于以上参考片段回答，并在对应句末用 [1]、[2] 标注引用来源。"
    )
    messages.append({"role": "user", "content": user_content})
    return messages
