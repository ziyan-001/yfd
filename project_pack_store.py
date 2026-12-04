# -*- coding: utf-8 -*-
"""项目知识资产包持久化层。

定位：项目上下文里的「经验资产」快照，与 fragments / daily_reports /
projects 同库存放（默认 fragments.db），便于按 project_id 与项目成员联查。

五张核心表 + 一张事件队列表：
  - project_knowledge_packs   资产包主表（项目 / 版本 / 状态 / 签名）
  - project_pack_sections     章节表（九个固定章节，正文 + 条目 JSON）
  - project_pack_evidence     证据表（绑定 fragment / card / report / todo / project）
  - project_pack_reviews      审核记录表（生成 / 编辑 / 发布 / 撤回 / 导出 / 权限变更）
  - project_pack_state        项目级状态（可见范围 / 签名 / 每日与每周检查水位）
  - project_pack_events       轻量事件队列（写操作触发、去抖后处理）

状态口径：draft（草稿）/ published（已发布）/ stale（已发布但有新变化待确认）/
withdrawn（已撤回，保留历史版本）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))

_JSON_COLUMNS = {
    "section_fingerprints", "items", "meta", "before", "after",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_knowledge_packs (
    pack_id             TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL,
    version             INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'draft',   -- draft / published / stale / withdrawn
    visibility          TEXT NOT NULL DEFAULT 'project', -- project / domain / company
    title               TEXT NOT NULL DEFAULT '',
    summary             TEXT,
    source_signature    TEXT,
    section_fingerprints TEXT,                            -- JSON dict[section_type]=fingerprint
    created_by          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    published_at        TEXT,
    published_by        TEXT,
    withdrawn_at        TEXT,
    llm_used            INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pack_project_version
    ON project_knowledge_packs(project_id, version);
CREATE INDEX IF NOT EXISTS idx_pack_project ON project_knowledge_packs(project_id, status);

CREATE TABLE IF NOT EXISTS project_pack_sections (
    section_id          TEXT PRIMARY KEY,
    pack_id             TEXT NOT NULL,
    section_type        TEXT NOT NULL,
    title               TEXT NOT NULL,
    body                TEXT,
    items               TEXT,                              -- JSON list[dict]
    fingerprint         TEXT,
    sort_order          INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_section_pack_type
    ON project_pack_sections(pack_id, section_type);

CREATE TABLE IF NOT EXISTS project_pack_evidence (
    evidence_id         TEXT PRIMARY KEY,
    pack_id             TEXT NOT NULL,
    section_type        TEXT NOT NULL,
    evidence_type       TEXT NOT NULL,                     -- fragment / card / report / todo / project / member
    ref_id              TEXT NOT NULL,
    title               TEXT,
    snippet             TEXT,
    confidence          REAL,
    weight              REAL,
    meta                TEXT,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_pack
    ON project_pack_evidence(pack_id, section_type);

CREATE TABLE IF NOT EXISTS project_pack_reviews (
    review_id           TEXT PRIMARY KEY,
    pack_id             TEXT,
    project_id          TEXT NOT NULL,
    action              TEXT NOT NULL,                     -- generate/edit/publish/withdraw/export/visibility/refresh/delete_item
    actor               TEXT,
    before              TEXT,
    after               TEXT,
    detail              TEXT,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pack_review_project
    ON project_pack_reviews(project_id, created_at);

CREATE TABLE IF NOT EXISTS project_pack_state (
    project_id          TEXT PRIMARY KEY,
    visibility          TEXT NOT NULL DEFAULT 'project',
    source_signature    TEXT,
    last_checked_date   TEXT,
    last_weekly_date    TEXT,
    last_generated_at   TEXT,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_pack_events (
    event_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          TEXT NOT NULL,
    kind                TEXT NOT NULL,                     -- card / fragment / report / todo / member / signature / manual
    ref_id              TEXT,
    status              TEXT NOT NULL DEFAULT 'pending',   -- pending / processed / failed / skipped
    attempts            INTEGER NOT NULL DEFAULT 0,
    error               TEXT,
    created_at          TEXT NOT NULL,
    processed_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_pack_event_pending
    ON project_pack_events(status, project_id, created_at);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_pack_id(project_id: str, version: int) -> str:
    return f"pack_{project_id}_{version}_{uuid.uuid4().hex[:6]}"


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _loads(s: Any, default: Any) -> Any:
    if isinstance(s, str):
        try:
            return json.loads(s)
        except (json.JSONDecodeError, TypeError):
            return default
    return s if s is not None else default


class ProjectPackStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # autocommit + WAL：与 fragments / daily_reports / projects 同库，读不阻塞写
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

    # ------------------------------------------------------------- packs
    def get_pack(self, pack_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_knowledge_packs WHERE pack_id=?", (pack_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def next_version(self, project_id: str) -> int:
        row = self.conn.execute(
            "SELECT MAX(version) FROM project_knowledge_packs WHERE project_id=?",
            (project_id,),
        ).fetchone()
        return int(row[0] or 0) + 1

    def latest_pack(self, project_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_knowledge_packs WHERE project_id=?"
            " ORDER BY version DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def published_pack(self, project_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_knowledge_packs WHERE project_id=? AND status IN ('published','stale')"
            " ORDER BY version DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def get_pack_by_version(self, project_id: str, version: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_knowledge_packs WHERE project_id=? AND version=?",
            (project_id, version),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def list_packs(self, project_id: str, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM project_knowledge_packs WHERE project_id=?"
            " ORDER BY version DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def create_pack(
        self,
        project_id: str,
        version: int,
        created_by: str,
        visibility: str = "project",
        title: str = "",
        summary: str = "",
        source_signature: str = "",
        llm_used: bool = False,
    ) -> str:
        pid = new_pack_id(project_id, version)
        ts = now_iso()
        self.conn.execute(
            """INSERT INTO project_knowledge_packs
               (pack_id, project_id, version, status, visibility, title, summary,
                source_signature, section_fingerprints, created_by, created_at,
                updated_at, llm_used)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid, project_id, version, "draft", visibility or "project",
                title, summary, source_signature,
                json.dumps({}, ensure_ascii=False), created_by, ts, ts,
                int(bool(llm_used)),
            ),
        )
        own_state = self.get_state(project_id) or {}
        cur_vis = own_state.get("visibility") or "project"
        if cur_vis != (visibility or "project"):
            self.set_state(project_id, visibility=visibility or "project")
        return pid

    def update_pack(self, pack_id: str, **fields: Any) -> bool:
        allowed = {
            "status", "visibility", "title", "summary", "source_signature",
            "section_fingerprints", "published_at", "published_by",
            "withdrawn_at", "llm_used", "last_error",
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in ("section_fingerprints",) and not isinstance(v, str):
                v = json.dumps(v or {}, ensure_ascii=False)
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return False
        sets.append("updated_at=?")
        params.append(now_iso())
        params.append(pack_id)
        cur = self.conn.execute(
            f"UPDATE project_knowledge_packs SET {', '.join(sets)} WHERE pack_id=?",
            params,
        )
        return cur.rowcount > 0

    def replace_section(
        self,
        pack_id: str,
        section_type: str,
        title: str,
        body: str,
        items: list[dict],
        fingerprint: str,
        sort_order: int = 0,
    ) -> str:
        """章节按 (pack_id, section_type) 覆盖写，返回 section_id。"""
        row = self.conn.execute(
            "SELECT section_id FROM project_pack_sections WHERE pack_id=? AND section_type=?",
            (pack_id, section_type),
        ).fetchone()
        ts = now_iso()
        if row:
            sid = row["section_id"]
            self.conn.execute(
                """UPDATE project_pack_sections
                   SET title=?, body=?, items=?, fingerprint=?, sort_order=?, updated_at=?
                   WHERE section_id=?""",
                (title, body, json.dumps(items or [], ensure_ascii=False),
                 fingerprint, sort_order, ts, sid),
            )
        else:
            sid = new_id("sec")
            self.conn.execute(
                """INSERT INTO project_pack_sections
                   (section_id, pack_id, section_type, title, body, items,
                    fingerprint, sort_order, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (sid, pack_id, section_type, title, body,
                 json.dumps(items or [], ensure_ascii=False), fingerprint, sort_order, ts),
            )
        return sid

    def list_sections(self, pack_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM project_pack_sections WHERE pack_id=? ORDER BY sort_order ASC",
            (pack_id,),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def get_section(self, pack_id: str, section_type: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_pack_sections WHERE pack_id=? AND section_type=?",
            (pack_id, section_type),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def clear_evidence(self, pack_id: str, section_type: Optional[str] = None) -> None:
        if section_type:
            self.conn.execute(
                "DELETE FROM project_pack_evidence WHERE pack_id=? AND section_type=?",
                (pack_id, section_type),
            )
        else:
            self.conn.execute("DELETE FROM project_pack_evidence WHERE pack_id=?", (pack_id,))

    def add_evidence(
        self,
        pack_id: str,
        section_type: str,
        evidence_type: str,
        ref_id: str,
        title: str = "",
        snippet: str = "",
        confidence: Optional[float] = None,
        weight: Optional[float] = None,
        meta: Optional[dict] = None,
    ) -> str:
        eid = new_id("ev")
        self.conn.execute(
            """INSERT INTO project_pack_evidence
               (evidence_id, pack_id, section_type, evidence_type, ref_id, title,
                snippet, confidence, weight, meta, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                eid, pack_id, section_type, evidence_type, ref_id, title,
                snippet, confidence, weight,
                json.dumps(meta or {}, ensure_ascii=False), now_iso(),
            ),
        )
        return eid

    def list_evidence(self, pack_id: str, section_type: Optional[str] = None) -> list[dict]:
        if section_type:
            rows = self.conn.execute(
                "SELECT * FROM project_pack_evidence WHERE pack_id=? AND section_type=?"
                " ORDER BY created_at ASC",
                (pack_id, section_type),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM project_pack_evidence WHERE pack_id=? ORDER BY created_at ASC",
                (pack_id,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def add_review(
        self,
        project_id: str,
        action: str,
        actor: str = "",
        pack_id: Optional[str] = None,
        before: Any = None,
        after: Any = None,
        detail: str = "",
    ) -> str:
        rid = new_id("rev")
        self.conn.execute(
            """INSERT INTO project_pack_reviews
               (review_id, pack_id, project_id, action, actor, before, after,
                detail, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                rid, pack_id, project_id, action, actor,
                json.dumps(before, ensure_ascii=False) if before is not None else None,
                json.dumps(after, ensure_ascii=False) if after is not None else None,
                detail, now_iso(),
            ),
        )
        return rid

    def list_reviews(self, project_id: str, limit: int = 100) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM project_pack_reviews WHERE project_id=?"
            " ORDER BY created_at DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------- state
    def get_state(self, project_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM project_pack_state WHERE project_id=?", (project_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def ensure_state(self, project_id: str) -> dict:
        st = self.get_state(project_id)
        if st:
            return st
        ts = now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO project_pack_state"
            " (project_id, visibility, updated_at) VALUES (?,?,?)",
            (project_id, "project", ts),
        )
        return self.get_state(project_id) or {
            "project_id": project_id, "visibility": "project",
            "source_signature": "", "last_checked_date": "", "last_weekly_date": "",
            "last_generated_at": "", "updated_at": ts,
        }

    def set_state(self, project_id: str, **fields: Any) -> None:
        allowed = {
            "visibility", "source_signature", "last_checked_date",
            "last_weekly_date", "last_generated_at",
        }
        self.ensure_state(project_id)
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                params.append(v)
        if not sets:
            return
        sets.append("updated_at=?")
        params.append(now_iso())
        params.append(project_id)
        self.conn.execute(
            f"UPDATE project_pack_state SET {', '.join(sets)} WHERE project_id=?",
            params,
        )

    # ------------------------------------------------------------- events
    def add_event(self, project_id: str, kind: str, ref_id: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO project_pack_events (project_id, kind, ref_id, status,"
            " attempts, created_at) VALUES (?,?,?,?,?,?)",
            (project_id, kind or "manual", ref_id, "pending", 0, now_iso()),
        )
        return int(cur.lastrowid)

    def pending_projects(self, older_than_seconds: float) -> list[dict]:
        """去抖：只取最早事件已超过阈值、且仍有 pending 事件的项目。"""
        cutoff = time.time() - max(0.0, float(older_than_seconds))
        cutoff_iso = datetime.fromtimestamp(cutoff).astimezone().isoformat(timespec="seconds")
        rows = self.conn.execute(
            """SELECT project_id, MIN(created_at) AS oldest, COUNT(*) AS n
               FROM project_pack_events
               WHERE status='pending'
               GROUP BY project_id
               HAVING oldest <= ?
               ORDER BY oldest ASC""",
            (cutoff_iso,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_pending_events(self, project_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM project_pack_events WHERE project_id=? AND status='pending'"
            " ORDER BY created_at ASC",
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_events(self, project_id: str, status: str, error: str = "",
                    attempts: Optional[int] = None) -> None:
        ts = now_iso()
        if attempts is None:
            self.conn.execute(
                "UPDATE project_pack_events SET status=?, error=?, processed_at=?"
                " WHERE project_id=? AND status='pending'",
                (status, error, ts, project_id),
            )
        else:
            self.conn.execute(
                "UPDATE project_pack_events SET status=?, error=?, attempts=?, processed_at=?"
                " WHERE project_id=? AND status='pending'",
                (status, error, attempts, ts, project_id),
            )

    def touch_event_attempts(self, project_id: str, error: str) -> None:
        self.conn.execute(
            "UPDATE project_pack_events SET attempts=attempts+1, error=?"
            " WHERE project_id=? AND status='pending'",
            (error, project_id),
        )

    def count_pending(self) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM project_pack_events WHERE status='pending'"
        ).fetchone()[0])


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _JSON_COLUMNS:
        if k in d and isinstance(d.get(k), str):
            d[k] = _loads(d[k], [] if k == "items" else {})
    return d


# ----------------------------------------------------------- 模块级单例
_store: Optional[ProjectPackStore] = None


def get_project_pack_store(db_path: str | Path | None = None) -> ProjectPackStore:
    global _store
    if _store is None or db_path is not None:
        _store = ProjectPackStore(db_path or DB_PATH)
    return _store
