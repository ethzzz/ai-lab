"""SQLite 持久化层：会话（sessions）与消息（messages），启动时幂等建表。"""
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .config import get_settings

_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(get_settings().db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl_tail: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_tail}")


def init_db() -> None:
    path = Path(get_settings().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, _connect() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

        -- 每日额度账本：uid='*' 是全站汇总行；请求在开始时预占，token 在结束后累加
        CREATE TABLE IF NOT EXISTS llm_usage_daily (
            day TEXT NOT NULL,
            uid TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (day, uid)
        );
        """)
        _ensure_column(conn, "sessions", "uid", "TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_uid_updated ON sessions(uid, updated_at DESC)")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def create_session(uid: str, title: str = "") -> dict:
    now = _now()
    with _lock, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO sessions (uid, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (uid, title, now, now),
        )
        return {"id": cur.lastrowid, "title": title, "created_at": now, "updated_at": now}


def list_sessions(uid: str) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at FROM sessions WHERE uid = ? ORDER BY updated_at DESC LIMIT 100",
            (uid,),
        ).fetchall()
        return [dict(r) for r in rows]


def session_exists(sid: int, uid: str) -> bool:
    with _lock, _connect() as conn:
        return conn.execute("SELECT 1 FROM sessions WHERE id = ? AND uid = ?", (sid, uid)).fetchone() is not None


def rename_session(sid: int, uid: str, title: str) -> bool:
    with _lock, _connect() as conn:
        cur = conn.execute("UPDATE sessions SET title = ? WHERE id = ? AND uid = ?", (title, sid, uid))
        return cur.rowcount > 0


def delete_session(sid: int, uid: str) -> bool:
    with _lock, _connect() as conn:
        deleted = conn.execute("DELETE FROM sessions WHERE id = ? AND uid = ?", (sid, uid))
        if not deleted.rowcount:
            return False
        conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
        return True


def delete_sessions(sids: list[int], uid: str) -> int:
    """批量删除属于当前用户的会话及对应消息，返回实际删除的会话数。"""
    unique_ids = list(dict.fromkeys(sids))
    if not unique_ids:
        return 0
    placeholders = ",".join("?" for _ in unique_ids)
    with _lock, _connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM sessions WHERE uid = ? AND id IN ({placeholders})",
            (uid, *unique_ids),
        ).fetchall()
        owned = [int(r["id"]) for r in rows]
        if not owned:
            return 0
        owned_ph = ",".join("?" for _ in owned)
        conn.execute(f"DELETE FROM messages WHERE session_id IN ({owned_ph})", owned)
        conn.execute(f"DELETE FROM sessions WHERE uid = ? AND id IN ({owned_ph})", (uid, *owned))
        return len(owned)


def get_sessions_with_messages(sids: list[int], uid: str) -> list[dict]:
    """按给定会话 ID 批量导出当前用户的会话及其消息列表（按 updated_at 倒序）。"""
    unique_ids = list(dict.fromkeys(sids))
    if not unique_ids:
        return []
    placeholders = ",".join("?" for _ in unique_ids)
    with _lock, _connect() as conn:
        sess_rows = conn.execute(
            f"SELECT id, title, created_at, updated_at FROM sessions "
            f"WHERE uid = ? AND id IN ({placeholders}) ORDER BY updated_at DESC",
            (uid, *unique_ids),
        ).fetchall()
        if not sess_rows:
            return []
        owned = [int(r["id"]) for r in sess_rows]
        owned_ph = ",".join("?" for _ in owned)
        msg_rows = conn.execute(
            f"SELECT session_id, role, content, created_at FROM messages "
            f"WHERE session_id IN ({owned_ph}) ORDER BY id",
            owned,
        ).fetchall()
        by_sid: dict[int, list[dict]] = {sid: [] for sid in owned}
        for m in msg_rows:
            by_sid[int(m["session_id"])].append(
                {"role": m["role"], "content": m["content"], "created_at": m["created_at"]}
            )
        return [
            {
                "id": int(s["id"]),
                "title": s["title"] or "新会话",
                "created_at": s["created_at"],
                "updated_at": s["updated_at"],
                "messages": by_sid[int(s["id"])],
            }
            for s in sess_rows
        ]


def get_messages(sid: int, uid: str) -> list[dict]:
    with _lock, _connect() as conn:
        rows = conn.execute(
            "SELECT m.role, m.content FROM messages AS m JOIN sessions AS s ON s.id = m.session_id "
            "WHERE s.id = ? AND s.uid = ? ORDER BY m.id",
            (sid, uid),
        ).fetchall()
        return [dict(r) for r in rows]


def add_message(sid: int, uid: str, role: str, content: str) -> bool:
    with _lock, _connect() as conn:
        result = conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at) "
            "SELECT id, ?, ?, ? FROM sessions WHERE id = ? AND uid = ?",
            (role, content, _now(), sid, uid),
        )
        return result.rowcount > 0


def touch_session(sid: int, uid: str, title_if_empty: str = "") -> None:
    """刷新 updated_at；标题为空时用首条消息截断自动命名。"""
    with _lock, _connect() as conn:
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ? AND uid = ?", (_now(), sid, uid))
        if title_if_empty:
            conn.execute(
                "UPDATE sessions SET title = ? WHERE id = ? AND uid = ? AND title = ''",
                (title_if_empty[:30], sid, uid),
            )


# ==================== 每日 LLM 额度 ====================

GLOBAL_UID = "*"


def _usage_row(conn: sqlite3.Connection, day: str, uid: str) -> dict:
    row = conn.execute(
        "SELECT requests, prompt_tokens, completion_tokens, total_tokens"
        " FROM llm_usage_daily WHERE day = ? AND uid = ?",
        (day, uid),
    ).fetchone()
    if row is None:
        return {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return dict(row)


def usage_snapshot(day: str, uid: str) -> dict:
    """当前用户与全站今天的用量（只读）。"""
    with _lock, _connect() as conn:
        return {"user": _usage_row(conn, day, uid), "global": _usage_row(conn, day, GLOBAL_UID)}


def reserve_request(day: str, uid: str, per_user_limit: int, global_limit: int) -> dict:
    """
    预占一次请求。检查和自增在同一把进程锁内完成，避免并发放行超额。

    返回 {"ok": True, user, global} 或 {"ok": False, scope, used, limit}。
    limit <= 0 视为该维度不限制。
    """
    with _lock, _connect() as conn:
        user = _usage_row(conn, day, uid)
        glob = _usage_row(conn, day, GLOBAL_UID)
        if per_user_limit > 0 and user["requests"] >= per_user_limit:
            return {"ok": False, "scope": "user", "used": user["requests"], "limit": per_user_limit}
        if global_limit > 0 and glob["requests"] >= global_limit:
            return {"ok": False, "scope": "global", "used": glob["requests"], "limit": global_limit}
        _bump(conn, day, uid, requests=1)
        _bump(conn, day, GLOBAL_UID, requests=1)
        return {"ok": True, "user": user["requests"] + 1, "global": glob["requests"] + 1}


def add_tokens(day: str, uid: str, prompt: int, completion: int, total: int) -> None:
    """请求结束后累加 token（用户 + 全站各记一份）。"""
    with _lock, _connect() as conn:
        _bump(conn, day, uid, prompt=prompt, completion=completion, total=total)
        _bump(conn, day, GLOBAL_UID, prompt=prompt, completion=completion, total=total)


def _bump(
    conn: sqlite3.Connection,
    day: str,
    uid: str,
    requests: int = 0,
    prompt: int = 0,
    completion: int = 0,
    total: int = 0,
) -> None:
    now = _now()
    conn.execute(
        """
        INSERT INTO llm_usage_daily
            (day, uid, requests, prompt_tokens, completion_tokens, total_tokens, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(day, uid) DO UPDATE SET
            requests = requests + excluded.requests,
            prompt_tokens = prompt_tokens + excluded.prompt_tokens,
            completion_tokens = completion_tokens + excluded.completion_tokens,
            total_tokens = total_tokens + excluded.total_tokens,
            updated_at = excluded.updated_at
        """,
        (day, uid, requests, prompt, completion, total, now),
    )
