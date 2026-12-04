# -*- coding: utf-8 -*-
"""曝光去重与反馈表 user_card_exposure（智能增强三件套共享基础设施）。

三个功能（前置推送 / 场景适配 / 报错诊断）在展示卡片前都查本表，避免同一张卡
反复打扰同一用户；用户点击详情或标记不感兴趣时回写 clicked/dismissed。

落库：knowledge_meta.db（与 query_events / search_config 同库），独立连接 + WAL，
口径与 gap_store 保持一致。无表时自动建表，零配置可用。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

_DIR = Path(__file__).resolve().parent
_DEFAULT_DB = Path(os.environ.get("KNOWLEDGE_META_DB_PATH", _DIR / "knowledge_meta.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_card_exposure (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL DEFAULT '',
    card_id         TEXT NOT NULL DEFAULT '',
    trigger_type    TEXT NOT NULL DEFAULT '',
    first_seen      REAL DEFAULT 0,
    last_seen       REAL DEFAULT 0,
    exposure_count  INTEGER DEFAULT 1,
    clicked         INTEGER DEFAULT 0,
    dismissed       INTEGER DEFAULT 0,
    feedback        TEXT DEFAULT '',
    created_at      REAL DEFAULT 0,
    UNIQUE(user_id, card_id, trigger_type)
);
CREATE INDEX IF NOT EXISTS idx_exposure_user ON user_card_exposure(user_id);
CREATE INDEX IF NOT EXISTS idx_exposure_card ON user_card_exposure(card_id);
"""


class ExposureStore:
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

    # ------------------------------------------------------------ 写入
    def record_exposure(self, user_id: str, card_ids: Iterable[str],
                        trigger_type: str) -> int:
        """批量记一次曝光（幂等 upsert：同人+卡+触发器只累加计数与 last_seen）。"""
        uid = (user_id or "").strip()
        trig = (trigger_type or "").strip().lower()
        ids = [str(c).strip() for c in (card_ids or []) if str(c).strip()]
        if not uid or not trig or not ids:
            return 0
        now = time.time()
        conn = self._conn()
        for cid in ids:
            conn.execute(
                "INSERT INTO user_card_exposure"
                "(user_id, card_id, trigger_type, first_seen, last_seen, exposure_count,"
                " clicked, dismissed, feedback, created_at) "
                "VALUES (?,?,?,?,?,1,0,0,'',?) "
                "ON CONFLICT(user_id, card_id, trigger_type) DO UPDATE SET "
                "last_seen=excluded.last_seen, exposure_count=exposure_count+1",
                (uid, cid, trig, now, now, now),
            )
        conn.commit()
        return len(ids)

    def mark_clicked(self, user_id: str, card_id: str, trigger_type: str = "") -> int:
        """卡片详情被打开：该用户该卡所有触发器记录置 clicked=1。"""
        uid = (user_id or "").strip()
        cid = (card_id or "").strip()
        if not uid or not cid:
            return 0
        conn = self._conn()
        if trigger_type:
            cur = conn.execute(
                "UPDATE user_card_exposure SET clicked=1 WHERE user_id=? AND card_id=? "
                "AND trigger_type=?", (uid, cid, trigger_type.strip().lower()))
        else:
            cur = conn.execute(
                "UPDATE user_card_exposure SET clicked=1 WHERE user_id=? AND card_id=?",
                (uid, cid))
        conn.commit()
        return int(cur.rowcount or 0)

    def mark_dismissed(self, user_id: str, card_id: str,
                       trigger_type: str = "preplace") -> int:
        """用户标记不感兴趣：该卡+触发器后续不再推。"""
        uid = (user_id or "").strip()
        cid = (card_id or "").strip()
        trig = (trigger_type or "preplace").strip().lower()
        if not uid or not cid:
            return 0
        now = time.time()
        conn = self._conn()
        conn.execute(
            "INSERT INTO user_card_exposure"
            "(user_id, card_id, trigger_type, first_seen, last_seen, exposure_count,"
            " clicked, dismissed, feedback, created_at) "
            "VALUES (?,?,?,?,?,1,0,1,'',?) "
            "ON CONFLICT(user_id, card_id, trigger_type) DO UPDATE SET "
            "dismissed=1, last_seen=excluded.last_seen",
            (uid, cid, trig, now, now, now),
        )
        conn.commit()
        return 1

    # ------------------------------------------------------------ 读取
    def get(self, user_id: str, card_id: str,
            trigger_type: str = "") -> Optional[dict]:
        uid = (user_id or "").strip()
        cid = (card_id or "").strip()
        if not uid or not cid:
            return None
        sql = ("SELECT * FROM user_card_exposure WHERE user_id=? AND card_id=?")
        params: list = [uid, cid]
        if trigger_type:
            sql += " AND trigger_type=?"
            params.append(trigger_type.strip().lower())
        row = self._conn().execute(sql, params).fetchone()
        return dict(row) if row else None

    def blocked_card_ids(self, user_id: str, repeat_days: int = 7,
                         trigger_type: str = "") -> set[str]:
        """返回应排除的卡片：已点击 / 已 dismiss / repeat_days 内已曝光。"""
        uid = (user_id or "").strip()
        if not uid:
            return set()
        since = time.time() - max(0, int(repeat_days)) * 86400
        sql = ("SELECT DISTINCT card_id FROM user_card_exposure WHERE user_id=? "
               "AND (clicked=1 OR dismissed=1 OR last_seen>=?)")
        params: list = [uid, since]
        if trigger_type:
            sql += " AND trigger_type=?"
            params.append(trigger_type.strip().lower())
        rows = self._conn().execute(sql, params).fetchall()
        return {r["card_id"] for r in rows}

    def daily_count(self, user_id: str, trigger_type: str = "preplace") -> int:
        """当天该用户某类触发器的曝光卡数（去重），用于日配额。"""
        uid = (user_id or "").strip()
        if not uid:
            return 0
        day_start = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        row = self._conn().execute(
            "SELECT COUNT(DISTINCT card_id) FROM user_card_exposure "
            "WHERE user_id=? AND trigger_type=? AND last_seen>=?",
            (uid, (trigger_type or "preplace").strip().lower(), day_start),
        ).fetchone()
        return int(row[0]) if row else 0

    def list_recent(self, user_id: str, limit: int = 50) -> list[dict]:
        uid = (user_id or "").strip()
        if not uid:
            return []
        rows = self._conn().execute(
            "SELECT * FROM user_card_exposure WHERE user_id=? "
            "ORDER BY last_seen DESC LIMIT ?", (uid, max(1, int(limit))),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["feedback"] = json.loads(d["feedback"]) if d["feedback"] else {}
            except (json.JSONDecodeError, TypeError):
                d["feedback"] = {}
            out.append(d)
        return out


_store: Optional[ExposureStore] = None
_lock = threading.Lock()


def get_exposure_store(db_path: Optional[str] = None) -> ExposureStore:
    global _store
    if db_path:
        return ExposureStore(db_path)
    if _store is None:
        with _lock:
            if _store is None:
                _store = ExposureStore()
    return _store
