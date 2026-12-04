# -*- coding: utf-8 -*-
"""日报（daily_report）持久化层 —— B 类基本存储单元。

字段严格锚定《数据模型与字段定义》§4.2，不臆造：
  report_id / user_id / date / fragments / summary / derived_experiences /
  pushed_public_refs / contains_sensitive / todo / status / created_at / confirmed_at

与 fragments 同库存放（fragments.db）：
  - 日报是当日碎片的聚合产物，属同一 B 类个人库域；
  - 同库便于 contains_sensitive 从碎片「纯继承」（任一引用碎片为 true 即 true）。
状态机：draft（汇总中）→ confirmed（用户已确认）→ archived。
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

_JSON_COLUMNS = {"fragments", "derived_experiences", "pushed_public_refs", "todo"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_reports (
    report_id            TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL,
    date                 TEXT NOT NULL,              -- YYYY-MM-DD（日报）/ 周期末日期（周报/月报）
    report_type          TEXT NOT NULL DEFAULT 'daily', -- daily / weekly / monthly
    fragments            TEXT,                       -- JSON list[fragment_id]
    summary              TEXT,                       -- markdown，Agent 生成，用户可编辑确认
    derived_experiences  TEXT,                       -- JSON list[knowledge_id]，当日提炼产出
    pushed_public_refs   TEXT,                       -- JSON list[knowledge_id]，强相关公开经验
    contains_sensitive   INTEGER NOT NULL DEFAULT 0, -- 由当日碎片纯继承
    todo                 TEXT,                       -- JSON list[string]，次日待办（预留）
    status               TEXT NOT NULL DEFAULT 'draft',  -- draft / confirmed / archived
    created_at           TEXT NOT NULL,
    confirmed_at         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_user_date ON daily_reports(user_id, date, report_type);
CREATE INDEX IF NOT EXISTS idx_daily_status ON daily_reports(status);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库迁移：补 report_type 列 + 把唯一索引从 (user_id,date) 扩为三元组。幂等。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_reports)").fetchall()}
    if "report_type" not in cols:
        conn.execute(
            "ALTER TABLE daily_reports ADD COLUMN report_type TEXT NOT NULL DEFAULT 'daily'"
        )
    # 重建唯一索引为 (user_id, date, report_type)：先删旧（可能是二元）再建
    conn.execute("DROP INDEX IF EXISTS idx_daily_user_date")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_user_date "
        "ON daily_reports(user_id, date, report_type)"
    )
    conn.commit()


def new_report_id(date: str) -> str:
    return f"rpt_{date}_{uuid.uuid4().hex[:6]}"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class DailyReportStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # autocommit + WAL：与 fragment_store 同库，读连接不阻塞写连接
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(_SCHEMA)
        _migrate(self.conn)  # 旧库补 report_type + 重建唯一索引（幂等）
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- queries
    def get(self, report_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM daily_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def get_by_date(
        self, user_id: str, date: str, report_type: str = "daily"
    ) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM daily_reports WHERE user_id=? AND date=? AND report_type=?",
            (user_id, date, report_type),
        ).fetchone()
        return _row_to_dict(row) if row else None

    def list_reports(
        self,
        status: Optional[str] = None,
        date_from: Optional[str] = None,
        report_type: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status=?"); params.append(status)
        if date_from:
            where.append("date>=?"); params.append(date_from)
        if report_type:
            where.append("report_type=?"); params.append(report_type)
        sql = "SELECT * FROM daily_reports"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY date DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_by_window(
        self,
        user_id: str,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        report_type: str = "daily",
        limit: int = 2000,
        offset: int = 0,
    ) -> list[dict]:
        """经历回顾窗口查询：某用户某期间内的日报，按日期升序。

        与 list_reports 不同：强制按 user_id 隔离，并支持 date_to 上界。
        """
        sql = "SELECT * FROM daily_reports WHERE user_id=?"
        params: list[Any] = [user_id]
        if date_from:
            sql += " AND date>=?"; params.append(date_from)
        if date_to:
            sql += " AND date<=?"; params.append(date_to)
        if report_type:
            sql += " AND report_type=?"; params.append(report_type)
        sql += " ORDER BY date ASC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def count(self, status: Optional[str] = None) -> int:
        if status:
            return self.conn.execute(
                "SELECT COUNT(*) FROM daily_reports WHERE status=?", (status,)
            ).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM daily_reports").fetchone()[0]

    # ------------------------------------------------------------- writes
    def create_draft(
        self,
        user_id: str,
        date: str,
        fragments: Optional[list[str]] = None,
        summary: str = "",
        report_type: str = "daily",
    ) -> tuple[str, bool]:
        """幂等创建草稿。已存在同 (user_id, date, report_type) → 返回已有，不重复建。

        report_type: daily / weekly / monthly。返回 (report_id, created)。
        """
        existing = self.get_by_date(user_id, date, report_type)
        if existing:
            return existing["report_id"], False

        rid = new_report_id(f"{report_type}_{date}")
        ts = now_iso()
        try:
            self.conn.execute(
                """INSERT INTO daily_reports
                   (report_id, user_id, date, report_type, fragments, summary,
                    derived_experiences, pushed_public_refs, contains_sensitive,
                    todo, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid, user_id, date, report_type,
                    json.dumps(fragments or [], ensure_ascii=False),
                    summary,
                    json.dumps([], ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    0,  # 初值 false，由 recompute_sensitive 从碎片继承
                    json.dumps([], ensure_ascii=False),
                    "draft", ts,
                ),
            )
            self.conn.commit()
            if fragments:
                self.recompute_sensitive(rid)  # 新建即从碎片继承敏感标记
            return rid, True
        except sqlite3.IntegrityError:
            # 并发下唯一约束冲突：归并为已存在
            row = self.get_by_date(user_id, date, report_type)
            return (row["report_id"] if row else rid), False

    def update_summary(self, report_id: str, summary: str) -> None:
        self.conn.execute(
            "UPDATE daily_reports SET summary=? WHERE report_id=?", (summary, report_id)
        )
        self.conn.commit()

    def set_fragments(self, report_id: str, fragment_ids: list[str]) -> None:
        """重置日报引用的碎片列表（重跑生成时刷新），并重算敏感继承。"""
        self.conn.execute(
            "UPDATE daily_reports SET fragments=? WHERE report_id=?",
            (json.dumps(list(fragment_ids), ensure_ascii=False), report_id),
        )
        self.conn.commit()
        self.recompute_sensitive(report_id)

    def add_fragments(self, report_id: str, fragment_ids: list[str]) -> None:
        """追加碎片到日报，去重。"""
        row = self.conn.execute(
            "SELECT fragments FROM daily_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if not row:
            return
        cur = _loads(row["fragments"], [])
        merged = list(dict.fromkeys(cur + list(fragment_ids)))
        self.conn.execute(
            "UPDATE daily_reports SET fragments=? WHERE report_id=?",
            (json.dumps(merged, ensure_ascii=False), report_id),
        )
        self.conn.commit()
        self.recompute_sensitive(report_id)  # 碎片变更后重算敏感继承

    def add_derived(self, report_id: str, knowledge_id: str) -> None:
        self._append_json_list(report_id, "derived_experiences", knowledge_id)

    def add_pushed_ref(self, report_id: str, knowledge_id: str) -> None:
        self._append_json_list(report_id, "pushed_public_refs", knowledge_id)

    def set_todo(self, report_id: str, todos: list[str]) -> None:
        self.conn.execute(
            "UPDATE daily_reports SET todo=? WHERE report_id=?",
            (json.dumps(todos or [], ensure_ascii=False), report_id),
        )
        self.conn.commit()

    def recompute_sensitive(self, report_id: str) -> bool:
        """按数据模型 §4.2 规则 3：contains_sensitive 由引用碎片纯继承。

        任一引用碎片 contains_sensitive=true 即为 true；无碎片为 false。
        直接查同库 fragments 表，返回最终布尔值。
        """
        row = self.conn.execute(
            "SELECT fragments FROM daily_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if not row:
            return False
        frag_ids = _loads(row["fragments"], [])
        if not frag_ids:
            val = 0
        else:
            placeholders = ",".join("?" * len(frag_ids))
            hit = self.conn.execute(
                f"SELECT MAX(contains_sensitive) FROM fragments WHERE fragment_id IN ({placeholders})",
                frag_ids,
            ).fetchone()[0]
            val = int(bool(hit))
        self.conn.execute(
            "UPDATE daily_reports SET contains_sensitive=? WHERE report_id=?",
            (val, report_id),
        )
        self.conn.commit()
        return bool(val)

    def confirm(self, report_id: str) -> None:
        self.conn.execute(
            "UPDATE daily_reports SET status='confirmed', confirmed_at=? WHERE report_id=?",
            (now_iso(), report_id),
        )
        self.conn.commit()

    def delete(self, report_id: str) -> bool:
        """删除一份日报（含草稿/已确认），返回是否删除成功。"""
        cur = self.conn.execute("DELETE FROM daily_reports WHERE report_id=?", (report_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def archive(self, report_id: str) -> None:
        self.conn.execute(
            "UPDATE daily_reports SET status='archived' WHERE report_id=?", (report_id,)
        )
        self.conn.commit()

    # ------------------------------------------------------------- internals
    def _append_json_list(self, report_id: str, column: str, value: str) -> None:
        row = self.conn.execute(
            f"SELECT {column} FROM daily_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if not row:
            return
        cur = _loads(row[column], [])
        if value not in cur:
            cur.append(value)
        self.conn.execute(
            f"UPDATE daily_reports SET {column}=? WHERE report_id=?",
            (json.dumps(cur, ensure_ascii=False), report_id),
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
            d[k] = _loads(v, [])
    d["contains_sensitive"] = bool(d.get("contains_sensitive", 0))
    return d


# ----------------------------------------------------------- 模块级单例
_store: Optional[DailyReportStore] = None


def get_daily_report_store(db_path: str | Path | None = None) -> DailyReportStore:
    global _store
    if _store is None or db_path is not None:
        _store = DailyReportStore(db_path or DB_PATH)
    return _store
