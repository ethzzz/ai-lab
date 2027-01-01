"""Study Copilot 用户侧运行记录、HITL 乐观锁状态机、幂等执行表与评测结果持久化（data/ai-lab.db）。"""
from __future__ import annotations

import contextlib
import hashlib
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
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_columns(conn: sqlite3.Connection, table: str, cols: list[tuple[str, str]]) -> None:
    existing = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, ddl in cols:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def init_db(db_path: str | Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS study_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_uuid TEXT NOT NULL DEFAULT '',
                thread_id TEXT NOT NULL DEFAULT '',
                uid TEXT NOT NULL DEFAULT '',
                query TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'all',
                retrieval_mode TEXT NOT NULL DEFAULT 'bm25',
                grounded INTEGER NOT NULL DEFAULT 1,
                steps_json TEXT NOT NULL DEFAULT '[]',
                citations_json TEXT NOT NULL DEFAULT '[]',
                tool_calls_json TEXT NOT NULL DEFAULT '[]',
                quizzes_json TEXT NOT NULL DEFAULT '[]',
                pending_approval_json TEXT NOT NULL DEFAULT '',
                answer TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'completed',
                version INTEGER NOT NULL DEFAULT 1,
                ttft_ms INTEGER NOT NULL DEFAULT 0,
                total_ms INTEGER NOT NULL DEFAULT 0,
                usage_json TEXT NOT NULL DEFAULT '{}',
                model TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_study_runs_uid_id ON study_runs(uid, id DESC);

            CREATE TABLE IF NOT EXISTS study_tool_executions (
                idempotency_key TEXT PRIMARY KEY,
                run_uuid TEXT NOT NULL DEFAULT '',
                uid TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                args_hash TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'running',
                result_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_study_tool_exec_run ON study_tool_executions(run_uuid, uid);

            CREATE TABLE IF NOT EXISTS study_eval_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL DEFAULT 'system',
                dataset_version TEXT NOT NULL DEFAULT '',
                config_json TEXT NOT NULL DEFAULT '{}',
                metrics_json TEXT NOT NULL DEFAULT '{}',
                details_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_study_eval_runs_id ON study_eval_runs(id DESC);

            CREATE TABLE IF NOT EXISTS study_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'all',
                chapter_context_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_study_sessions_uid_upd
                ON study_sessions(uid, updated_at DESC, id DESC);

            CREATE TABLE IF NOT EXISTS study_memories (
                memory_id TEXT PRIMARY KEY,
                uid TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'weak_point',
                topic TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                importance INTEGER NOT NULL DEFAULT 3,
                source_run_id TEXT NOT NULL DEFAULT '',
                valid_from TEXT NOT NULL,
                superseded_at TEXT NOT NULL DEFAULT '',
                superseded_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_study_memories_uid_active
                ON study_memories(uid, superseded_at, importance DESC, updated_at DESC);
            """
        )
        # 兼容老线上库平滑迁移：无损追加 M3/M4 列
        _ensure_columns(
            conn,
            "study_runs",
            [
                ("run_uuid", "TEXT NOT NULL DEFAULT ''"),
                ("thread_id", "TEXT NOT NULL DEFAULT ''"),
                ("tool_calls_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("quizzes_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("pending_approval_json", "TEXT NOT NULL DEFAULT ''"),
                ("version", "INTEGER NOT NULL DEFAULT 1"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
                ("cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("context_stats_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("session_id", "INTEGER NOT NULL DEFAULT 0"),
            ],
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_study_runs_uuid_uid ON study_runs(run_uuid, uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_study_runs_session ON study_runs(uid, session_id, id ASC)")
        # M5 平滑迁回历史记录：把早期 session_id=0 的单轮问答幂等包装成独立会话，零丢失
        orphans = conn.execute(
            """
            SELECT id, uid, query, category, created_at, updated_at
            FROM study_runs
            WHERE session_id = 0
            ORDER BY id ASC
            """
        ).fetchall()
        for r in orphans:
            title = (str(r["query"] or "").strip() or "历史伴学提问")[:60]
            created = str(r["created_at"] or _now())
            updated = str(r["updated_at"] or created)
            cur = conn.execute(
                """
                INSERT INTO study_sessions (uid, title, category, chapter_context_json, created_at, updated_at)
                VALUES (?, ?, ?, '{}', ?, ?)
                """,
                (str(r["uid"] or ""), title, str(r["category"] or "all")[:80], created, updated),
            )
            sid = int(cur.lastrowid)
            conn.execute("UPDATE study_runs SET session_id = ? WHERE id = ?", (sid, int(r["id"])))


def _decode_run_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for src, dst, default in (
        ("steps_json", "steps", []),
        ("citations_json", "citations", []),
        ("tool_calls_json", "tool_calls", []),
        ("quizzes_json", "quizzes", []),
        ("usage_json", "usage", {}),
        ("context_stats_json", "context_stats", {}),
    ):
        raw = d.pop(src, None)
        try:
            d[dst] = json.loads(raw) if raw else default
        except Exception:
            d[dst] = default
    raw_pa = d.pop("pending_approval_json", "")
    try:
        d["pending_approval"] = json.loads(raw_pa) if raw_pa else None
    except Exception:
        d["pending_approval"] = None
    d["grounded"] = bool(d.get("grounded"))
    d["version"] = int(d.get("version") or 1)
    d["session_id"] = int(d.get("session_id") or 0)
    d["cached_tokens"] = int(d.get("cached_tokens") or (d.get("usage") or {}).get("cached_tokens") or 0)
    return d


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
    run_uuid: str = "",
    thread_id: str = "",
    session_id: int = 0,
    tool_calls: list[dict[str, Any]] | None = None,
    quizzes: list[dict[str, Any]] | None = None,
    pending_approval: dict[str, Any] | None = None,
    context_stats: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> int:
    now = _now()
    cached_tokens = int((usage or {}).get("cached_tokens") or 0)
    sid = int(session_id or 0)
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO study_runs (
                run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens, context_stats_json,
                model, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_uuid[:64],
                thread_id[:96],
                sid,
                uid,
                query[:1000],
                category[:80],
                retrieval_mode[:32],
                1 if grounded else 0,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(citations, ensure_ascii=False),
                json.dumps(tool_calls or [], ensure_ascii=False),
                json.dumps(quizzes or [], ensure_ascii=False),
                json.dumps(pending_approval, ensure_ascii=False) if pending_approval else "",
                answer,
                status,
                int(ttft_ms),
                int(total_ms),
                json.dumps(usage, ensure_ascii=False),
                cached_tokens,
                json.dumps(context_stats or {}, ensure_ascii=False),
                model,
                now,
                now,
            ),
        )
        if sid > 0:
            conn.execute(
                "UPDATE study_sessions SET updated_at = ? WHERE id = ? AND uid = ?",
                (now, sid, uid),
            )
        return int(cur.lastrowid)


def get_run_by_uuid(run_uuid: str, uid: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with _lock, _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                   answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens,
                   context_stats_json, model, created_at, updated_at
            FROM study_runs
            WHERE run_uuid = ? AND uid = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (run_uuid, uid),
        ).fetchone()
    return _decode_run_row(row) if row is not None else None


def claim_approval_resume(
    run_uuid: str,
    uid: str,
    expected_version: int,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """乐观锁 CAS：原子将 `waiting_approval` 推进为 `resuming` 并递增 version，防并发双写。"""
    now = _now()
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE study_runs
            SET status = 'resuming', version = version + 1, updated_at = ?
            WHERE run_uuid = ? AND uid = ? AND status = 'waiting_approval' AND version = ?
            """,
            (now, run_uuid, uid, int(expected_version)),
        )
        if cur.rowcount != 1:
            return None
        row = conn.execute(
            """
            SELECT id, run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                   answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens,
                   context_stats_json, model, created_at, updated_at
            FROM study_runs
            WHERE run_uuid = ? AND uid = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (run_uuid, uid),
        ).fetchone()
    return _decode_run_row(row) if row is not None else None


def finalize_resumed_run(
    run_uuid: str,
    uid: str,
    *,
    status: str,
    steps: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    answer: str,
    total_ms: int,
    usage: dict[str, Any],
    pending_approval: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> None:
    now = _now()
    cached_tokens = int((usage or {}).get("cached_tokens") or 0)
    with _lock, _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE study_runs
            SET status = ?,
                steps_json = ?,
                tool_calls_json = ?,
                pending_approval_json = ?,
                answer = ?,
                total_ms = ?,
                usage_json = ?,
                cached_tokens = ?,
                updated_at = ?
            WHERE run_uuid = ? AND uid = ?
            """,
            (
                status,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(tool_calls, ensure_ascii=False),
                json.dumps(pending_approval, ensure_ascii=False) if pending_approval else "",
                answer,
                int(total_ms),
                json.dumps(usage, ensure_ascii=False),
                cached_tokens,
                now,
                run_uuid,
                uid,
            ),
        )


def list_runs(uid: str, limit: int = 80, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    with _lock, _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, run_uuid, session_id, query, category, retrieval_mode, grounded, status,
                   version, ttft_ms, total_ms, cached_tokens, model, created_at
            FROM study_runs
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (uid, max(1, min(limit, 200))),
        ).fetchall()
    return [dict(r) for r in rows]


def list_runs_detailed(uid: str, limit: int = 30, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """返回当前用户最近 N 条完整 Run 明细（供 M6 Trace 与成本诊断看板聚合）。"""
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                   answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens,
                   context_stats_json, model, created_at, updated_at
            FROM study_runs
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (uid, max(1, min(limit, 100))),
        ).fetchall()
    return [_decode_run_row(r) for r in rows]


def get_run(rid: int, uid: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with _lock, _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                   answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens,
                   context_stats_json, model, created_at, updated_at
            FROM study_runs
            WHERE id = ? AND uid = ?
            """,
            (rid, uid),
        ).fetchone()
    return _decode_run_row(row) if row is not None else None


def delete_run(rid: int, uid: str, db_path: str | Path | None = None) -> bool:
    with _lock, _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM study_runs WHERE id = ? AND uid = ?", (rid, uid))
        return cur.rowcount > 0


# ================= M5 伴学多会话持久化（支持多轮线程回放、批量清理与章节联动） =================

def _decode_session_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_ctx = d.pop("chapter_context_json", "")
    try:
        parsed = json.loads(raw_ctx) if raw_ctx else {}
        d["chapter_context"] = parsed if isinstance(parsed, dict) else {}
    except Exception:
        d["chapter_context"] = {}
    if "turns_count" in d:
        d["turns_count"] = int(d["turns_count"] or 0)
    if "has_pending_approval" in d:
        d["has_pending_approval"] = bool(d["has_pending_approval"])
    return d


def create_session(
    *,
    uid: str,
    title: str,
    category: str = "all",
    chapter_context: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    init_db(db_path)
    now = _now()
    clean_title = (title or "").strip()[:80] or "伴学对话"
    clean_cat = (category or "all").strip()[:80] or "all"
    ctx_obj = {k: v for k, v in (chapter_context or {}).items() if k != "excerpt" and v}
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO study_sessions (uid, title, category, chapter_context_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, clean_title, clean_cat, json.dumps(ctx_obj, ensure_ascii=False), now, now),
        )
        sid = int(cur.lastrowid)
    return {
        "id": sid,
        "uid": uid,
        "title": clean_title,
        "category": clean_cat,
        "chapter_context": ctx_obj,
        "turns_count": 0,
        "has_pending_approval": False,
        "created_at": now,
        "updated_at": now,
    }


def get_session(session_id: int, uid: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, uid, title, category, chapter_context_json, created_at, updated_at
            FROM study_sessions
            WHERE id = ? AND uid = ?
            """,
            (int(session_id), uid),
        ).fetchone()
    return _decode_session_row(row) if row is not None else None


def touch_session(
    session_id: int,
    uid: str,
    *,
    category: str | None = None,
    chapter_context: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> bool:
    init_db(db_path)
    now = _now()
    with _lock, _connect(db_path) as conn:
        if chapter_context:
            ctx_obj = {k: v for k, v in chapter_context.items() if k != "excerpt" and v}
            cur = conn.execute(
                """
                UPDATE study_sessions
                SET category = COALESCE(?, category),
                    chapter_context_json = ?,
                    updated_at = ?
                WHERE id = ? AND uid = ?
                """,
                (category[:80] if category else None, json.dumps(ctx_obj, ensure_ascii=False), now, int(session_id), uid),
            )
        else:
            cur = conn.execute(
                """
                UPDATE study_sessions
                SET category = COALESCE(?, category),
                    updated_at = ?
                WHERE id = ? AND uid = ?
                """,
                (category[:80] if category else None, now, int(session_id), uid),
            )
        return cur.rowcount > 0


def list_sessions(uid: str, limit: int = 80, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.uid, s.title, s.category, s.chapter_context_json, s.created_at, s.updated_at,
                   COUNT(r.id) AS turns_count,
                   SUM(CASE WHEN r.status = 'waiting_approval' THEN 1 ELSE 0 END) AS has_pending_approval
            FROM study_sessions s
            LEFT JOIN study_runs r ON r.session_id = s.id AND r.uid = s.uid
            WHERE s.uid = ?
            GROUP BY s.id
            ORDER BY s.updated_at DESC, s.id DESC
            LIMIT ?
            """,
            (uid, max(1, min(limit, 200))),
        ).fetchall()
    return [_decode_session_row(r) for r in rows]


def get_session_with_runs(session_id: int, uid: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        srow = conn.execute(
            """
            SELECT id, uid, title, category, chapter_context_json, created_at, updated_at
            FROM study_sessions
            WHERE id = ? AND uid = ?
            """,
            (int(session_id), uid),
        ).fetchone()
        if srow is None:
            return None
        rrows = conn.execute(
            """
            SELECT id, run_uuid, thread_id, session_id, uid, query, category, retrieval_mode, grounded,
                   steps_json, citations_json, tool_calls_json, quizzes_json, pending_approval_json,
                   answer, status, version, ttft_ms, total_ms, usage_json, cached_tokens,
                   context_stats_json, model, created_at, updated_at
            FROM study_runs
            WHERE session_id = ? AND uid = ?
            ORDER BY id ASC
            """,
            (int(session_id), uid),
        ).fetchall()
    session = _decode_session_row(srow)
    runs = [_decode_run_row(r) for r in rrows]
    session["runs"] = runs
    session["turns_count"] = len(runs)
    session["has_pending_approval"] = any(r.get("status") == "waiting_approval" for r in runs)
    return session


def delete_session(session_id: int, uid: str, db_path: str | Path | None = None) -> bool:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        conn.execute("DELETE FROM study_runs WHERE session_id = ? AND uid = ?", (int(session_id), uid))
        cur = conn.execute("DELETE FROM study_sessions WHERE id = ? AND uid = ?", (int(session_id), uid))
        return cur.rowcount > 0


def batch_delete_sessions(session_ids: list[int], uid: str, db_path: str | Path | None = None) -> int:
    init_db(db_path)
    clean_ids = sorted({int(x) for x in session_ids if isinstance(x, int) or str(x).isdigit()})[:100]
    if not clean_ids:
        return 0
    placeholders = ",".join("?" for _ in clean_ids)
    with _lock, _connect(db_path) as conn:
        conn.execute(
            f"DELETE FROM study_runs WHERE uid = ? AND session_id IN ({placeholders})",
            [uid, *clean_ids],
        )
        cur = conn.execute(
            f"DELETE FROM study_sessions WHERE uid = ? AND id IN ({placeholders})",
            [uid, *clean_ids],
        )
        return int(cur.rowcount)


# ================= M3 写工具幂等执行保护 =================

def hash_args(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def try_claim_tool_execution(
    *,
    idempotency_key: str,
    run_uuid: str,
    uid: str,
    tool_name: str,
    args_payload: Any,
    db_path: str | Path | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """原子争抢幂等键；返回 `(True, None)` 表示抢占成功，`(False, existing)` 表示重复请求。"""
    key = (idempotency_key or "").strip()[:120]
    if not key:
        raise ValueError("idempotency_key 不能为空")
    a_hash = hash_args(args_payload)
    now = _now()
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO study_tool_executions (
                idempotency_key, run_uuid, uid, tool_name, args_hash, status, result_json, created_at
            ) VALUES (?, ?, ?, ?, ?, 'running', '{}', ?)
            """,
            (key, run_uuid, uid, tool_name, a_hash, now),
        )
        if cur.rowcount == 1:
            return True, None
        row = conn.execute(
            "SELECT * FROM study_tool_executions WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
    if row is None:
        return False, None
    d = dict(row)
    try:
        d["result"] = json.loads(d.pop("result_json") or "{}")
    except Exception:
        d["result"] = {}
    return False, d


def finish_tool_execution(
    idempotency_key: str,
    *,
    status: str,
    result: dict[str, Any],
    db_path: str | Path | None = None,
) -> None:
    with _lock, _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE study_tool_executions
            SET status = ?, result_json = ?
            WHERE idempotency_key = ?
            """,
            (status, json.dumps(result, ensure_ascii=False), idempotency_key),
        )


def delete_tool_execution(idempotency_key: str, db_path: str | Path | None = None) -> None:
    """写工具因临时故障未实际完成且需要允许安全重试时释放幂等键。"""
    with _lock, _connect(db_path) as conn:
        conn.execute("DELETE FROM study_tool_executions WHERE idempotency_key = ?", (idempotency_key,))


# ================= M2 离线/在线黄金评测结果存储 =================

def save_eval_run(
    *,
    dataset_version: str,
    config: dict[str, Any],
    metrics: dict[str, Any],
    details: list[dict[str, Any]],
    uid: str = "system",
    db_path: str | Path | None = None,
) -> int:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO study_eval_runs (uid, dataset_version, config_json, metrics_json, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                dataset_version[:64],
                json.dumps(config, ensure_ascii=False),
                json.dumps(metrics, ensure_ascii=False),
                json.dumps(details, ensure_ascii=False),
                _now(),
            ),
        )
        return int(cur.lastrowid)


def _decode_eval_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for src, dst, default in (
        ("config_json", "config", {}),
        ("metrics_json", "metrics", {}),
        ("details_json", "details", []),
    ):
        try:
            d[dst] = json.loads(d.pop(src) or json.dumps(default))
        except Exception:
            d[dst] = default
    return d


def get_latest_eval_run(db_path: str | Path | None = None) -> dict[str, Any] | None:
    """获取最近一次 RAG 黄金评测结果（排除 M6 trajectory 专项行，确保 M2 基线面板零破坏）。"""
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, uid, dataset_version, config_json, metrics_json, details_json, created_at
            FROM study_eval_runs
            WHERE dataset_version NOT LIKE 'm6-%'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
    return _decode_eval_row(row) if row is not None else None


def list_eval_runs(limit: int = 10, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """列出最近 N 次所有评测历史（含 M2 RAG 基线与 M6 Trajectory/红蓝对抗报告）。"""
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, uid, dataset_version, config_json, metrics_json, details_json, created_at
            FROM study_eval_runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(limit, 50)),),
        ).fetchall()
    return [_decode_eval_row(r) for r in rows]


# ================= M4 学习者长期记忆持久化（软覆盖审计链 + uid 严格隔离） =================

VALID_MEMORY_CATEGORIES = frozenset({"weak_point", "mastered", "preference", "goal"})


def _normalize_mem_category(cat: str) -> str:
    c = (cat or "").strip().lower()
    return c if c in VALID_MEMORY_CATEGORIES else "weak_point"


def _clamp_importance(val: Any) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        n = 3
    return max(1, min(n, 5))


def list_memories(
    uid: str,
    *,
    include_superseded: bool = False,
    limit: int = 80,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        if include_superseded:
            rows = conn.execute(
                """
                SELECT memory_id, uid, category, topic, content, importance,
                       source_run_id, valid_from, superseded_at, superseded_by, updated_at
                FROM study_memories
                WHERE uid = ?
                ORDER BY (CASE WHEN superseded_at = '' THEN 0 ELSE 1 END) ASC,
                         importance DESC, updated_at DESC
                LIMIT ?
                """,
                (uid, max(1, min(limit, 200))),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT memory_id, uid, category, topic, content, importance,
                       source_run_id, valid_from, superseded_at, superseded_by, updated_at
                FROM study_memories
                WHERE uid = ? AND superseded_at = ''
                ORDER BY importance DESC, updated_at DESC
                LIMIT ?
                """,
                (uid, max(1, min(limit, 200))),
            ).fetchall()
    return [dict(r) for r in rows]


def count_memories(uid: str, db_path: str | Path | None = None) -> dict[str, int]:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        active = int(
            conn.execute(
                "SELECT COUNT(*) FROM study_memories WHERE uid = ? AND superseded_at = ''",
                (uid,),
            ).fetchone()[0]
        )
        superseded = int(
            conn.execute(
                "SELECT COUNT(*) FROM study_memories WHERE uid = ? AND superseded_at != ''",
                (uid,),
            ).fetchone()[0]
        )
    return {"active": active, "superseded": superseded}


def add_memory(
    *,
    uid: str,
    category: str,
    topic: str,
    content: str,
    importance: int = 3,
    source_run_id: str = "",
    memory_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    import uuid as _uuid

    init_db(db_path)
    now = _now()
    mid = (memory_id or f"mem-{_uuid.uuid4().hex[:12]}")[:64]
    cat = _normalize_mem_category(category)
    clean_topic = (topic or "").strip()[:80]
    clean_content = (content or "").strip()[:400]
    imp = _clamp_importance(importance)
    if not clean_content:
        raise ValueError("记忆内容不能为空")
    with _lock, _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO study_memories (
                memory_id, uid, category, topic, content, importance,
                source_run_id, valid_from, superseded_at, superseded_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)
            """,
            (mid, uid, cat, clean_topic, clean_content, imp, source_run_id[:64], now, now),
        )
    return {
        "memory_id": mid,
        "uid": uid,
        "category": cat,
        "topic": clean_topic,
        "content": clean_content,
        "importance": imp,
        "source_run_id": source_run_id[:64],
        "valid_from": now,
        "superseded_at": "",
        "superseded_by": "",
        "updated_at": now,
    }


def supersede_memory(
    memory_id: str,
    uid: str,
    *,
    superseded_by: str = "",
    db_path: str | Path | None = None,
) -> bool:
    """软失效一条活跃记忆（保留历史审计轨迹，绝不跨 uid 越权删除）。"""
    init_db(db_path)
    now = _now()
    with _lock, _connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE study_memories
            SET superseded_at = ?, superseded_by = ?, updated_at = ?
            WHERE memory_id = ? AND uid = ? AND superseded_at = ''
            """,
            (now, superseded_by[:64], now, memory_id, uid),
        )
        return cur.rowcount > 0


def replace_memory(
    *,
    uid: str,
    target_memory_id: str,
    category: str,
    topic: str,
    content: str,
    importance: int = 3,
    source_run_id: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """原子事务内软覆盖旧记忆并写入新记忆（UPDATE 冲突合并）。"""
    import uuid as _uuid

    init_db(db_path)
    now = _now()
    new_id = f"mem-{_uuid.uuid4().hex[:12]}"
    cat = _normalize_mem_category(category)
    clean_topic = (topic or "").strip()[:80]
    clean_content = (content or "").strip()[:400]
    imp = _clamp_importance(importance)
    if not clean_content:
        raise ValueError("记忆内容不能为空")
    with _lock, _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE study_memories
            SET superseded_at = ?, superseded_by = ?, updated_at = ?
            WHERE memory_id = ? AND uid = ? AND superseded_at = ''
            """,
            (now, new_id, now, target_memory_id, uid),
        )
        conn.execute(
            """
            INSERT INTO study_memories (
                memory_id, uid, category, topic, content, importance,
                source_run_id, valid_from, superseded_at, superseded_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)
            """,
            (new_id, uid, cat, clean_topic, clean_content, imp, source_run_id[:64], now, now),
        )
    return {
        "memory_id": new_id,
        "uid": uid,
        "category": cat,
        "topic": clean_topic,
        "content": clean_content,
        "importance": imp,
        "source_run_id": source_run_id[:64],
        "valid_from": now,
        "superseded_at": "",
        "superseded_by": "",
        "updated_at": now,
    }
