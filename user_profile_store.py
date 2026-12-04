# -*- coding: utf-8 -*-
"""员工画像（user_profiles）持久化层 —— 8 人 mock 冷启动 + 后续真实用户。

字段合并两个数据源（单一事实来源对齐《数据模型》§三）：
  - mock_data/employees.yaml：基础信息 + employment（在职/离职/工作日）
  - user_profiles/*.yaml：预计算画像统计（expert_topics / track_record / influence_score 等）
与 fragments / daily_reports / projects 同库存放（fragments.db）：
  - 同库便于 project_timeline 联查员工画像与域隔离判定；
  - department→domain 映射在导入时固化，运行时不调 AI 判域。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))

_JSON_COLUMNS = {"employment", "expert_topics", "representative_track_record", "stats"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id                    TEXT PRIMARY KEY,
    name                       TEXT,
    nickname                   TEXT,
    department                 TEXT,
    domain                     TEXT,
    role_direction             TEXT,
    role                       TEXT,
    avatar                     TEXT,
    avatar_description         TEXT,
    active                     INTEGER NOT NULL DEFAULT 1,  -- 0=离职
    employment                 TEXT,    -- JSON: status/start_date/end_date/workdays
    expert_topics              TEXT,    -- JSON list[string]
    representative_track_record TEXT,   -- JSON
    stats                      TEXT,    -- JSON: total_contributions/avg_solved_rate/best_record
    total_resolved             INTEGER,
    total_unresolved           INTEGER,
    avg_resolve_rate           REAL,
    influence_score            REAL,
    has_private_origin         INTEGER NOT NULL DEFAULT 0,
    created_at                 TEXT,
    generated_at               TEXT
);
CREATE INDEX IF NOT EXISTS idx_user_profiles_domain ON user_profiles(domain);
CREATE INDEX IF NOT EXISTS idx_user_profiles_active ON user_profiles(active);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class UserProfileStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get(self, user_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM user_profiles WHERE user_id=?", (user_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def list_all(self, domain: Optional[str] = None) -> list[dict]:
        if domain:
            rows = self.conn.execute(
                "SELECT * FROM user_profiles WHERE domain=? ORDER BY user_id", (domain,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM user_profiles ORDER BY user_id"
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM user_profiles").fetchone()[0]

    def upsert(self, profile: dict) -> None:
        """按 user_id 幂等写入（INSERT OR REPLACE）。profile 字段与表列对齐。"""
        cols = [
            "user_id", "name", "nickname", "department", "domain", "role_direction",
            "role", "avatar", "avatar_description", "active", "employment",
            "expert_topics", "representative_track_record", "stats",
            "total_resolved", "total_unresolved", "avg_resolve_rate",
            "influence_score", "has_private_origin", "created_at", "generated_at",
        ]
        vals = []
        for c in cols:
            v = profile.get(c)
            if c in _JSON_COLUMNS and v is not None:
                v = json.dumps(v, ensure_ascii=False, default=str)
            vals.append(v)
        placeholders = ",".join("?" * len(cols))
        self.conn.execute(
            f"INSERT OR REPLACE INTO user_profiles ({','.join(cols)}) VALUES ({placeholders})",
            vals,
        )
        self.conn.commit()


def _loads(s: Any, default: Any) -> Any:
    if isinstance(s, str):
        try:
            return json.loads(s)
        except (json.JSONDecodeError, TypeError):
            return default
    return s if s is not None else default


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _JSON_COLUMNS:
        v = d.get(k)
        if isinstance(v, str):
            d[k] = _loads(v, None)
    return d


_store: Optional[UserProfileStore] = None


def get_user_profile_store(db_path: str | Path | None = None) -> UserProfileStore:
    global _store
    if _store is None or db_path is not None:
        _store = UserProfileStore(db_path or DB_PATH)
    return _store
