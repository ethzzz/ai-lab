"""Study Copilot 用户侧运行记录持久化（落在 data/ai-lab.db，按 uid 严格隔离）。"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

_lock = threading.Lock()


def _resolve_db_path(db_path: str | Path | None) -> str:
    if db_path is not None:
        return str(db_path)
    from ..config import get_settings

    return get_settings().db_path


@contextlib.contextmanager
def _connect(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    target = _resolve_db_path(db_path)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db(db_path: str | Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS study_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL DEFAULT '',
                query TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'all',
                retrieval_mode TEXT NOT NULL DEFAULT 'bm25',
                grounded INTEGER NOT NULL DEFAULT 1,
                steps_json TEXT NOT NULL DEFAULT '[]',
                citations_json TEXT NOT NULL DEFAULT '[]',
                answer TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'completed',
                ttft_ms INTEGER NOT NULL DEFAULT 0,
                total_ms INTEGER NOT NULL DEFAULT 0,
                usage_json TEXT NOT NULL DEFAULT '{}',
                model TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_study_runs_uid_id ON study_runs(uid, id DESC);
            """
        )


def create_run(
    *,
    uid: str,
    query: str,
    category: str,
    retrieval_mode: str,
    grounded: bool,
    steps: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    answer: str,
    status: str,
    ttft_ms: int,
    total_ms: int,
    usage: dict[str, Any],
    model: str,
    db_path: str | Path | None = None,
) -> int:
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO study_runs (
                uid, query, category, retrieval_mode, grounded,
                steps_json, citations_json, answer, status,
                ttft_ms, total_ms, usage_json, model, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                query[:1000],
                category[:80],
                retrieval_mode[:32],
                1 if grounded else 0,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(citations, ensure_ascii=False),
                answer,
                status,
                int(ttft_ms),
                int(total_ms),
                json.dumps(usage, ensure_ascii=False),
                model,
                _now(),
            ),
        )
        return int(cur.lastrowid)


def list_runs(uid: str, limit: int = 80, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    with _lock, _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, query, category, retrieval_mode, grounded, status,
                   ttft_ms, total_ms, model, created_at
            FROM study_runs
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (uid, max(1, min(limit, 200))),
        ).fetchall()
    return [dict(r) for r in rows]


def get_run(rid: int, uid: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with _lock, _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, answer, status,
                   ttft_ms, total_ms, usage_json, model, created_at
            FROM study_runs
            WHERE id = ? AND uid = ?
            """,
            (rid, uid),
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    for src, dst, default in (
        ("steps_json", "steps", []),
        ("citations_json", "citations", []),
        ("usage_json", "usage", {}),
    ):
        try:
            d[dst] = json.loads(d.pop(src) or json.dumps(default))
        except Exception:
            d[dst] = default
    d["grounded"] = bool(d.get("grounded"))
    return d


def delete_run(rid: int, uid: str, db_path: str | Path | None = None) -> bool:
    with _lock, _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM study_runs WHERE id = ? AND uid = ?", (rid, uid))
        return cur.rowcount > 0
