"""M4 学习者长期记忆引擎（异步抽取、相关性召回与 ADD/UPDATE/DELETE/NOOP 软覆盖冲突合并）。

严格对齐 M0 蓝图 §5 M4：
1. 零阻塞后台抽取：伴学回答流式完成后经 `asyncio.create_task` 后台调用快模型（`glm-4.7-flash`）抽取长期有价值的学习者事实，
   绝不拉长首字延迟（TTFT）或整轮响应时间；
2. 冲突软覆盖与审计链：当用户状态演进（如「不熟 AQS」→「已掌握 AQS 并开始学 Netty」），旧记忆写入 `superseded_at`
   与 `superseded_by` 软失效而非物理抹除，既杜绝矛盾记忆污染提示词，又保留可追溯成长轨；
3. 严守 uid 隔离与去重：仅对当前 `uid` 读写，同一归一化主题状态翻转时即便快模型输出 `ADD` 也自动升级为软覆盖 `replace_memory`。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from . import store
from .rewriter import call_fast_llm, is_non_tech_ood
from .tokenizer import extract_query_terms

log = logging.getLogger("ai-lab.study.memory")

_BG_TASKS: set[asyncio.Task[Any]] = set()

_SELF_SIGNAL_RE = re.compile(
    r"(不熟|不懂|搞混|总是忘|薄弱|卡住|踩坑|没搞懂|不太会|不会|"
    r"已经掌握|已掌握|学会了|搞懂了|熟练|开始学|准备学|正在学|主攻|目标|面试|复习|"
    r"我喜欢|我偏好|请先给|先看对比|多举例子|用.{1,8}举例|记住我)"
)

_EXTRACT_SYSTEM = """你是学习者长期记忆整理器（Learner Memory Manager）。
请根据本轮问答内容与该用户现有的活跃长期记忆列表，决定需要执行哪些记忆操作（ADD / UPDATE / DELETE / NOOP）。

【记忆分类】
- `weak_point`：用户明确暴露或表示不熟/易错/待攻克的技术薄弱点（如「不熟 AQS 队列唤醒」）
- `mastered`：用户已明确掌握或学完的技术主题（如「已掌握 AQS 原理」）
- `preference`：用户的讲解风格偏好（如「偏好先看对比表和反例代码，再看原理」）
- `goal`：用户明确的学习/求职/项目目标（如「准备全栈面试，主攻 Netty 与 RAG」）

【冲突合并铁律】
1. 如果本轮显示用户「已掌握 X」而现有记忆中有一条关于 X 的 `weak_point`（记忆 ID 为 `mem-xxx`），**必须**输出 `op="UPDATE"` 且 `target_memory_id="mem-xxx"` 将其更新为 `mastered`！
2. 如果用户明确要求忘掉某条偏好/目标，输出 `op="DELETE"` 并填写 `target_memory_id`。
3. 如果本轮只是常规一次性知识查询、没有透露新的薄弱点/掌握状态/偏好/目标，或已有几乎相同的活跃记忆，输出 `{"operations": [{"op": "NOOP"}]}`。
4. 每轮最多输出 3 条高价值记忆，content 精炼在 12~80 字内，topic 为 2~24 字核心主题词（如 `AQS`、`Netty`、`虚拟线程`、`讲解风格`）。

只输出合法 JSON，不要输出任何额外解释或代码块标记：
{
  "operations": [
    {
      "op": "ADD",
      "target_memory_id": "",
      "category": "weak_point",
      "topic": "AQS",
      "content": "对 AQS 队列唤醒与公平锁机制不熟，需要结合源码示例复习",
      "importance": 4
    }
  ]
}"""


def _norm_topic(topic: str) -> str:
    return re.sub(r"[\s\-_/·:：()（）【】\[\]]+", "", (topic or "").strip().lower())


def _norm_content(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


def has_memory_worthy_signal(query: str, answer: str = "") -> bool:
    """快速前置过滤：拦截明显库外闲聊与过短无信息句，减少不必要的快模型调用。"""
    q = (query or "").strip()
    if len(q) < 4 or is_non_tech_ood(q):
        return False
    if _SELF_SIGNAL_RE.search(q):
        return True
    # 有实质回答且提问包含有效技术词，才允许后台评估是否沉淀薄弱点/学习目标
    return len(extract_query_terms(q)) >= 2 and len((answer or "").strip()) >= 60


def recall_memories(
    uid: str,
    query: str,
    *,
    category: str = "all",
    limit: int = 6,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """按相关性 + 偏好置顶 + 重要度召回当前用户的活跃长期记忆。"""
    active = store.list_memories(uid, include_superseded=False, limit=100, db_path=db_path)
    if not active:
        return []

    q_terms = {t.lower() for t in extract_query_terms(query)}
    cat_hint = (category or "").replace("学习路线", "").strip().lower()
    if cat_hint == "all":
        cat_hint = ""

    scored: list[tuple[float, dict[str, Any]]] = []
    for mem in active:
        m_cat = str(mem.get("category") or "weak_point")
        topic = str(mem.get("topic") or "")
        content = str(mem.get("content") or "")
        imp = int(mem.get("importance") or 3)
        m_terms = {t.lower() for t in extract_query_terms(f"{topic} {content}")}

        overlap = len(q_terms & m_terms) if q_terms and m_terms else 0
        # 讲解偏好与高优学习目标对任意问题均有基础亲和度，确保跨话题依然懂用户风格
        base_affinity = 1.6 if m_cat == "preference" else (1.1 if m_cat == "goal" else 0.25)
        cat_bonus = 0.8 if (cat_hint and cat_hint in f"{topic} {content}".lower()) else 0.0
        topic_hit_bonus = 2.0 if (topic and topic.lower() in (query or "").lower()) else 0.0
        score = overlap * 2.2 + topic_hit_bonus + cat_bonus + base_affinity + imp * 0.35

        # 若既无关键词重合也不是偏好/目标，当活跃记忆较多时不盲目塞入无关薄弱点
        if overlap == 0 and topic_hit_bonus == 0 and cat_bonus == 0 and m_cat not in ("preference", "goal"):
            if len(active) > limit:
                score -= 1.0
        scored.append((score, mem))

    scored.sort(key=lambda pair: (pair[0], int(pair[1].get("importance") or 0)), reverse=True)
    return [m for _, m in scored[: max(1, limit)]]


def parse_memory_operations_json(raw: str) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return []
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return []
    ops = obj.get("operations") if isinstance(obj, dict) else None
    if not isinstance(ops, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in ops[:5]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "NOOP").strip().upper()
        if op not in ("ADD", "UPDATE", "DELETE", "NOOP"):
            continue
        cleaned.append(
            {
                "op": op,
                "target_memory_id": str(item.get("target_memory_id") or "").strip()[:64],
                "category": str(item.get("category") or "weak_point").strip().lower(),
                "topic": str(item.get("topic") or "").strip()[:80],
                "content": str(item.get("content") or "").strip()[:400],
                "importance": item.get("importance", 3),
            }
        )
    return cleaned


def apply_memory_operations(
    uid: str,
    operations: list[dict[str, Any]],
    *,
    source_run_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """将 ADD / UPDATE / DELETE / NOOP 决策确定性落库（带同主题冲突自动软覆盖防线）。"""
    added = 0
    updated = 0
    deleted = 0
    noop = 0
    written_ids: list[str] = []

    active = store.list_memories(uid, include_superseded=False, limit=150, db_path=db_path)
    active_by_id = {m["memory_id"]: m for m in active}
    active_by_topic: dict[str, dict[str, Any]] = {}
    for m in active:
        nt = _norm_topic(m.get("topic", ""))
        if nt and nt not in active_by_topic:
            active_by_topic[nt] = m

    for op_item in operations[:4]:
        op = str(op_item.get("op") or "NOOP").upper()
        tid = str(op_item.get("target_memory_id") or "").strip()
        cat = str(op_item.get("category") or "weak_point").strip().lower()
        topic = str(op_item.get("topic") or "").strip()
        content = str(op_item.get("content") or "").strip()
        importance = op_item.get("importance", 3)
        nt = _norm_topic(topic)

        if op == "NOOP":
            noop += 1
            continue

        if op == "DELETE":
            resolved_id = tid if tid in active_by_id else (active_by_topic[nt]["memory_id"] if nt in active_by_topic else "")
            if resolved_id and store.supersede_memory(resolved_id, uid, db_path=db_path):
                old = active_by_id.pop(resolved_id, None)
                if old:
                    old_nt = _norm_topic(old.get("topic", ""))
                    if old_nt in active_by_topic and active_by_topic[old_nt]["memory_id"] == resolved_id:
                        active_by_topic.pop(old_nt, None)
                deleted += 1
            else:
                noop += 1
            continue

        if not content:
            noop += 1
            continue

        # 精确去重：已有相同内容的活跃记忆则直接跳过
        nc = _norm_content(content)
        if any(_norm_content(m.get("content", "")) == nc and m.get("category") == cat for m in active_by_id.values()):
            noop += 1
            continue

        # 冲突自动识别：显式 UPDATE 或同主题状态演进（如 weak_point <-> mastered / 同主题改写）一律软覆盖！
        conflict_target_id = ""
        if op == "UPDATE":
            if tid in active_by_id:
                conflict_target_id = tid
            elif nt and nt in active_by_topic:
                conflict_target_id = active_by_topic[nt]["memory_id"]
        elif op == "ADD" and nt and nt in active_by_topic:
            existing_same_topic = active_by_topic[nt]
            existing_cat = existing_same_topic.get("category", "")
            # 同主题出现 weak_point <-> mastered 翻转或同分类更新时自动软覆盖，杜绝矛盾共存
            if (
                {existing_cat, cat} == {"weak_point", "mastered"}
                or existing_cat == cat
            ):
                conflict_target_id = existing_same_topic["memory_id"]

        if conflict_target_id:
            new_mem = store.replace_memory(
                uid=uid,
                target_memory_id=conflict_target_id,
                category=cat,
                topic=topic or active_by_id[conflict_target_id].get("topic", ""),
                content=content,
                importance=importance,
                source_run_id=source_run_id,
                db_path=db_path,
            )
            old = active_by_id.pop(conflict_target_id, None)
            if old:
                old_nt = _norm_topic(old.get("topic", ""))
                if old_nt in active_by_topic and active_by_topic[old_nt]["memory_id"] == conflict_target_id:
                    active_by_topic.pop(old_nt, None)
            active_by_id[new_mem["memory_id"]] = new_mem
            new_nt = _norm_topic(new_mem["topic"])
            if new_nt:
                active_by_topic[new_nt] = new_mem
            written_ids.append(new_mem["memory_id"])
            updated += 1
        else:
            new_mem = store.add_memory(
                uid=uid,
                category=cat,
                topic=topic,
                content=content,
                importance=importance,
                source_run_id=source_run_id,
                db_path=db_path,
            )
            active_by_id[new_mem["memory_id"]] = new_mem
            if nt:
                active_by_topic[nt] = new_mem
            written_ids.append(new_mem["memory_id"])
            added += 1

    return {
        "added": added,
        "updated": updated,
        "deleted": deleted,
        "noop": noop,
        "written_ids": written_ids,
    }


async def extract_and_merge_memories(
    *,
    uid: str,
    query: str,
    answer: str,
    category: str = "all",
    source_run_id: str = "",
    fast_provider: Any | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """调用快模型抽取本轮学习者记忆并执行软覆盖冲突合并（fail-open，不抛出阻塞主链路）。"""
    if not uid or not has_memory_worthy_signal(query, answer):
        return {"skipped": True, "added": 0, "updated": 0, "deleted": 0, "noop": 0}

    existing = store.list_memories(uid, include_superseded=False, limit=30, db_path=db_path)
    existing_lines = [
        f"- id={m['memory_id']} | category={m['category']} | topic={m['topic']} | importance={m['importance']} | content={m['content']}"
        for m in existing
    ]
    existing_block = "\n".join(existing_lines) if existing_lines else "（当前暂无活跃长期记忆）"

    user_msg = (
        f"<existing_memories>\n{existing_block}\n</existing_memories>\n\n"
        f"<current_turn category=\"{category}\">\n"
        f"用户提问：{query[:600]}\n"
        f"导师回复摘要：{(answer or '')[:700]}\n"
        "</current_turn>\n"
        "请判断本轮是否需要新增、更新（软覆盖冲突）或删除学习者长期记忆，仅输出严格 JSON。"
    )
    messages = [
        {"role": "system", "content": _EXTRACT_SYSTEM},
        {"role": "user", "content": user_msg},
    ]

    try:
        turn = await call_fast_llm(messages, fast_provider=fast_provider, timeout_sec=12.0)
        ops = parse_memory_operations_json(turn.content)
        if not ops:
            return {"skipped": False, "added": 0, "updated": 0, "deleted": 0, "noop": 1}
        summary = apply_memory_operations(uid, ops, source_run_id=source_run_id, db_path=db_path)
        log.info("M4 长期记忆合并完成 uid=%s run=%s summary=%s", uid, source_run_id, summary)
        return {"skipped": False, **summary}
    except Exception as exc:
        log.warning("M4 后台记忆抽取失败（已 fail-open 忽略）：%s", exc)
        return {"skipped": False, "error": str(exc), "added": 0, "updated": 0, "deleted": 0, "noop": 0}


def schedule_memory_extraction(
    *,
    uid: str,
    query: str,
    answer: str,
    category: str = "all",
    source_run_id: str = "",
    fast_provider: Any | None = None,
    db_path: str | Path | None = None,
) -> asyncio.Task[dict[str, Any]] | None:
    """将长期记忆抽取丢进后台 asyncio.Task（零阻塞 SSE 主响应，并保持强引用防 GC 提前取消）。"""
    if not uid or not has_memory_worthy_signal(query, answer):
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(
        extract_and_merge_memories(
            uid=uid,
            query=query,
            answer=answer,
            category=category,
            source_run_id=source_run_id,
            fast_provider=fast_provider,
            db_path=db_path,
        )
    )
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task
