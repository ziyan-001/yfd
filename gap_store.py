# -*- coding: utf-8 -*-
"""缺口闭环持久层：query_events / knowledge_gaps / gap_invitations / gap_config。

对齐《缺口驱动与知识补全闭环方案》§四/§五/§七/§十：
  - 四张表全部落在 knowledge_meta.db（与 quality_events 同库，全局共享）；
  - 独立 SQLite 连接（WAL + thread-local），口径与 question_norm_store 一致；
  - gap_config 单行 JSON，与 search_config 同构，支持生产 / 测试双预设；
  - 本模块只负责持久化与配置承载，不做业务编排（业务在 gap_service.py）。

零配置可用：缺表 / 缺行时返回生产默认；环境变量 KNOWLEDGE_GAP_PROFILE=test
启动时自动加载测试预设（演示前一键拉低阈值）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

_DIR = Path(__file__).resolve().parent
_DEFAULT_DB = Path(os.environ.get("KNOWLEDGE_META_DB_PATH", _DIR / "knowledge_meta.db"))

_TABLE_CONFIG = "gap_config"
_ROW_ID = 1

# ============================================================= 配置
@dataclass
class GapConfig:
    """缺口闭环阈值。字段名与方案 §3.4 一一对应，全部有默认值。"""

    gap_enable: bool = True
    gap_signal_low_relevance: float = 0.62
    gap_signal_followup_window: int = 3600
    gap_signal_unsolved_weight: float = 0.5
    gap_signal_repeat_window: int = 24
    gap_signal_repeat_min_count: int = 2
    gap_signal_repeat_first_weight: float = 0.5
    gap_signal_repeat_next_weight: float = 0.2
    gap_signal_dedup_window: int = 21600
    gap_covered_relevance: float = 0.65
    gap_upgrade_score: float = 3.0
    gap_upgrade_min_users: int = 2
    gap_upgrade_distinct_users: int = 3
    gap_invite_priority: float = 3.0
    gap_invite_cooldown: int = 86400
    gap_invite_daily_cap: int = 3
    gap_invite_global_rate: int = 10
    gap_invite_pending_days: int = 7
    gap_resolve_relevance: float = 0.60
    gap_no_activity_days: int = 30
    gap_recency_half_life_days: int = 14
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GapConfig":
        d = dict(d or {})
        valid = {f: d[f] for f in cls.__dataclass_fields__ if f in d}
        return cls(**valid)


DEFAULTS = GapConfig()

# 演示 / 测试预设：方案 §3.4 测试列（一次性拉低，便于小数据跑通）
TEST_PRESET: dict[str, Any] = {
    "gap_enable": True,
    "gap_signal_low_relevance": 0.30,
    "gap_signal_followup_window": 1800,
    "gap_signal_unsolved_weight": 0.5,
    "gap_signal_repeat_window": 6,
    "gap_signal_repeat_min_count": 2,
    "gap_signal_repeat_first_weight": 0.5,
    "gap_signal_repeat_next_weight": 0.2,
    "gap_signal_dedup_window": 3600,
    "gap_covered_relevance": 0.45,
    "gap_upgrade_score": 1.0,
    "gap_upgrade_min_users": 1,
    "gap_upgrade_distinct_users": 2,
    "gap_invite_priority": 1.0,
    "gap_invite_cooldown": 300,
    "gap_invite_daily_cap": 10,
    "gap_invite_global_rate": 0,
    "gap_invite_pending_days": 2,
    "gap_resolve_relevance": 0.40,
    "gap_no_activity_days": 7,
    "gap_recency_half_life_days": 30,
}

# ============================================================= schema
_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT DEFAULT '',
    scene           TEXT DEFAULT '',
    session_id      TEXT DEFAULT '',
    message_id      INTEGER,
    query_text      TEXT DEFAULT '',
    query_norm      TEXT DEFAULT '',
    query_signature TEXT DEFAULT '',
    project_id      TEXT DEFAULT '',
    top_relevance   REAL DEFAULT 0.0,
    cited_count     INTEGER DEFAULT 0,
    hit             INTEGER DEFAULT 0,
    signal_tags     TEXT DEFAULT '[]',
    created_at      REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_qe_sig       ON query_events(query_signature);
CREATE INDEX IF NOT EXISTS idx_qe_user_time ON query_events(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_qe_time      ON query_events(created_at);

CREATE TABLE IF NOT EXISTS knowledge_gaps (
    gap_id            TEXT PRIMARY KEY,
    query_signature   TEXT NOT NULL,
    topic             TEXT DEFAULT '',
    project_id        TEXT DEFAULT '',
    sample_queries    TEXT DEFAULT '[]',
    occurrence_count  INTEGER DEFAULT 0,
    weighted_score    REAL DEFAULT 0.0,
    miss_count        INTEGER DEFAULT 0,
    unsolved_count    INTEGER DEFAULT 0,
    distinct_users    INTEGER DEFAULT 0,
    asker_ids         TEXT DEFAULT '[]',
    priority          REAL DEFAULT 0.0,
    status            TEXT DEFAULT 'open',
    resolved_card_id  TEXT DEFAULT '',
    resolved_by       TEXT DEFAULT '',
    resolved_at       REAL DEFAULT 0,
    last_invited_at   REAL DEFAULT 0,
    created_at        REAL DEFAULT 0,
    updated_at        REAL DEFAULT 0,
    UNIQUE(query_signature, project_id)
);
CREATE INDEX IF NOT EXISTS idx_gap_status   ON knowledge_gaps(status);
CREATE INDEX IF NOT EXISTS idx_gap_priority ON knowledge_gaps(priority);

CREATE TABLE IF NOT EXISTS gap_invitations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    gap_id          TEXT NOT NULL,
    invitee_id      TEXT NOT NULL,
    inviter_id      TEXT DEFAULT 'system',
    status          TEXT DEFAULT 'pending',
    produced_card_id TEXT DEFAULT '',
    created_at      REAL DEFAULT 0,
    acted_at        REAL DEFAULT 0,
    UNIQUE(gap_id, invitee_id)
);
CREATE INDEX IF NOT EXISTS idx_gi_gap  ON gap_invitations(gap_id);
CREATE INDEX IF NOT EXISTS idx_gi_user ON gap_invitations(invitee_id, created_at);

CREATE TABLE IF NOT EXISTS gap_config (
    id          INTEGER PRIMARY KEY,
    config_json TEXT NOT NULL,
    updated_at  REAL
);
"""

_JSON_FIELDS = {"signal_tags", "sample_queries", "asker_ids"}
_GAP_UPDATABLE = {
    "topic", "sample_queries", "occurrence_count", "weighted_score", "miss_count",
    "unsolved_count", "distinct_users", "asker_ids", "priority", "status",
    "resolved_card_id", "resolved_by", "resolved_at", "last_invited_at", "updated_at",
}
_INVITE_UPDATABLE = {"status", "produced_card_id", "acted_at", "inviter_id"}


def _loads(v: Any, default: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except (json.JSONDecodeError, TypeError):
            return default
    return v if v is not None else default


def _decode(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _JSON_FIELDS:
        if k in d:
            d[k] = _loads(d.get(k), [])
    return d


class GapStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = str(db_path or _DEFAULT_DB)
        self._local = threading.local()
        self._ensure()

    # ------------------------------------------------------------ 连接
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

    # ------------------------------------------------------------ 配置
    def get_config(self) -> GapConfig:
        try:
            row = self._conn().execute(
                f"SELECT config_json FROM {_TABLE_CONFIG} WHERE id=?", (_ROW_ID,)
            ).fetchone()
            if row:
                return GapConfig.from_dict(_loads(row["config_json"], {}))
        except Exception:
            pass
        if (os.environ.get("KNOWLEDGE_GAP_PROFILE") or "").strip().lower() == "test":
            return GapConfig.from_dict(TEST_PRESET)
        return DEFAULTS

    def set_config(self, updates: dict[str, Any]) -> GapConfig:
        cur = self.get_config()
        merged = cur.to_dict()
        updates = dict(updates or {})
        profile = str(updates.pop("_profile", "") or "").strip().lower()
        if profile == "test":
            merged.update(TEST_PRESET)
        elif profile == "prod" or profile == "production":
            merged.update(DEFAULTS.to_dict())
        for k, v in updates.items():
            if k in GapConfig.__dataclass_fields__ and k != "updated_at":
                merged[k] = v
        merged["updated_at"] = time.time()
        cfg = GapConfig.from_dict(merged)
        conn = self._conn()
        conn.execute(
            f"INSERT OR REPLACE INTO {_TABLE_CONFIG} (id, config_json, updated_at) VALUES (?,?,?)",
            (_ROW_ID, json.dumps(cfg.to_dict(), ensure_ascii=False), cfg.updated_at),
        )
        conn.commit()
        return cfg

    # ------------------------------------------------------------ 查询流水
    def has_event_since(self, user_id: str, signature: str, seconds: float) -> bool:
        if seconds <= 0:
            return False
        since = time.time() - float(seconds)
        row = self._conn().execute(
            "SELECT 1 FROM query_events WHERE user_id=? AND query_signature=? "
            "AND created_at>=? LIMIT 1",
            (user_id or "", signature or "", since),
        ).fetchone()
        return row is not None

    def add_event(
        self,
        user_id: str,
        scene: str,
        query_text: str,
        query_norm: str,
        query_signature: str,
        project_id: str = "",
        session_id: str = "",
        message_id: Optional[int] = None,
        top_relevance: float = 0.0,
        cited_count: int = 0,
        hit: int = 0,
        signal_tags: Optional[list[dict]] = None,
        created_at: Optional[float] = None,
        dedup_window: float = 0.0,
    ) -> Optional[int]:
        """写一条查询流水；同人同主题在 dedup_window 内已写过则返回 None。"""
        if dedup_window and self.has_event_since(user_id, query_signature, dedup_window):
            return None
        conn = self._conn()
        cur = conn.execute(
            "INSERT INTO query_events (user_id, scene, session_id, message_id, query_text, "
            "query_norm, query_signature, project_id, top_relevance, cited_count, hit, "
            "signal_tags, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id or "", scene or "", session_id or "", message_id,
             query_text or "", query_norm or "", query_signature or "", project_id or "",
             float(top_relevance or 0.0), int(cited_count or 0), int(hit or 0),
             json.dumps(signal_tags or [], ensure_ascii=False),
             float(created_at if created_at is not None else time.time())),
        )
        conn.commit()
        return int(cur.lastrowid)

    def events_since(self, ts: float, limit: int = 5000) -> list[dict]:
        rows = self._conn().execute(
            "SELECT * FROM query_events WHERE created_at>=? ORDER BY created_at ASC LIMIT ?",
            (float(ts), int(limit)),
        ).fetchall()
        return [_decode(r) for r in rows]

    # ------------------------------------------------------------ 缺口
    def get_gap(self, gap_id: str) -> Optional[dict]:
        row = self._conn().execute(
            "SELECT * FROM knowledge_gaps WHERE gap_id=?", (gap_id or "",)
        ).fetchone()
        return _decode(row) if row else None

    def find_gap(self, signature: str, project_id: str = "") -> Optional[dict]:
        row = self._conn().execute(
            "SELECT * FROM knowledge_gaps WHERE query_signature=? AND project_id=?",
            (signature or "", project_id or ""),
        ).fetchone()
        return _decode(row) if row else None

    def list_gaps(self, statuses: Optional[Iterable[str]] = None,
                  limit: int = 200) -> list[dict]:
        sql = "SELECT * FROM knowledge_gaps"
        params: list[Any] = []
        sts = [s for s in (statuses or []) if s]
        if sts:
            sql += " WHERE status IN (" + ",".join("?" for _ in sts) + ")"
            params.extend(sts)
        sql += " ORDER BY priority DESC, created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn().execute(sql, params).fetchall()
        return [_decode(r) for r in rows]

    def upsert_gap(
        self,
        gap_id: str,
        query_signature: str,
        topic: str,
        project_id: str = "",
        sample_queries: Optional[list[str]] = None,
        occurrence_count: int = 0,
        weighted_score: float = 0.0,
        miss_count: int = 0,
        unsolved_count: int = 0,
        distinct_users: int = 0,
        asker_ids: Optional[list[str]] = None,
        priority: float = 0.0,
        status: str = "open",
        created_at: Optional[float] = None,
        updated_at: Optional[float] = None,
    ) -> dict:
        now = time.time()
        created = float(created_at if created_at is not None else now)
        updated = float(updated_at if updated_at is not None else now)
        conn = self._conn()
        conn.execute(
            """INSERT INTO knowledge_gaps
               (gap_id, query_signature, topic, project_id, sample_queries,
                occurrence_count, weighted_score, miss_count, unsolved_count,
                distinct_users, asker_ids, priority, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(query_signature, project_id) DO UPDATE SET
                 topic=excluded.topic, sample_queries=excluded.sample_queries,
                 occurrence_count=excluded.occurrence_count,
                 weighted_score=excluded.weighted_score, miss_count=excluded.miss_count,
                 unsolved_count=excluded.unsolved_count, distinct_users=excluded.distinct_users,
                 asker_ids=excluded.asker_ids, priority=excluded.priority,
                 status=CASE WHEN knowledge_gaps.status IN ('resolved','dismissed')
                             THEN knowledge_gaps.status ELSE excluded.status END,
                 updated_at=excluded.updated_at""",
            (gap_id, query_signature, topic or "", project_id or "",
             json.dumps(sample_queries or [], ensure_ascii=False),
             int(occurrence_count), float(weighted_score), int(miss_count),
             int(unsolved_count), int(distinct_users),
             json.dumps(asker_ids or [], ensure_ascii=False), float(priority),
             status or "open", created, updated),
        )
        conn.commit()
        return self.find_gap(query_signature, project_id) or self.get_gap(gap_id) or {}

    def update_gap(self, gap_id: str, **fields: Any) -> Optional[dict]:
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k not in _GAP_UPDATABLE:
                continue
            if k in ("sample_queries", "asker_ids") and isinstance(v, (list, tuple)):
                v = json.dumps(list(v), ensure_ascii=False)
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return self.get_gap(gap_id)
        if "updated_at" not in fields:
            sets.append("updated_at=?")
            params.append(time.time())
        params.append(gap_id)
        self._conn().execute(
            "UPDATE knowledge_gaps SET " + ", ".join(sets) + " WHERE gap_id=?", params
        )
        self._conn().commit()
        return self.get_gap(gap_id)

    # ------------------------------------------------------------ 邀请
    def get_invitation(self, gap_id: str, invitee_id: str) -> Optional[dict]:
        row = self._conn().execute(
            "SELECT * FROM gap_invitations WHERE gap_id=? AND invitee_id=?",
            (gap_id or "", invitee_id or ""),
        ).fetchone()
        return _decode(row) if row else None

    def list_invitations(self, gap_id: str) -> list[dict]:
        rows = self._conn().execute(
            "SELECT * FROM gap_invitations WHERE gap_id=? ORDER BY created_at ASC",
            (gap_id or "",),
        ).fetchall()
        return [_decode(r) for r in rows]

    def add_invitation(self, gap_id: str, invitee_id: str,
                       inviter_id: str = "system") -> Optional[dict]:
        if not gap_id or not invitee_id:
            return None
        conn = self._conn()
        cur = conn.execute(
            "INSERT OR IGNORE INTO gap_invitations "
            "(gap_id, invitee_id, inviter_id, status, produced_card_id, created_at, acted_at) "
            "VALUES (?,?,?, 'pending', '', ?, 0)",
            (gap_id, invitee_id, inviter_id or "system", time.time()),
        )
        conn.commit()
        if cur.rowcount <= 0:
            return None
        return self.get_invitation(gap_id, invitee_id)

    def update_invitation(self, gap_id: str, invitee_id: str, **fields: Any) -> Optional[dict]:
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k not in _INVITE_UPDATABLE:
                continue
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return self.get_invitation(gap_id, invitee_id)
        params.extend([gap_id, invitee_id])
        self._conn().execute(
            "UPDATE gap_invitations SET " + ", ".join(sets) +
            " WHERE gap_id=? AND invitee_id=?", params,
        )
        self._conn().commit()
        return self.get_invitation(gap_id, invitee_id)

    def count_invites_for_invitee_since(self, invitee_id: str, ts: float) -> int:
        row = self._conn().execute(
            "SELECT COUNT(1) FROM gap_invitations WHERE invitee_id=? AND created_at>=?",
            (invitee_id or "", float(ts)),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_invites_since(self, ts: float) -> int:
        row = self._conn().execute(
            "SELECT COUNT(1) FROM gap_invitations WHERE created_at>=?", (float(ts),)
        ).fetchone()
        return int(row[0]) if row else 0

    def pending_invitations_older_than(self, ts: float, limit: int = 100) -> list[dict]:
        rows = self._conn().execute(
            "SELECT * FROM gap_invitations WHERE status='pending' AND created_at<? "
            "ORDER BY created_at ASC LIMIT ?",
            (float(ts), int(limit)),
        ).fetchall()
        return [_decode(r) for r in rows]

    # ------------------------------------------------------------ 统计
    def stats(self) -> dict:
        conn = self._conn()
        rows = conn.execute(
            "SELECT status, COUNT(1) FROM knowledge_gaps GROUP BY status"
        ).fetchall()
        by_status = {r[0]: int(r[1]) for r in rows}
        total = int(conn.execute("SELECT COUNT(1) FROM knowledge_gaps").fetchone()[0])
        events = int(conn.execute("SELECT COUNT(1) FROM query_events").fetchone()[0])
        invites = int(conn.execute("SELECT COUNT(1) FROM gap_invitations").fetchone()[0])
        return {"total": total, "by_status": by_status,
                "events": events, "invitations": invites}


# ============================================================= 单例 / 便捷函数
_store: Optional[GapStore] = None
_lock = threading.Lock()


def get_gap_store(db_path: Optional[str] = None) -> GapStore:
    global _store
    if db_path is not None:
        return GapStore(db_path)
    if _store is None:
        with _lock:
            if _store is None:
                _store = GapStore()
    return _store


def get_gap_config(store: Optional[GapStore] = None) -> GapConfig:
    return (store or get_gap_store()).get_config()


def set_gap_config(updates: dict[str, Any],
                   store: Optional[GapStore] = None) -> GapConfig:
    return (store or get_gap_store()).set_config(updates)
