# -*- coding: utf-8 -*-
"""文档持久层：按工号 / 日期 / 项目维护日报关联文档。

文档落在 knowledge_meta.db（与 gap_store 同库），thread-local SQLite 连接，
WAL + busy_timeout。字段刻意保持轻量，正文允许先占位、后续粘贴。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

_DIR = Path(__file__).resolve().parent
_DEFAULT_DB = Path(os.environ.get("KNOWLEDGE_META_DB_PATH", _DIR / "knowledge_meta.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id      TEXT PRIMARY KEY,
    user_id     TEXT DEFAULT '',
    project_id  TEXT DEFAULT '',
    date        TEXT DEFAULT '',
    title       TEXT DEFAULT '',
    url         TEXT DEFAULT '',
    summary     TEXT DEFAULT '',
    content     TEXT DEFAULT '',
    created_at  REAL DEFAULT 0,
    updated_at  REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_doc_user_date ON documents(user_id, date);
CREATE INDEX IF NOT EXISTS idx_doc_project   ON documents(project_id);
"""

_UPDATABLE = {"project_id", "date", "title", "url", "summary", "content"}


class DocStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = str(db_path or _DEFAULT_DB)
        self._local = threading.local()
        self._ensure()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    def _ensure(self) -> None:
        conn = self._conn()
        conn.executescript(_SCHEMA)
        conn.commit()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def get(self, doc_id: str) -> Optional[dict]:
        row = self._conn().execute(
            "SELECT * FROM documents WHERE doc_id=?", (doc_id or "",)
        ).fetchone()
        return dict(row) if row else None

    def list_documents(self, user_id: str, date: Optional[str] = None,
                       project_id: Optional[str] = None, limit: int = 200) -> list[dict]:
        sql = "SELECT * FROM documents WHERE user_id=?"
        params: list = [user_id or ""]
        if date:
            sql += " AND date=?"
            params.append(date)
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn().execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def create(self, user_id: str, date: str, title: str, url: str = "",
               summary: str = "", content: str = "", project_id: str = "",
               doc_id: Optional[str] = None) -> dict:
        now = time.time()
        did = (doc_id or ("doc_" + uuid.uuid4().hex[:12])).strip()
        conn = self._conn()
        conn.execute(
            """INSERT INTO documents
               (doc_id, user_id, project_id, date, title, url, summary, content,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (did, user_id or "", project_id or "", date or "", title or "",
             url or "", summary or "", content or "", now, now),
        )
        conn.commit()
        return self.get(did) or {}

    def update(self, doc_id: str, **patch) -> Optional[dict]:
        fields = {k: v for k, v in patch.items() if k in _UPDATABLE and v is not None}
        if fields:
            fields["updated_at"] = time.time()
            sets = ", ".join(f"{k}=?" for k in fields)
            self._conn().execute(
                f"UPDATE documents SET {sets} WHERE doc_id=?",
                list(fields.values()) + [doc_id or ""],
            )
            self._conn().commit()
        return self.get(doc_id)

    def delete(self, doc_id: str) -> bool:
        conn = self._conn()
        cur = conn.execute("DELETE FROM documents WHERE doc_id=?", (doc_id or "",))
        conn.commit()
        return cur.rowcount > 0


_store: Optional[DocStore] = None
_lock = threading.Lock()


def get_doc_store() -> DocStore:
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                _store = DocStore()
    return _store
