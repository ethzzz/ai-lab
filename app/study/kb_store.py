"""Study Copilot 共享知识库存储层（独立 SQLite 文件 data/study-kb.db，WAL 模式）。

物理隔离原因：
- 离线/增量重建 543 篇博客索引需要批量写入数千行 FTS5 与向量记录；
- 独立于用户会话/额度库 `data/ai-lab.db`，避免写索引期间阻塞并发用户的聊天与额度记账。
"""
from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import threading
from array import array
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .parser import ParsedBlogDoc
from .tokenizer import build_fts_query

try:
    import numpy as np  # type: ignore
except ImportError:
    np = None

_lock = threading.Lock()


def _resolve_kb_path(db_path: str | Path | None) -> str:
    if db_path is not None:
        return str(db_path)
    from ..config import get_settings

    return get_settings().study_kb_db_path


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def pack_vector(vec: list[float]) -> bytes:
    """将 float 列表按小端 float32 打包为紧凑 BLOB（1024 维仅占 4KB）。"""
    arr = array("f", vec)
    return arr.tobytes()


def unpack_vector(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return vec
    return [x / norm for x in vec]


@contextlib.contextmanager
def _connect(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    target = _resolve_kb_path(db_path)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kb_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kb_docs (
                slug TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]',
                url TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_kb_docs_category ON kb_docs(category);

            CREATE TABLE IF NOT EXISTS kb_parents (
                parent_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL,
                heading_path TEXT NOT NULL,
                anchor TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                token_est INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_kb_parents_slug ON kb_parents(slug);

            CREATE TABLE IF NOT EXISTS kb_chunks (
                chunk_id TEXT PRIMARY KEY,
                parent_id TEXT NOT NULL,
                slug TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                heading_path TEXT NOT NULL,
                anchor TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,
                contextual_text TEXT NOT NULL,
                seg_text TEXT NOT NULL,
                embed_model TEXT NOT NULL DEFAULT '',
                embedding BLOB NULL,
                token_est INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_kb_chunks_slug ON kb_chunks(slug);
            CREATE INDEX IF NOT EXISTS idx_kb_chunks_category ON kb_chunks(category);
            CREATE INDEX IF NOT EXISTS idx_kb_chunks_parent ON kb_chunks(parent_id);

            CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks_fts USING fts5(
                chunk_id UNINDEXED,
                title_seg,
                heading_seg,
                body_seg,
                tokenize = 'unicode61 remove_diacritics 0'
            );
            """
        )


def get_existing_hashes(db_path: str | Path | None = None) -> dict[str, str]:
    with _lock, _connect(db_path) as conn:
        rows = conn.execute("SELECT slug, content_hash FROM kb_docs").fetchall()
    return {str(r["slug"]): str(r["content_hash"]) for r in rows}


def delete_document(slug: str, db_path: str | Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        _delete_doc_in_tx(conn, slug)


def _delete_doc_in_tx(conn: sqlite3.Connection, slug: str) -> None:
    chunk_ids = [
        str(r["chunk_id"])
        for r in conn.execute("SELECT chunk_id FROM kb_chunks WHERE slug = ?", (slug,)).fetchall()
    ]
    if chunk_ids:
        ph = ",".join("?" for _ in chunk_ids)
        conn.execute(f"DELETE FROM kb_chunks_fts WHERE chunk_id IN ({ph})", chunk_ids)
    conn.execute("DELETE FROM kb_chunks WHERE slug = ?", (slug,))
    conn.execute("DELETE FROM kb_parents WHERE slug = ?", (slug,))
    conn.execute("DELETE FROM kb_docs WHERE slug = ?", (slug,))


def upsert_document(
    doc: ParsedBlogDoc,
    embeddings: dict[str, list[float]] | None = None,
    embed_model: str = "",
    db_path: str | Path | None = None,
) -> None:
    """事务原子写入单篇文档的元信息、父块、子块、FTS5 与可选向量。"""
    from .tokenizer import tokenize_for_index

    title_seg = tokenize_for_index(doc.title)
    now = _now()
    with _lock, _connect(db_path) as conn:
        _delete_doc_in_tx(conn, doc.slug)
        if doc.draft:
            return
        conn.execute(
            """
            INSERT INTO kb_docs (slug, title, category, tags_json, url, description, content_hash, chunk_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc.slug,
                doc.title,
                doc.category,
                json.dumps(doc.tags, ensure_ascii=False),
                doc.url,
                doc.description,
                doc.content_hash,
                len(doc.chunks),
                now,
            ),
        )
        conn.executemany(
            """
            INSERT INTO kb_parents (parent_id, slug, heading_path, anchor, content, token_est)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (p.parent_id, p.slug, p.heading_path, p.anchor, p.content, p.token_est)
                for p in doc.parents
            ],
        )
        chunk_rows = []
        fts_rows = []
        for ch in doc.chunks:
            vec = embeddings.get(ch.chunk_id) if embeddings else None
            blob = pack_vector(_normalize(vec)) if vec else None
            chunk_rows.append(
                (
                    ch.chunk_id,
                    ch.parent_id,
                    ch.slug,
                    ch.category,
                    ch.title,
                    ch.heading_path,
                    ch.anchor,
                    ch.text,
                    ch.contextual_text,
                    ch.seg_text,
                    embed_model if blob else "",
                    blob,
                    ch.token_est,
                )
            )
            fts_rows.append(
                (
                    ch.chunk_id,
                    title_seg,
                    tokenize_for_index(ch.heading_path),
                    ch.seg_text,
                )
            )
        conn.executemany(
            """
            INSERT INTO kb_chunks (
                chunk_id, parent_id, slug, category, title, heading_path, anchor,
                text, contextual_text, seg_text, embed_model, embedding, token_est
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            chunk_rows,
        )
        conn.executemany(
            "INSERT INTO kb_chunks_fts (chunk_id, title_seg, heading_seg, body_seg) VALUES (?, ?, ?, ?)",
            fts_rows,
        )


def set_meta(key: str, value: str, db_path: str | Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO kb_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def delete_missing_slugs(active_slugs: set[str], db_path: str | Path | None = None) -> int:
    existing = set(get_existing_hashes(db_path).keys())
    stale = existing - active_slugs
    if not stale:
        return 0
    with _lock, _connect(db_path) as conn:
        for slug in stale:
            _delete_doc_in_tx(conn, slug)
    return len(stale)


def get_stats(db_path: str | Path | None = None) -> dict[str, Any]:
    init_db(db_path)
    with _lock, _connect(db_path) as conn:
        docs_count = int(conn.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0])
        parents_count = int(conn.execute("SELECT COUNT(*) FROM kb_parents").fetchone()[0])
        chunks_count = int(conn.execute("SELECT COUNT(*) FROM kb_chunks").fetchone()[0])
        embedded_count = int(
            conn.execute("SELECT COUNT(*) FROM kb_chunks WHERE embedding IS NOT NULL").fetchone()[0]
        )
        cat_rows = conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM kb_docs GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        meta_rows = conn.execute("SELECT key, value FROM kb_meta").fetchall()

    meta = {str(r["key"]): str(r["value"]) for r in meta_rows}
    categories = [{"name": str(r["category"]), "count": int(r["cnt"])} for r in cat_rows]
    return {
        "docs_count": docs_count,
        "parents_count": parents_count,
        "chunks_count": chunks_count,
        "embedded_chunks": embedded_count,
        "embed_model": meta.get("embed_model", ""),
        "last_ingested_at": meta.get("last_ingested_at", ""),
        "categories": categories,
    }


def search_bm25(
    query: str,
    *,
    category: str | None = None,
    top_k: int = 20,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """使用 SQLite FTS5 BM25（标题权重 3.0 / 章节路径 2.0 / 正文 1.0）做精确词法与短语召回。"""
    fts_q = build_fts_query(query)
    if not fts_q:
        return []

    sql = """
        SELECT
            c.chunk_id, c.parent_id, c.slug, c.category, c.title,
            c.heading_path, c.anchor, c.text, c.token_est,
            d.url,
            p.content AS parent_content,
            bm25(kb_chunks_fts, 3.0, 2.0, 1.0) AS raw_bm25
        FROM kb_chunks_fts f
        JOIN kb_chunks c ON c.chunk_id = f.chunk_id
        JOIN kb_docs d ON d.slug = c.slug
        JOIN kb_parents p ON p.parent_id = c.parent_id
        WHERE kb_chunks_fts MATCH ?
    """
    params: list[Any] = [fts_q]
    if category and category != "all":
        sql += " AND c.category = ?"
        params.append(category)
    sql += " ORDER BY raw_bm25 ASC LIMIT ?"
    params.append(max(1, min(top_k, 100)))

    with _lock, _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        # SQLite FTS5 的 bm25() 返回负数，越负表示越相关；取反方便正向排序与展示
        bm25_pos = max(0.0, -float(r["raw_bm25"] or 0.0))
        out.append(
            {
                "chunk_id": str(r["chunk_id"]),
                "parent_id": str(r["parent_id"]),
                "slug": str(r["slug"]),
                "category": str(r["category"]),
                "title": str(r["title"]),
                "heading_path": str(r["heading_path"]),
                "anchor": str(r["anchor"]),
                "url": str(r["url"]),
                "text": str(r["text"]),
                "parent_content": str(r["parent_content"]),
                "score": round(bm25_pos, 4),
                "channel": "bm25",
            }
        )
    return out


def search_vector(
    query_vec: list[float],
    *,
    embed_model: str,
    category: str | None = None,
    top_k: int = 20,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """在已写入的归一化向量上计算精确余弦相似度（~4300 块 < 5ms，零额外向量库运维）。"""
    q_norm = _normalize(query_vec)
    dim = len(q_norm)
    if dim == 0:
        return []

    sql = """
        SELECT c.chunk_id, c.embedding
        FROM kb_chunks c
        WHERE c.embedding IS NOT NULL AND c.embed_model = ?
    """
    params: list[Any] = [embed_model]
    if category and category != "all":
        sql += " AND c.category = ?"
        params.append(category)

    with _lock, _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            return []

        scored: list[tuple[str, float]] = []
        if np is not None:
            q_arr = np.asarray(q_norm, dtype=np.float32)
            ids: list[str] = []
            vecs: list[Any] = []
            for r in rows:
                v = np.frombuffer(r["embedding"], dtype=np.float32)
                if v.shape[0] == dim:
                    ids.append(str(r["chunk_id"]))
                    vecs.append(v)
            if vecs:
                mat = np.vstack(vecs)
                sims = mat @ q_arr
                top_idx = np.argsort(-sims)[:top_k]
                scored = [(ids[int(i)], float(sims[int(i)])) for i in top_idx]
        else:
            for r in rows:
                v = unpack_vector(r["embedding"])
                if len(v) != dim:
                    continue
                sim = sum(a * b for a, b in zip(v, q_norm))
                scored.append((str(r["chunk_id"]), float(sim)))
            scored.sort(key=lambda x: x[1], reverse=True)
            scored = scored[:top_k]

        if not scored:
            return []

        id_list = [cid for cid, _ in scored]
        score_map = dict(scored)
        ph = ",".join("?" for _ in id_list)
        detail_rows = conn.execute(
            f"""
            SELECT
                c.chunk_id, c.parent_id, c.slug, c.category, c.title,
                c.heading_path, c.anchor, c.text, d.url, p.content AS parent_content
            FROM kb_chunks c
            JOIN kb_docs d ON d.slug = c.slug
            JOIN kb_parents p ON p.parent_id = c.parent_id
            WHERE c.chunk_id IN ({ph})
            """,
            id_list,
        ).fetchall()

    by_id = {str(r["chunk_id"]): r for r in detail_rows}
    out: list[dict[str, Any]] = []
    for cid in id_list:
        r = by_id.get(cid)
        if not r:
            continue
        out.append(
            {
                "chunk_id": cid,
                "parent_id": str(r["parent_id"]),
                "slug": str(r["slug"]),
                "category": str(r["category"]),
                "title": str(r["title"]),
                "heading_path": str(r["heading_path"]),
                "anchor": str(r["anchor"]),
                "url": str(r["url"]),
                "text": str(r["text"]),
                "parent_content": str(r["parent_content"]),
                "score": round(score_map[cid], 4),
                "channel": "vector",
            }
        )
    return out
