# -*- coding: utf-8 -*-
"""消息中心持久化：提炼结果 / 日报生成 / 相关经验推荐等站内消息。

按 user_id（工号）隔离，独立 notifications.db，不污染卡片/碎片库。
payload 为 JSON，用于前端回链（如 {"kind":"card","card_id":"A_xxx"}）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

_PKG_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("NOTIFICATION_DB_PATH", _PKG_DIR / "notifications.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    payload TEXT,
    read INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notify_user ON notifications(user_id, created_at);
"""


class NotificationStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def add(self, user_id: str, type: str, title: str, body: str = "",
            payload: Optional[dict] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO notifications(user_id, type, title, body, payload, read, created_at) "
            "VALUES (?,?,?,?,?,0,?)",
            (user_id or "", type or "info", title or "", body or "",
             json.dumps(payload or {}, ensure_ascii=False), time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list(self, user_id: str, limit: int = 50,
             unread_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM notifications WHERE user_id=?"
        params: list[Any] = [user_id or ""]
        if unread_only:
            sql += " AND read=0"
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self.conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
            except (json.JSONDecodeError, TypeError):
                d["payload"] = {}
            d["read"] = bool(d["read"])
            out.append(d)
        return out

    def unread_count(self, user_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(1) FROM notifications WHERE user_id=? AND read=0",
            (user_id or "",),
        ).fetchone()
        return int(row[0]) if row else 0

    def mark_read(self, user_id: str, notify_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE notifications SET read=1 WHERE id=? AND user_id=?",
            (int(notify_id), user_id or ""),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def mark_all_read(self, user_id: str) -> int:
        cur = self.conn.execute(
            "UPDATE notifications SET read=1 WHERE user_id=? AND read=0",
            (user_id or "",),
        )
        self.conn.commit()
        return int(cur.rowcount)

    def delete(self, user_id: str, notify_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM notifications WHERE id=? AND user_id=?",
            (int(notify_id), user_id or ""),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self.conn.close()


_store: Optional[NotificationStore] = None


def get_notification_store() -> NotificationStore:
    global _store
    if _store is None:
        _store = NotificationStore()
    return _store


def notify(user_id: str, type: str, title: str, body: str = "",
           payload: Optional[dict] = None) -> int:
    """便捷写入（失败不阻断主流程）。"""
    try:
        return get_notification_store().add(user_id, type, title, body, payload)
    except Exception:
        return 0
