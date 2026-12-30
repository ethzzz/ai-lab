"""M3 Study Copilot 业务工具注册表（OpenAI Function Calling Schema + 服务端闭包强绑定 uid/cookie）。

安全铁律（对齐 M0 蓝图 §3）：
- 任何工具的 JSON Schema **绝不暴露 `uid` 或 `cookie`** 给模型填写，一律由运行时上下文强注入；
- 只读工具（`search_blog_kb`、`get_my_study_progress`、`generate_quiz_card`）自动放行；
- 写工具（`propose_flashcards`）标记 `risk="WRITE_CONFIRM"`，仅产出可编辑草案并在状态图中触发 `interrupt()` 挂起等待人工审批。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .memory_sync import normalize_flashcard_drafts
from .notelab_client import NotelabAuthError, NotelabClient
from .retriever import RetrievalResult, RetrievedHit, retrieve_async
from .rewriter import call_fast_llm

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_blog_kb",
            "description": (
                "检索 NoteLab 博客知识库（548 篇系统技术文章）获取带编号原文父块与章节链接。"
                "回答技术原理、排查方法、对比或实战问题时，优先使用此工具补充或交叉验证证据。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的独立中文或中英混合技术关键词/问题"},
                    "category": {"type": "string", "description": "可选路线分类过滤，默认 all"},
                    "top_k": {"type": "integer", "description": "返回条数（1~6），默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_my_study_progress",
            "description": (
                "读取当前登录用户在 NoteLab 学习中心的真实学习进度（已完成章节、正在学习的章节、学习笔记与下一节推荐）。"
                "当用户问「我学到哪了」「我有哪些薄弱环节」「下一步该学什么」或要求结合个人进度规划复习时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_hint": {"type": "string", "description": "可选模块关键词过滤（如 Java、Agent、SQL），留空查全部"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_quiz_card",
            "description": (
                "基于 NoteLab 博客原文生成 1~3 道带 4 选 1 选项与详细解析的随堂自测卡。"
                "当用户要求「出几道题考考我」「做随堂测验」「检验我掌握了没有」时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "考察的技术主题（如 Java 21 虚拟线程 Pinning）"},
                    "count": {"type": "integer", "description": "题目数量（1~3），默认 3"},
                    "difficulty": {"type": "string", "enum": ["基础", "中等", "进阶"], "description": "题目难度，默认 中等"},
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_flashcards",
            "description": (
                "【需人工审批的高危写操作】将本轮学习提炼成 1~5 张 NoteLab SM-2 速查卡草案，"
                "提交给用户在界面检查/修改后确认写入个人速查卡库。"
                "仅当用户明确要求「生成闪卡」「存成速查卡」「帮我记下来复习」时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cards": {
                        "type": "array",
                        "description": "待人工审批的速查卡草案列表（1~5 张）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "精炼卡片标题（10~32 字，用作逻辑去重键）"},
                                "question": {"type": "string", "description": "正面提问（简洁、直击考点或排坑场景）"},
                                "answer": {"type": "string", "description": "背面答案（包含核心结论、关键参数/命令或避坑要点）"},
                                "tags": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "2~4 个标签（如 ['Java', '虚拟线程']）",
                                },
                                "source_url": {"type": "string", "description": "可选来源博客原文链接"},
                            },
                            "required": ["title", "question", "answer"],
                        },
                    }
                },
                "required": ["cards"],
            },
        },
    },
]

WRITE_CONFIRM_TOOLS = frozenset({"propose_flashcards"})

_QUIZ_SYSTEM = """你是技术随堂测验出题专家。请严格基于提供的 NoteLab 博客参考原文，出指定数量的高质量单选题（每题 4 个选项 A/B/C/D，仅 1 个正确答案），并附简洁精准的解析。

只输出合法 JSON，不要输出任何额外文字或代码块标记：
{
  "quizzes": [
    {
      "question": "题干",
      "options": ["选项A内容", "选项B内容", "选项C内容", "选项D内容"],
      "answer_index": 0,
      "explanation": "解析（引用原文依据）",
      "source_title": "来源文章标题",
      "source_url": "/blog/posts/..."
    }
  ]
}"""


@dataclass
class ToolRuntimeContext:
    """单次 Agent Run 的服务端可信上下文（由 router 从鉴权头注入，模型不可见）。"""

    uid: str
    cookie: str = ""
    category: str = "all"
    rerank_mode: str = "heuristic"
    kb_db_path: str | None = None
    notelab_client: NotelabClient | None = None
    fast_provider: Any | None = None


def _parse_quiz_json(raw: str, fallback_hits: list[RetrievedHit]) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return []
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return []
    items = obj.get("quizzes") if isinstance(obj, dict) else None
    if not isinstance(items, list):
        return []
    default_title = fallback_hits[0].title if fallback_hits else "NoteLab 知识库"
    default_url = fallback_hits[0].full_url() if fallback_hits else "/blog/roadmaps/"
    out: list[dict[str, Any]] = []
    for it in items[:3]:
        if not isinstance(it, dict):
            continue
        q = str(it.get("question") or "").strip()
        opts = it.get("options")
        if not q or not isinstance(opts, list) or len(opts) < 2:
            continue
        clean_opts = [str(o).strip()[:200] for o in opts[:4] if str(o).strip()]
        if len(clean_opts) < 2:
            continue
        try:
            ans_idx = int(it.get("answer_index", 0))
        except (TypeError, ValueError):
            ans_idx = 0
        ans_idx = max(0, min(ans_idx, len(clean_opts) - 1))
        out.append(
            {
                "question": q[:300],
                "options": clean_opts,
                "answer_index": ans_idx,
                "explanation": str(it.get("explanation") or "").strip()[:500],
                "source_title": str(it.get("source_title") or default_title).strip()[:120],
                "source_url": str(it.get("source_url") or default_url).strip()[:200],
            }
        )
    return out


async def exec_search_blog_kb(args: dict[str, Any], ctx: ToolRuntimeContext) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query 不能为空", "hits": []}
    cat = str(args.get("category") or ctx.category or "all").strip() or "all"
    try:
        top_k = max(1, min(int(args.get("top_k") or 5), 6))
    except (TypeError, ValueError):
        top_k = 5

    ret: RetrievalResult = await retrieve_async(
        query,
        category=cat,
        top_k=top_k,
        use_llm_rewrite=False,
        enable_synonym_expansion=True,
        rerank_mode=ctx.rerank_mode,
        fast_provider=ctx.fast_provider,
        db_path=ctx.kb_db_path,
    )
    return {
        "ok": True,
        "mode": ret.mode,
        "grounded": ret.grounded,
        "retrieval_ms": ret.retrieval_ms,
        "best_coverage": ret.best_coverage,
        "hits": [h.to_public_dict() for h in ret.hits],
        "excerpts": [
            {
                "ref": h.ref,
                "title": h.title,
                "heading_path": h.heading_path,
                "url": h.full_url(),
                "content": h.parent_content[:1100],
            }
            for h in ret.hits
        ],
    }


async def exec_get_my_study_progress(args: dict[str, Any], ctx: ToolRuntimeContext) -> dict[str, Any]:
    hint = str(args.get("module_hint") or "").strip()
    client = ctx.notelab_client or NotelabClient()
    try:
        summary = await client.get_study_progress_summary(ctx.cookie, module_hint=hint)
        return {"ok": True, "progress": summary}
    except NotelabAuthError as e:
        return {"ok": False, "error": str(e), "code": "UNAUTH"}
    except Exception as e:
        return {"ok": False, "error": f"读取 NoteLab 学习进度失败：{e}"}


async def exec_generate_quiz_card(args: dict[str, Any], ctx: ToolRuntimeContext) -> dict[str, Any]:
    topic = str(args.get("topic") or "").strip()
    if not topic:
        return {"ok": False, "error": "topic 不能为空", "quizzes": []}
    try:
        count = max(1, min(int(args.get("count") or 3), 3))
    except (TypeError, ValueError):
        count = 3
    difficulty = str(args.get("difficulty") or "中等").strip()
    if difficulty not in ("基础", "中等", "进阶"):
        difficulty = "中等"

    ret = await retrieve_async(
        topic,
        category=ctx.category,
        top_k=4,
        use_llm_rewrite=False,
        enable_synonym_expansion=True,
        rerank_mode="heuristic",
        db_path=ctx.kb_db_path,
    )
    if not ret.grounded or not ret.hits:
        return {
            "ok": False,
            "error": f"知识库中未检索到与「{topic}」高相关的博客资料，无法基于原文出题",
            "quizzes": [],
            "hits": [],
        }

    ctx_blocks = [
        f"[{h.ref}] 《{h.title}》 > {h.heading_path} ({h.full_url()})\n{h.parent_content[:950]}"
        for h in ret.hits[:3]
    ]
    messages = [
        {"role": "system", "content": _QUIZ_SYSTEM},
        {
            "role": "user",
            "content": (
                f"请围绕主题「{topic}」出 {count} 道「{difficulty}」难度单选题。\n\n"
                "<knowledge_context>\n" + "\n\n---\n\n".join(ctx_blocks) + "\n</knowledge_context>"
            ),
        },
    ]
    try:
        turn = await call_fast_llm(messages, fast_provider=ctx.fast_provider, timeout_sec=18.0)
        quizzes = _parse_quiz_json(turn.content, ret.hits)
    except Exception as e:
        return {
            "ok": False,
            "error": f"生成随堂测验卡失败：{e}",
            "quizzes": [],
            "hits": [h.to_public_dict() for h in ret.hits],
        }

    if not quizzes:
        return {
            "ok": False,
            "error": "模型未返回有效随堂测验 JSON，请稍后重试",
            "quizzes": [],
            "hits": [h.to_public_dict() for h in ret.hits],
        }
    return {
        "ok": True,
        "topic": topic,
        "difficulty": difficulty,
        "quizzes": quizzes,
        "hits": [h.to_public_dict() for h in ret.hits],
    }


def prepare_flashcard_proposal(
    args: dict[str, Any],
    fallback_hits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """校验并规范化待人类审批的闪卡草案（纯函数，不产生外部写入副作用）。"""
    raw_cards = args.get("cards") if isinstance(args, dict) else None
    if not isinstance(raw_cards, list):
        return {"ok": False, "error": "cards 必须为非空数组", "cards": []}
    default_url = str((fallback_hits or [{}])[0].get("url") or "") if fallback_hits else ""
    enriched = []
    for c in raw_cards:
        if isinstance(c, dict):
            item = dict(c)
            if not item.get("source_url") and not item.get("sourceUrl") and default_url:
                item["source_url"] = default_url
            enriched.append(item)
    clean = normalize_flashcard_drafts(enriched)
    if not clean:
        return {"ok": False, "error": "闪卡草案缺少有效的 title/question/answer", "cards": []}
    return {"ok": True, "cards": clean}
