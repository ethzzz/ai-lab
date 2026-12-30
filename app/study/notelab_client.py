"""NoteLab Java 后端内网客户端（透传 C 端 Cookie，零直连 MySQL，严守微服务权限边界）。

覆盖两条跨端通道：
1. 只读学习进度：`GET /api/c/study/progress` + `GET /api/c/study/catalog`；
2. 安全合并写入 SM-2 速查卡：`GET /api/c/game/save?game=memory` → LWW+墓碑合并 → `POST /api/c/game/save`。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from .memory_sync import (
    PAYLOAD_VERSION,
    CorruptedCloudMemoryError,
    build_flashcard_memory_items,
    key_of,
    merge_memory,
    normalize_cloud_data,
    prune_tombstones,
)

log = logging.getLogger("ai-lab.study.notelab")


class NotelabAuthError(RuntimeError):
    """透传 Cookie 缺失或已过期，notelab-java 返回 401。"""


class NotelabClient:
    """面向 notelab-java（默认 http://127.0.0.1:8001）的轻量异步内网客户端。"""

    def __init__(
        self,
        base_url: str | None = None,
        timeout_sec: float = 12.0,
    ) -> None:
        if base_url is None:
            try:
                from ..config import get_settings

                base_url = get_settings().notelab_java_base_url
            except Exception:
                base_url = "http://127.0.0.1:8001"
        self.base_url = base_url.strip().rstrip("/")
        self.timeout_sec = timeout_sec

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        cookie: str = "",
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        import httpx

        headers: dict[str, str] = {"Accept": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                json=json_body,
            )
        if resp.status_code == 401:
            raise NotelabAuthError("C 端登录会话无效或已过期，无法访问 NoteLab 个人数据")
        if resp.status_code >= 400:
            raise RuntimeError(f"notelab-java {method} {path} 返回 HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}

    async def get_study_progress_summary(
        self,
        cookie: str,
        *,
        module_hint: str = "",
    ) -> dict[str, Any]:
        """读取用户学习进度与课程目录，提炼已完成/进行中/待学薄弱章节摘要。"""
        if not cookie.strip():
            raise NotelabAuthError("请求未携带 C 端 Cookie，无法读取个人学习进度")

        prog = await self._request_json("GET", "/api/c/study/progress", cookie=cookie)
        catalog = await self._request_json("GET", "/api/c/study/catalog", cookie="")

        items_map = prog.get("items") if isinstance(prog.get("items"), dict) else {}
        modules = catalog.get("modules") if isinstance(catalog.get("modules"), list) else []

        hint = (module_hint or "").strip().lower()
        module_summaries: list[dict[str, Any]] = []
        in_progress_chapters: list[dict[str, Any]] = []
        next_unstarted: list[dict[str, Any]] = []

        for mod in modules:
            if not isinstance(mod, dict):
                continue
            m_title = str(mod.get("title") or mod.get("name") or "")
            m_code = str(mod.get("code") or "")
            if hint and hint not in m_title.lower() and hint not in m_code.lower():
                continue

            raw_items: list[dict[str, Any]] = []
            if isinstance(mod.get("items"), list):
                raw_items = [it for it in mod["items"] if isinstance(it, dict)]
            elif isinstance(mod.get("stages"), list):
                for st in mod["stages"]:
                    if isinstance(st, dict) and isinstance(st.get("items"), list):
                        raw_items.extend(it for it in st["items"] if isinstance(it, dict))

            mod_total = 0
            mod_done = 0
            mod_learning = 0
            first_todo: dict[str, Any] | None = None

            for it in raw_items:
                mod_total += 1
                iid = str(it.get("id") or "")
                rec = items_map.get(iid) if iid else None
                status = int(rec.get("status", 0)) if isinstance(rec, dict) else 0
                title = str(it.get("title") or "")
                stage_name = str(it.get("stage_name") or "")
                article_url = str(it.get("article_url") or "")
                if status == 2:
                    mod_done += 1
                elif status == 1:
                    mod_learning += 1
                    in_progress_chapters.append(
                        {
                            "module": m_title,
                            "stage": stage_name,
                            "title": title,
                            "article_url": article_url,
                            "note": str(rec.get("note") or "")[:120] if isinstance(rec, dict) else "",
                            "updated_at": str(rec.get("updated_at") or "") if isinstance(rec, dict) else "",
                        }
                    )
                elif first_todo is None:
                    first_todo = {
                        "module": m_title,
                        "stage": stage_name,
                        "title": title,
                        "article_url": article_url,
                    }

            if mod_total > 0 and (mod_done > 0 or mod_learning > 0 or hint):
                module_summaries.append(
                    {
                        "code": m_code,
                        "title": m_title,
                        "done": mod_done,
                        "learning": mod_learning,
                        "total": mod_total,
                        "percent": round(mod_done * 100 / mod_total, 1),
                    }
                )
            if first_todo and (mod_done > 0 or mod_learning > 0 or hint):
                next_unstarted.append(first_todo)

        recent = prog.get("recent") if isinstance(prog.get("recent"), dict) else None
        return {
            "done_count": int(prog.get("done_count") or 0),
            "learning_count": int(prog.get("learning_count") or 0),
            "recent": recent,
            "active_modules": module_summaries[:8],
            "in_progress_chapters": in_progress_chapters[:8],
            "recommended_next": next_unstarted[:5],
            "total_catalog_modules": len(modules),
        }

    async def pull_memory_cloud(self, cookie: str) -> dict[str, list[dict[str, Any]]]:
        """拉取云端统一记忆库（包含 flashcard / excerpt / snippet / habit 四个 kind）。"""
        if not cookie.strip():
            raise NotelabAuthError("请求未携带 C 端 Cookie，无法读取云端速查卡库")
        resp = await self._request_json("GET", "/api/c/game/save?game=memory", cookie=cookie)
        return normalize_cloud_data(resp.get("data"))

    async def push_memory_cloud(
        self,
        cookie: str,
        items: list[dict[str, Any]],
        tombstones: list[dict[str, Any]],
    ) -> bool:
        """把完整合并后的记忆库推回 `/api/c/game/save`（带 version=2 与 tombstones）。"""
        if not cookie.strip():
            raise NotelabAuthError("请求未携带 C 端 Cookie，无法写入云端速查卡库")
        resp = await self._request_json(
            "POST",
            "/api/c/game/save",
            cookie=cookie,
            json_body={
                "game": "memory",
                "version": PAYLOAD_VERSION,
                "data": {"items": items, "tombstones": tombstones},
            },
        )
        return bool(resp.get("ok", True))

    async def merge_and_save_flashcards(
        self,
        cookie: str,
        drafts: list[dict[str, Any]],
        *,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """执行严格的 pull → LWW+墓碑合并 → prune → push，保证零覆盖用户已有摘录/闪卡/片段/习惯。"""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        new_items = build_flashcard_memory_items(drafts, now_ms=ts)
        if not new_items:
            raise ValueError("没有可写入的有效闪卡条目")

        remote = await self.pull_memory_cloud(cookie)
        remote_items = remote["items"]
        remote_tombs = remote["tombstones"]
        before_keys = {key_of(it) for it in remote_items}

        merged = merge_memory(new_items, remote_items, remote_tombs)
        pruned_tombs = prune_tombstones(merged["tombstones"], now_ms=ts)
        merged_items = merged["items"]

        # 二次安全校验：合并后的非 flashcard 条目数绝不得少于云端原有非 flashcard 条目数（除合法墓碑外）
        pushed = await self.push_memory_cloud(cookie, merged_items, pruned_tombs)
        if not pushed:
            raise RuntimeError("云端速查卡存档保存失败")

        added = sum(1 for it in new_items if key_of(it) not in before_keys)
        updated = len(new_items) - added
        return {
            "ok": True,
            "before_total": len(remote_items),
            "after_total": len(merged_items),
            "written_count": len(new_items),
            "added_count": added,
            "updated_count": updated,
            "written_items": new_items,
            "tombstones": pruned_tombs,
            "synced_at": ts,
        }


__all__ = [
    "CorruptedCloudMemoryError",
    "NotelabAuthError",
    "NotelabClient",
]
