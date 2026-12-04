# -*- coding: utf-8 -*-
"""项目（project）持久化层 —— 个人经历回溯的时间与归属维度。

定位：**自动归纳产物的持久化层**（非人工录入台账）。真实运行时由
`summarize_projects` 从碎片+日报按时间窗口归纳生成，落库缓存并回填
`fragment.project_id`；mock 冷启动用 `mock_data/projects.yaml` 的 8 条固化结果。
没有明确归属的碎片不强加 project_id（留空）。

字段锚定《数据模型与字段定义》§4.4 + mock_data/schema.yaml 的 project 契约：
  project_id / name / owner_id / domain / role / start_date / end_date /
  status / members / description / sensitivity_notes / source / created_at

与 fragments / daily_reports / user_profiles 同库存放（fragments.db）：
  - fragment.project_id 外键式引用本表（不强制约束，零丢失）；
  - 同库便于 project_timeline 联查碎片与日报（同一窗口）。
状态：active（进行中）/ archived（已归档）。end_date 为空表示进行中。
source：mock（种子导入）/ auto（自动归纳）/ manual（人工标注）。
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

_JSON_COLUMNS = {"members"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    owner_id            TEXT,                   -- 负责人 user_id（对齐 mock owner_id）
    domain              TEXT,
    role                TEXT,                   -- 负责人在该项目的角色（对齐 mock role）
    start_date          TEXT NOT NULL,          -- YYYY-MM-DD，回溯窗口下界
    end_date            TEXT,                   -- YYYY-MM-DD；NULL 表示进行中
    status              TEXT NOT NULL DEFAULT 'active', -- active / archived
    members             TEXT,                   -- JSON list[user_id]，可选
    description         TEXT,                   -- markdown，可选
    sensitivity_notes   TEXT,                   -- 脱敏/演示说明（mock 契约字段）
    source              TEXT NOT NULL DEFAULT 'mock', -- mock / auto / manual
    created_at          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_members (
    project_id          TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'member', -- owner / member
    joined_at           TEXT NOT NULL,
    PRIMARY KEY (project_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_pm_user ON project_members(user_id);
CREATE TABLE IF NOT EXISTS project_access_requests (
    request_id          TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    reason              TEXT,
    status              TEXT NOT NULL DEFAULT 'pending', -- pending / approved / rejected / withdrawn
    created_at          TEXT NOT NULL,
    decided_at          TEXT,
    decided_by          TEXT,
    decide_note         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_par_pending
    ON project_access_requests(project_id, user_id) WHERE status='pending';
CREATE INDEX IF NOT EXISTS idx_par_project_status
    ON project_access_requests(project_id, status);
"""

# 索引单独执行：必须在 _migrate 补列之后，否则旧库 owner_id 列不存在会报错
_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_projects_domain ON projects(domain);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库迁移：补 owner_id / role / sensitivity_notes 列。幂等，不丢数据。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
    for col, decl in (
        ("owner_id", "TEXT"),
        ("role", "TEXT"),
        ("sensitivity_notes", "TEXT"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {col} {decl}")
    conn.commit()


def new_project_id() -> str:
    return f"prj_{uuid.uuid4().hex[:8]}"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


class ProjectStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # autocommit + WAL：与 fragment_store / daily_report_store 同库，互不阻塞
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(_SCHEMA)   # 建表（新库含新列；旧库不变）
        _migrate(self.conn)                # 旧库补 owner_id/role/sensitivity_notes
        self.conn.executescript(_INDEXES)  # 建索引（此时列一定齐全）
        self._ensure_owner_members()       # 存量项目负责人补登为成员（幂等）
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- queries
    def get(self, project_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM projects WHERE project_id=?", (project_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def get_by_name(self, name: str, domain: Optional[str] = None) -> Optional[dict]:
        if domain:
            row = self.conn.execute(
                "SELECT * FROM projects WHERE name=? AND domain=?", (name, domain)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM projects WHERE name=?", (name,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def list_projects(
        self,
        domain: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        where: list[str] = []
        params: list[Any] = []
        if domain:
            where.append("domain=?"); params.append(domain)
        if status:
            where.append("status=?"); params.append(status)
        sql = "SELECT * FROM projects"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY start_date DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def count(self, status: Optional[str] = None) -> int:
        if status:
            return self.conn.execute(
                "SELECT COUNT(*) FROM projects WHERE status=?", (status,)
            ).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]

    # ------------------------------------------------------------- writes
    def create(
        self,
        name: str,
        domain: str,
        start_date: str,
        end_date: Optional[str] = None,
        owner_id: Optional[str] = None,
        role: Optional[str] = None,
        members: Optional[list[str]] = None,
        description: str = "",
        sensitivity_notes: str = "",
        source: str = "mock",
        project_id: Optional[str] = None,
    ) -> tuple[str, bool]:
        """幂等创建：同 project_id 或 (name, domain) 已存在则返回已有。返回 (project_id, created)。

        project_id 可由调用方指定（mock 导入用 mock_data 的 proj_001…），不指定则生成。
        """
        if project_id:
            existing = self.get(project_id)
            if existing:
                return existing["project_id"], False
        existing = self.get_by_name(name, domain)
        if existing:
            return existing["project_id"], False
        pid = project_id or new_project_id()
        ts = now_iso()
        self.conn.execute(
            """INSERT INTO projects
               (project_id, name, owner_id, domain, role, start_date, end_date,
                status, members, description, sensitivity_notes, source, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid, name, owner_id, domain, role, start_date, end_date, "active",
                json.dumps(members or [], ensure_ascii=False),
                description, sensitivity_notes, source, ts,
            ),
        )
        self.conn.commit()
        if owner_id:
            self.add_member(pid, owner_id, role="owner")
        for uid in (members or []):
            self.add_member(pid, uid, role="member")
        return pid, True

    def update(self, project_id: str, **fields: Any) -> bool:
        """部分更新：仅更新传入字段。members 传 list 自动序列化。返回是否命中。"""
        allowed = {
            "name", "owner_id", "domain", "role", "start_date", "end_date", "status",
            "members", "description", "sensitivity_notes", "source",
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "members" and isinstance(v, list):
                v = json.dumps(v, ensure_ascii=False)
            sets.append(f"{k}=?")
            params.append(v)
        if not sets:
            return False
        params.append(project_id)
        cur = self.conn.execute(
            f"UPDATE projects SET {', '.join(sets)} WHERE project_id=?", params
        )
        self.conn.commit()
        return cur.rowcount > 0

    def archive(self, project_id: str) -> bool:
        return self.update(project_id, status="archived")

    # ------------------------------------------------------------- members
    def _ensure_owner_members(self) -> None:
        """存量项目：把 owner_id 补登为 owner 成员（幂等，不覆盖已有记录）。"""
        rows = self.conn.execute(
            "SELECT project_id, owner_id FROM projects WHERE owner_id IS NOT NULL AND owner_id<>''"
        ).fetchall()
        ts = now_iso()
        for r in rows:
            self.conn.execute(
                "INSERT OR IGNORE INTO project_members (project_id, user_id, role, joined_at)"
                " VALUES (?,?,?,?)",
                (r["project_id"], r["owner_id"], "owner", ts),
            )
        self.conn.commit()

    def add_member(self, project_id: str, user_id: str, role: str = "member") -> bool:
        """添加项目成员（幂等）。返回是否新插入。"""
        if not project_id or not user_id:
            return False
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO project_members (project_id, user_id, role, joined_at)"
            " VALUES (?,?,?,?)",
            (project_id, user_id, role, now_iso()),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def remove_member(self, project_id: str, user_id: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM project_members WHERE project_id=? AND user_id=?",
            (project_id, user_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_members(self, project_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM project_members WHERE project_id=? ORDER BY role='owner' DESC, joined_at ASC",
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def is_member(self, project_id: str, user_id: str) -> bool:
        if not project_id or not user_id:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM project_members WHERE project_id=? AND user_id=? LIMIT 1",
            (project_id, user_id),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------- 权限申请
    def create_access_request(self, project_id: str, user_id: str,
                              reason: str = "") -> dict:
        """创建项目权限申请；已有待审核申请时直接复用。"""
        if not project_id or not user_id:
            return {"request_id": "", "status": "invalid", "created": False}
        if self.is_member(project_id, user_id):
            return {"request_id": "", "status": "member", "created": False}
        row = self.conn.execute(
            "SELECT * FROM project_access_requests"
            " WHERE project_id=? AND user_id=? AND status='pending' LIMIT 1",
            (project_id, user_id),
        ).fetchone()
        if row:
            out = dict(row)
            out["created"] = False
            return out
        request_id = f"par_{uuid.uuid4().hex[:8]}"
        created_at = now_iso()
        self.conn.execute(
            "INSERT INTO project_access_requests"
            " (request_id, project_id, user_id, reason, status, created_at)"
            " VALUES (?,?,?,?, 'pending', ?)",
            (request_id, project_id, user_id, (reason or "").strip(), created_at),
        )
        self.conn.commit()
        return {"request_id": request_id, "project_id": project_id,
                "user_id": user_id, "reason": (reason or "").strip(),
                "status": "pending", "created_at": created_at, "created": True}

    def get_access_request(self, request_id: str) -> Optional[dict]:
        if not request_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM project_access_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_access_requests(self, project_id: str,
                             status: str = "pending") -> list[dict]:
        sql = "SELECT * FROM project_access_requests WHERE project_id=?"
        params: list[Any] = [project_id]
        if status and status != "all":
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_owned_pending_access(self, owner_id: str,
                                  status: str = "pending",
                                  limit: int = 100) -> list[dict]:
        """负责人视角：我负责项目下的权限申请。"""
        if not owner_id:
            return []
        sql = (
            "SELECT r.*, p.name AS project_name, p.domain AS project_domain"
            " FROM project_access_requests r"
            " JOIN projects p ON p.project_id=r.project_id"
            " WHERE p.owner_id=?"
        )
        params: list[Any] = [owner_id]
        if status and status != "all":
            sql += " AND r.status=?"
            params.append(status)
        sql += " ORDER BY r.created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit or 100), 500)))
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def has_pending_access_request(self, project_id: str, user_id: str) -> bool:
        if not project_id or not user_id:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM project_access_requests"
            " WHERE project_id=? AND user_id=? AND status='pending' LIMIT 1",
            (project_id, user_id),
        ).fetchone()
        return row is not None

    def decide_access_request(self, request_id: str, status: str,
                              actor: str, note: str = "") -> Optional[dict]:
        """审批权限申请；通过时自动加入项目成员。"""
        if status not in ("approved", "rejected"):
            return None
        req = self.get_access_request(request_id)
        if not req or req.get("status") != "pending":
            return None
        self.conn.execute(
            "UPDATE project_access_requests"
            " SET status=?, decided_at=?, decided_by=?, decide_note=?"
            " WHERE request_id=? AND status='pending'",
            (status, now_iso(), actor, (note or "").strip(), request_id),
        )
        self.conn.commit()
        if status == "approved":
            self.add_member(req["project_id"], req["user_id"], role="member")
        return self.get_access_request(request_id)

    def list_projects_for_user(self, user_id: str, status: Optional[str] = None) -> list[dict]:
        """我参与的项目：负责人或成员关系命中（项目成员表为准）。"""
        if not user_id:
            return []
        sql = (
            "SELECT p.* FROM projects p"
            " JOIN project_members m ON m.project_id=p.project_id"
            " WHERE m.user_id=?"
        )
        params: list[Any] = [user_id]
        if status:
            sql += " AND p.status=?"
            params.append(status)
        sql += " ORDER BY p.start_date DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_memberships(self, user_id: str) -> list[dict]:
        """我加入的项目关系（含 joined_at），用于「项目加入」类前置提醒。"""
        if not user_id:
            return []
        rows = self.conn.execute(
            "SELECT project_id, role, joined_at FROM project_members WHERE user_id=?",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_owned_projects(self, user_id: str, status: Optional[str] = None) -> list[dict]:
        """我负责的项目（仅 owner_id 命中）。"""
        if not user_id:
            return []
        sql = "SELECT * FROM projects WHERE owner_id=?"
        params: list[Any] = [user_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY start_date DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------- timeline
    def timeline(
        self, user_id: str, project_id: str
    ) -> Optional[dict]:
        """project_timeline 的 store 层实现：取项目窗口内该用户的碎片 + 日报。

        返回 {project, fragments, reports}；fragments 按 date 升序，reports 按 date 升序。
        project 不存在返回 None。窗口上界：end_date 为空则用今天（进行中）。
        碎片既返回 project_id 匹配的，也返回窗口内该用户的全部（标注归属），
        因为 L2 未回填 project_id 的碎片不应被漏掉。
        """
        project = self.get(project_id)
        if not project:
            return None
        start = project["start_date"]
        end = project["end_date"] or today()
        # 窗口内该用户的碎片（含未填 project_id 的，调用方按 project_id 高亮归属）
        frag_rows = self.conn.execute(
            """SELECT * FROM fragments
               WHERE user_id=? AND date>=? AND date<=?
               ORDER BY date ASC, captured_at ASC""",
            (user_id, start, end),
        ).fetchall()
        fragments = [dict(r) for r in frag_rows]
        # 同窗口日报（daily 类型）
        rep_rows = self.conn.execute(
            """SELECT * FROM daily_reports
               WHERE user_id=? AND date>=? AND date<=? AND report_type='daily'
               ORDER BY date ASC""",
            (user_id, start, end),
        ).fetchall()
        reports = [dict(r) for r in rep_rows]
        return {"project": project, "fragments": fragments, "reports": reports}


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
            d[k] = _loads(v, [])
    return d


# ----------------------------------------------------------- 模块级单例
_store: Optional[ProjectStore] = None


def get_project_store(db_path: str | Path | None = None) -> ProjectStore:
    global _store
    if _store is None or db_path is not None:
        _store = ProjectStore(db_path or DB_PATH)
    return _store
