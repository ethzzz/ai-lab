"""Agent 运行轨迹持久化：agent_runs 表（与会话同库 data/ai-lab.db，按 uid 严格隔离）。"""
import json
import sqlite3
import threading
from datetime import datetime
from typing import Any

from ..config import get_settings

_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(get_settings().db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _lock, _connect() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT NOT NULL DEFAULT '',
            task TEXT NOT NULL DEFAULT '',
            system_prompt TEXT NOT NULL DEFAULT '',
            enabled_tools_json TEXT NOT NULL DEFAULT '[]',
            steps_json TEXT NOT NULL DEFAULT '[]',
            answer TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'done',
            steps_count INTEGER NOT NULL DEFAULT 0,
            tool_calls_count INTEGER NOT NULL DEFAULT 0,
            total_ms INTEGER NOT NULL DEFAULT 0,
            usage_json TEXT NOT NULL DEFAULT '{}',
            model TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_uid_id ON agent_runs(uid, id DESC)")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def create(
    uid: str,
    task: str,
    system_prompt: str,
    enabled_tools: list[str],
    steps: list[dict[str, Any]],
    answer: str,
    status: str,
    steps_count: int,
    tool_calls_count: int,
    total_ms: int,
    usage: dict[str, int],
    model: str,
) -> int:
    with _lock, _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO agent_runs (
                uid, task, system_prompt, enabled_tools_json, steps_json,
                answer, status, steps_count, tool_calls_count, total_ms,
                usage_json, model, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                task[:1000],
                system_prompt[:2000],
                json.dumps(enabled_tools, ensure_ascii=False),
                json.dumps(steps, ensure_ascii=False),
                answer,
                status,
                steps_count,
                tool_calls_count,
                total_ms,
                json.dumps(usage, ensure_ascii=False),
                model,
                _now(),
            ),
        )
        return int(cur.lastrowid)


def list_items(uid: str) -> list[dict[str, Any]]:
    """当前用户的历史运行列表（新到旧，最多 100 条）。"""
    with _lock, _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, task, status, steps_count, tool_calls_count, total_ms, model, created_at
            FROM agent_runs
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT 100
            """,
            (uid,),
        ).fetchall()
    return [dict(r) for r in rows]


def get(rid: int, uid: str) -> dict[str, Any] | None:
    """读取单次运行详情（展开 steps / enabled_tools / usage）。"""
    with _lock, _connect() as conn:
        row = conn.execute(
            """
            SELECT id, task, system_prompt, enabled_tools_json, steps_json,
                   answer, status, steps_count, tool_calls_count, total_ms,
                   usage_json, model, created_at
            FROM agent_runs
            WHERE id = ? AND uid = ?
            """,
            (rid, uid),
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["enabled_tools"] = json.loads(d.pop("enabled_tools_json") or "[]")
    except Exception:
        d.pop("enabled_tools_json", None)
        d["enabled_tools"] = []
    try:
        d["steps"] = json.loads(d.pop("steps_json") or "[]")
    except Exception:
        d.pop("steps_json", None)
        d["steps"] = []
    try:
        d["usage"] = json.loads(d.pop("usage_json") or "{}")
    except Exception:
        d.pop("usage_json", None)
        d["usage"] = {}
    return d


def delete(rid: int, uid: str) -> None:
    with _lock, _connect() as conn:
        conn.execute("DELETE FROM agent_runs WHERE id = ? AND uid = ?", (rid, uid))
