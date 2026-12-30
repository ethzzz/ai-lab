"""NoteLab 统一记忆库（notelab.memory.v1）LWW + 墓碑安全合并纯函数层。

逐条对齐 `notelab-c/packages/shared/syncStore.ts` 与 `features/home/lib/memory.ts` 的四条不变量：
1. 同步语义永远是 pull → merge → push（整库合并），绝不允许用新增闪卡直接覆盖云端整库；
2. 归并逻辑键为 `f"{kind}:{title}"`，绝不按设备生成的随机 `id` 归并；
3. 合并优先级：墓碑优先（当 local 与 remote 双方 updatedAt 均 <= tombstone.at 时丢弃；若新写入时间 > tombstone.at 则视为删后重建予以保留）→ 同 key 取 updatedAt 较大者 → 同时间取 incoming/local 固定策略；
4. 云端 `c_game_save.data_json` 在 GET 响应中是 TEXT 字符串，反序列化失败必须显式抛错，绝不吞错当空库覆盖。
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any

TOMBSTONE_TTL_MS = 180 * 24 * 60 * 60 * 1000
TOMBSTONE_MAX = 1000
PAYLOAD_VERSION = 2


class CorruptedCloudMemoryError(ValueError):
    """云端 memory 存档 JSON 损坏，阻断写入以防把有效数据当空库覆盖。"""


def key_of(item: dict[str, Any]) -> str:
    return f"{item.get('kind', '')}:{item.get('title', '')}"


def _base36(n: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n <= 0:
        return "0"
    out: list[str] = []
    while n:
        n, r = divmod(n, 36)
        out.append(chars[r])
    return "".join(reversed(out))


def new_memory_id(now_ms: int | None = None) -> str:
    ts = now_ms if now_ms is not None else int(time.time() * 1000)
    return f"sc-{_base36(ts)}{secrets.token_hex(3)}"


def normalize_cloud_data(raw: Any) -> dict[str, list[dict[str, Any]]]:
    """解析 `/api/c/game/save?game=memory` 返回的 `data` 字段（支持 null / JSON 字符串 / dict）。"""
    data = raw
    if isinstance(raw, str):
        if not raw.strip():
            return {"items": [], "tombstones": []}
        try:
            data = json.loads(raw)
        except Exception as e:
            raise CorruptedCloudMemoryError(f"云端 memory 存档 JSON 无法解析，已拒绝覆盖：{e}") from e
    if data is None:
        return {"items": [], "tombstones": []}
    if not isinstance(data, dict):
        raise CorruptedCloudMemoryError("云端 memory 存档结构非 JSON 对象，已拒绝覆盖")

    raw_items = data.get("items")
    raw_tombs = data.get("tombstones")
    items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
    tombstones = [t for t in raw_tombs if isinstance(t, dict) and isinstance(t.get("key"), str)] if isinstance(raw_tombs, list) else []
    return {"items": items, "tombstones": tombstones}


def prune_tombstones(
    tombstones: list[dict[str, Any]],
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    cutoff = now - TOMBSTONE_TTL_MS
    fresh = [
        {"key": str(t["key"]), "at": int(t.get("at") or 0)}
        for t in tombstones
        if isinstance(t, dict) and isinstance(t.get("key"), str) and int(t.get("at") or 0) >= cutoff
    ]
    if len(fresh) <= TOMBSTONE_MAX:
        return sorted(fresh, key=lambda x: x["key"])
    fresh.sort(key=lambda x: x["at"], reverse=True)
    return sorted(fresh[:TOMBSTONE_MAX], key=lambda x: x["key"])


def merge_memory(
    incoming_items: list[dict[str, Any]],
    remote_items: list[dict[str, Any]],
    tombstones: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """纯函数 LWW + 墓碑双向合并（与 `syncStore.ts:merge` 语义逐条等价）。"""
    tomb_map: dict[str, int] = {}
    for t in tombstones or []:
        if not isinstance(t, dict) or not isinstance(t.get("key"), str):
            continue
        k = t["key"]
        at = int(t.get("at") or 0)
        if k not in tomb_map or at > tomb_map[k]:
            tomb_map[k] = at

    def max_at(items: list[dict[str, Any]], key: str) -> int:
        m = 0
        for it in items:
            if key_of(it) == key:
                u = int(it.get("updatedAt") or 0)
                if u > m:
                    m = u
        return m

    # 先 incoming（新批准写入）后 remote（云端存量）：同 updatedAt 时 incoming 胜
    by_key: dict[str, dict[str, Any]] = {}
    for it in incoming_items:
        k = key_of(it)
        u = int(it.get("updatedAt") or 0)
        prev = by_key.get(k)
        if prev is None or u > int(prev.get("updatedAt") or 0):
            by_key[k] = dict(it)

    for it in remote_items:
        k = key_of(it)
        u = int(it.get("updatedAt") or 0)
        prev = by_key.get(k)
        if prev is None or u > int(prev.get("updatedAt") or 0):
            by_key[k] = dict(it)

    merged_items: list[dict[str, Any]] = []
    for k, it in by_key.items():
        t_at = tomb_map.get(k)
        if t_at is not None and max_at(incoming_items, k) <= t_at and max_at(remote_items, k) <= t_at:
            continue
        merged_items.append(it)

    # 稳定排序：updatedAt 降序，同时间按逻辑键升序
    merged_items.sort(key=lambda x: (-int(x.get("updatedAt") or 0), key_of(x)))
    merged_tombs = sorted(
        [{"key": k, "at": at} for k, at in tomb_map.items()],
        key=lambda x: x["key"],
    )
    return {"items": merged_items, "tombstones": merged_tombs}


def normalize_flashcard_drafts(raw_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清洗并校验模型或人工编辑提交的闪卡草案列表（1~8 张）。"""
    out: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for raw in raw_cards[:8]:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()[:80]
        question = str(raw.get("question") or "").strip()[:400]
        answer = str(raw.get("answer") or "").strip()[:1200]
        body = str(raw.get("body") or "").strip()[:1600]
        if not title:
            continue
        if not body:
            if not answer and not question:
                continue
            body = f"Q：{question or title}\nA：{answer}" if answer else f"Q：{title}\nA：{question}"
        if title.lower() in seen_titles:
            continue
        seen_titles.add(title.lower())
        raw_tags = raw.get("tags") or []
        if isinstance(raw_tags, str):
            tags = [t.strip()[:24] for t in raw_tags.replace("，", ",").split(",") if t.strip()]
        elif isinstance(raw_tags, list):
            tags = [str(t).strip()[:24] for t in raw_tags if str(t).strip()]
        else:
            tags = []
        if "伴学AI" not in tags:
            tags.append("伴学AI")
        source_url = str(raw.get("source_url") or raw.get("sourceUrl") or "").strip()[:200]
        out.append(
            {
                "title": title,
                "question": question or title,
                "answer": answer,
                "body": body,
                "tags": tags[:6],
                "source_url": source_url,
            }
        )
    return out


def build_flashcard_memory_items(
    drafts: list[dict[str, Any]],
    *,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """将已审批的闪卡草案转换为与 `notelab.memory.v1` 100% 兼容的 MemoryItem 列表。"""
    ts = now_ms if now_ms is not None else int(time.time() * 1000)
    clean = normalize_flashcard_drafts(drafts)
    items: list[dict[str, Any]] = []
    for idx, card in enumerate(clean):
        t = ts + idx  # 微小递增确保同批多张卡稳定保序
        extra: dict[str, Any] = {"source": "study-copilot"}
        if card["source_url"]:
            extra["sourceUrl"] = card["source_url"]
        items.append(
            {
                "id": new_memory_id(t),
                "kind": "flashcard",
                "title": card["title"],
                "body": card["body"],
                "tags": card["tags"],
                "createdAt": t,
                "updatedAt": t,
                "extra": extra,
                "seeded": False,
            }
        )
    return items
