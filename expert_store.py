# -*- coding: utf-8 -*-
"""专家地图持久化层（fragments.db）—— 画像 / 主题 / 评分 / 证据 / 求助 / 审计。

对齐《专家地图设计方案》§七 数据模型：
  - expert_profiles      画像主体与整体可见性（默认 private + draft）
  - expert_topics        主题级可见性与熟练度（支持 10~30 个主题）
  - expert_scores        离线评分结果（检索只读此表，不实时聚合）
  - expert_evidence      每条证据（可解释推荐原因）
  - expert_requests      站内 / 匿名求助
  - expert_audit_log     隐私相关变更审计

在方案表结构基础上补充两列，用于方案 §6.3「字段级控制」与 §8.1「人工内容优先」：
  - display_json  展示字段开关（姓名/头像/部门/叙述/案例/项目/统计…）
  - manual_json   本人手工编辑过的字段名列表，重算时不覆盖

与 user_profiles / projects / fragments 同库存放，便于联查员工在职状态与领域。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))

_PROFILE_JSON = {
    "tools_json", "scenarios_json", "help_types_json",
    "representative_cases_json", "project_experiences_json",
    "display_json", "manual_json",
}
_TOPIC_JSON = {"aliases_json"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS expert_profiles (
    user_id                  TEXT PRIMARY KEY,
    headline                 TEXT DEFAULT '',
    narrative                TEXT DEFAULT '',
    tools_json               TEXT DEFAULT '[]',
    scenarios_json           TEXT DEFAULT '[]',
    help_types_json          TEXT DEFAULT '[]',
    representative_cases_json TEXT DEFAULT '[]',
    project_experiences_json TEXT DEFAULT '[]',
    display_json             TEXT DEFAULT '{}',
    manual_json              TEXT DEFAULT '[]',
    visibility               TEXT DEFAULT 'private',   -- private / domain / company
    anonymous                INTEGER DEFAULT 0,
    accept_requests          INTEGER DEFAULT 0,
    contact_preference       TEXT DEFAULT 'none',      -- im / email / none
    profile_status           TEXT DEFAULT 'draft',     -- draft / published / hidden
    consent_version          TEXT,
    generated_at             TEXT,
    updated_at               TEXT
);
CREATE TABLE IF NOT EXISTS expert_topics (
    user_id         TEXT,
    topic           TEXT,
    aliases_json    TEXT DEFAULT '[]',
    level           TEXT DEFAULT '了解',
    evidence_count  INTEGER DEFAULT 0,
    visibility      TEXT DEFAULT 'private',            -- private / domain / company
    source          TEXT DEFAULT 'generated',          -- generated / manual
    updated_at      TEXT,
    PRIMARY KEY (user_id, topic)
);
CREATE TABLE IF NOT EXISTS expert_scores (
    user_id         TEXT,
    topic           TEXT,
    domain          TEXT DEFAULT '',
    score           REAL DEFAULT 0,
    evidence_count  INTEGER DEFAULT 0,
    solved_count    INTEGER DEFAULT 0,
    verified_count  INTEGER DEFAULT 0,
    project_count   INTEGER DEFAULT 0,
    last_active_at  TEXT,
    confidence      REAL DEFAULT 0,
    breakdown_json  TEXT DEFAULT '{}',
    updated_at      TEXT,
    PRIMARY KEY (user_id, topic)
);
CREATE TABLE IF NOT EXISTS expert_evidence (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT,
    topic         TEXT,
    card_id       TEXT DEFAULT '',
    project_id    TEXT DEFAULT '',
    evidence_type TEXT,
    weight        REAL DEFAULT 0,
    created_at    TEXT
);
CREATE TABLE IF NOT EXISTS expert_requests (
    request_id    TEXT PRIMARY KEY,
    from_user     TEXT,
    to_user       TEXT,
    question      TEXT,
    domain        TEXT DEFAULT '',
    topic         TEXT DEFAULT '',
    anonymous     INTEGER DEFAULT 0,
    status        TEXT DEFAULT 'pending',   -- pending / accepted / rejected / done
    created_at    TEXT,
    responded_at  TEXT
);
CREATE TABLE IF NOT EXISTS expert_audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT,
    action      TEXT,
    detail_json TEXT DEFAULT '{}',
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_exp_topics_user ON expert_topics(user_id);
CREATE INDEX IF NOT EXISTS idx_exp_scores_topic ON expert_scores(topic);
CREATE INDEX IF NOT EXISTS idx_exp_scores_user ON expert_scores(user_id);
CREATE INDEX IF NOT EXISTS idx_exp_ev_user_topic ON expert_evidence(user_id, topic);
CREATE INDEX IF NOT EXISTS idx_exp_req_to ON expert_requests(to_user, status);
CREATE INDEX IF NOT EXISTS idx_exp_req_from ON expert_requests(from_user, status);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _loads(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default
    return value if value is not None else default


def _row_profile(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _PROFILE_JSON:
        d[k] = _loads(d.get(k), [] if k != "display_json" else {})
    return d


def _row_topic(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _TOPIC_JSON:
        d[k] = _loads(d.get(k), [])
    return d


class ExpertStore:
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

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- profiles
    def get_profile(self, user_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM expert_profiles WHERE user_id=?", (user_id,)
        ).fetchone()
        return _row_profile(row) if row else None

    def list_profiles(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM expert_profiles ORDER BY user_id"
        ).fetchall()
        return [_row_profile(r) for r in rows]

    def insert_profile(self, user_id: str, **fields: Any) -> None:
        """仅新建（已存在不覆盖）。用于离线构建时写入默认私密画像。"""
        base = {
            "user_id": user_id,
            "headline": "", "narrative": "", "tools_json": [],
            "scenarios_json": [], "help_types_json": [],
            "representative_cases_json": [], "project_experiences_json": [],
            "display_json": {}, "manual_json": [],
            "visibility": "private", "anonymous": 0, "accept_requests": 0,
            "contact_preference": "none", "profile_status": "draft",
            "consent_version": None, "generated_at": now_iso(), "updated_at": now_iso(),
        }
        base.update(fields)
        self._upsert_profile_row(base)

    def upsert_profile(self, user_id: str, **fields: Any) -> None:
        """新建或部分更新姿势：已存在时只更新传入字段。"""
        existing = self.get_profile(user_id)
        if not existing:
            self.insert_profile(user_id, **fields)
            return
        allowed = {
            "headline", "narrative", "tools_json", "scenarios_json",
            "help_types_json", "representative_cases_json",
            "project_experiences_json", "display_json", "manual_json",
            "visibility", "anonymous", "accept_requests", "contact_preference",
            "profile_status", "consent_version", "generated_at",
        }
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in _PROFILE_JSON:
                v = json.dumps(v, ensure_ascii=False)
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return
        sets.append("updated_at=?")
        params.extend([now_iso(), user_id])
        self.conn.execute(
            f"UPDATE expert_profiles SET {', '.join(sets)} WHERE user_id=?", params
        )

    def _upsert_profile_row(self, p: dict) -> None:
        cols = [
            "user_id", "headline", "narrative", "tools_json", "scenarios_json",
            "help_types_json", "representative_cases_json",
            "project_experiences_json", "display_json", "manual_json",
            "visibility", "anonymous", "accept_requests", "contact_preference",
            "profile_status", "consent_version", "generated_at", "updated_at",
        ]
        vals = []
        for c in cols:
            v = p.get(c)
            if c in _PROFILE_JSON:
                v = json.dumps(v if v is not None else ({} if c == "display_json" else []),
                               ensure_ascii=False)
            vals.append(v)
        ph = ",".join("?" * len(cols))
        self.conn.execute(
            f"INSERT OR REPLACE INTO expert_profiles ({','.join(cols)}) VALUES ({ph})",
            vals,
        )

    # --------------------------------------------------------------- topics
    def list_topics(self, user_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM expert_topics WHERE user_id=? ORDER BY evidence_count DESC, topic",
            (user_id,),
        ).fetchall()
        return [_row_topic(r) for r in rows]

    def delete_generated_topics(self, user_id: str) -> None:
        self.conn.execute(
            "DELETE FROM expert_topics WHERE user_id=? AND source='generated'", (user_id,)
        )

    def upsert_topic(self, user_id: str, topic: str, **fields: Any) -> None:
        """部分更新主题：未传字段沿用旧值；新主题补默认值。"""
        row = self.conn.execute(
            "SELECT * FROM expert_topics WHERE user_id=? AND topic=?", (user_id, topic)
        ).fetchone()
        old = _row_topic(row) if row else {}
        aliases = fields.get("aliases", old.get("aliases_json", []))
        self.conn.execute(
            """INSERT OR REPLACE INTO expert_topics
               (user_id, topic, aliases_json, level, evidence_count, visibility, source, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                user_id, topic, json.dumps(aliases or [], ensure_ascii=False),
                fields.get("level", old.get("level", "了解")),
                int(fields.get("evidence_count", old.get("evidence_count", 0)) or 0),
                fields.get("visibility", old.get("visibility", "private")),
                fields.get("source", old.get("source", "generated")),
                now_iso(),
            ),
        )

    def update_topic_visibility(self, user_id: str, topic: str, visibility: str) -> bool:
        cur = self.conn.execute(
            "UPDATE expert_topics SET visibility=?, updated_at=? WHERE user_id=? AND topic=?",
            (visibility, now_iso(), user_id, topic),
        )
        return cur.rowcount > 0

    def update_generated_topics_visibility(self, user_id: str, visibility: str) -> None:
        self.conn.execute(
            "UPDATE expert_topics SET visibility=?, updated_at=? "
            "WHERE user_id=? AND source='generated'",
            (visibility, now_iso(), user_id),
        )

    # --------------------------------------------------------------- scores
    def list_scores(self, user_id: Optional[str] = None) -> list[dict]:
        if user_id:
            rows = self.conn.execute(
                "SELECT * FROM expert_scores WHERE user_id=?", (user_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM expert_scores").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["breakdown"] = _loads(d.pop("breakdown_json", "{}"), {})
            out.append(d)
        return out

    def clear_scores(self, user_id: str) -> None:
        self.conn.execute("DELETE FROM expert_scores WHERE user_id=?", (user_id,))

    def upsert_score(self, user_id: str, topic: str, **fields: Any) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO expert_scores
               (user_id, topic, domain, score, evidence_count, solved_count,
                verified_count, project_count, last_active_at, confidence,
                breakdown_json, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                user_id, topic, fields.get("domain", ""),
                float(fields.get("score", 0) or 0),
                int(fields.get("evidence_count", 0) or 0),
                int(fields.get("solved_count", 0) or 0),
                int(fields.get("verified_count", 0) or 0),
                int(fields.get("project_count", 0) or 0),
                fields.get("last_active_at") or None,
                float(fields.get("confidence", 0) or 0),
                json.dumps(fields.get("breakdown", {}), ensure_ascii=False),
                now_iso(),
            ),
        )

    # ------------------------------------------------------------- evidence
    def clear_evidence(self, user_id: str) -> None:
        self.conn.execute("DELETE FROM expert_evidence WHERE user_id=?", (user_id,))

    def add_evidence(self, user_id: str, topic: str, evidence_type: str,
                     weight: float, card_id: str = "", project_id: str = "",
                     created_at: Optional[str] = None) -> None:
        self.conn.execute(
            """INSERT INTO expert_evidence
               (user_id, topic, card_id, project_id, evidence_type, weight, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (user_id, topic, card_id or "", project_id or "", evidence_type,
             float(weight or 0), created_at or now_iso()),
        )

    def list_evidence(self, user_id: str, topic: Optional[str] = None,
                      limit: int = 200) -> list[dict]:
        sql = "SELECT * FROM expert_evidence WHERE user_id=?"
        params: list[Any] = [user_id]
        if topic:
            sql += " AND topic=?"
            params.append(topic)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------- requests
    def create_request(self, from_user: str, to_user: str, question: str,
                       domain: str = "", topic: str = "", anonymous: bool = False) -> str:
        rid = "req_" + uuid.uuid4().hex[:10]
        self.conn.execute(
            """INSERT INTO expert_requests
               (request_id, from_user, to_user, question, domain, topic,
                anonymous, status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (rid, from_user, to_user, question, domain, topic,
             int(anonymous), "pending", now_iso()),
        )
        return rid

    def get_request(self, request_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM expert_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_requests(self, user_id: str, direction: str = "inbox",
                      status: Optional[str] = None, limit: int = 50) -> list[dict]:
        col = "to_user" if direction == "inbox" else "from_user"
        sql = f"SELECT * FROM expert_requests WHERE {col}=?"
        params: list[Any] = [user_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def count_requests_today(self, from_user: str, to_user: str) -> int:
        day = datetime.now().astimezone().strftime("%Y-%m-%d")
        row = self.conn.execute(
            "SELECT COUNT(*) FROM expert_requests WHERE from_user=? AND to_user=? "
            "AND created_at LIKE ?",
            (from_user, to_user, day + "%"),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def update_request_status(self, request_id: str, status: str) -> bool:
        cur = self.conn.execute(
            "UPDATE expert_requests SET status=?, responded_at=? WHERE request_id=?",
            (status, now_iso(), request_id),
        )
        return cur.rowcount > 0

    # ---------------------------------------------------------------- audit
    def audit(self, user_id: str, action: str, detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO expert_audit_log (user_id, action, detail_json, created_at)"
            " VALUES (?,?,?,?)",
            (user_id, action, json.dumps(detail or {}, ensure_ascii=False, default=str),
             now_iso()),
        )

    def list_audit(self, user_id: str, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM expert_audit_log WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, max(1, int(limit))),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = _loads(d.pop("detail_json", "{}"), {})
            out.append(d)
        return out


_store: Optional[ExpertStore] = None


def get_expert_store(db_path: str | Path | None = None) -> ExpertStore:
    global _store
    if _store is None or db_path is not None:
        _store = ExpertStore(db_path or DB_PATH)
    return _store
