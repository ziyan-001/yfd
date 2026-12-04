# -*- coding: utf-8 -*-
"""待办中心持久化层。

把日报里的 todo 聚合为可勾选的待办，并支持手动新增、截止日期、完成状态。
与 fragments / daily_reports 同库存于 fragments.db；日报重建时按 source_ref
增量同步，未变化的待办保留完成状态。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS todos (
    todo_id     TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    text        TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'manual',  -- report / manual
    source_ref  TEXT,                            -- 日报 report_id
    date        TEXT,                            -- 归属日期 YYYY-MM-DD
    due_date    TEXT,                            -- 截止日期 YYYY-MM-DD
    done        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_todos_unique ON todos(user_id, date, text);
CREATE INDEX IF NOT EXISTS idx_todos_user_done ON todos(user_id, done);
CREATE INDEX IF NOT EXISTS idx_todos_source ON todos(source, source_ref);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["done"] = bool(d.get("done"))
    return d


def _parse_report_todos(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    out: list[str] = []
    for it in items if isinstance(items, list) else []:
        text = it if isinstance(it, str) else (it.get("text") if isinstance(it, dict) else "")
        text = (text or "").strip()
        if text and text not in out:
            out.append(text)
    return out


class TodoStore:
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

    # ------------------------------------------------------------ 同步
    def sync_report(self, user_id: str, date: str, report_id: str,
                    texts: list[str]) -> None:
        """把一个日报的 todo 同步进待办表；未变化的保留完成状态。"""
        cleaned = []
        for t in texts or []:
            t = (t or "").strip()
            if t and t not in cleaned:
                cleaned.append(t)

        existing = {
            r["text"]: r for r in self.conn.execute(
                "SELECT todo_id, text, done FROM todos "
                "WHERE user_id=? AND date=? AND source='report' AND source_ref=?",
                (user_id, date, report_id),
            ).fetchall()
        }
        stamp = now_iso()
        for text in cleaned:
            if text in existing:
                self.conn.execute(
                    "UPDATE todos SET updated_at=? WHERE todo_id=?",
                    (stamp, existing[text]["todo_id"]),
                )
                continue
            self.conn.execute(
                "INSERT INTO todos (todo_id, user_id, text, source, source_ref, "
                "date, due_date, done, created_at, updated_at) "
                "VALUES (?, ?, ?, 'report', ?, ?, NULL, 0, ?, ?) "
                "ON CONFLICT(user_id, date, text) DO UPDATE SET "
                "source='report', source_ref=excluded.source_ref, updated_at=excluded.updated_at",
                (f"todo_{uuid.uuid4().hex[:10]}", user_id, text, report_id, date, stamp, stamp),
            )

        keep = [t for t in cleaned]
        if keep:
            placeholders = ",".join("?" for _ in keep)
            self.conn.execute(
                f"DELETE FROM todos WHERE user_id=? AND date=? AND source='report' "
                f"AND source_ref=? AND text NOT IN ({placeholders})",
                (user_id, date, report_id, *keep),
            )
        else:
            self.conn.execute(
                "DELETE FROM todos WHERE user_id=? AND date=? AND source='report' AND source_ref=?",
                (user_id, date, report_id),
            )

    def sync_from_reports(self, user_id: str, date_from: Optional[str] = None,
                          date_to: Optional[str] = None) -> None:
        """从历史日报补全待办（首次进入待办中心时调用，幂等）。"""
        sql = "SELECT report_id, date, todo FROM daily_reports WHERE user_id=?"
        params: list = [user_id]
        if date_from:
            sql += " AND date>=?"
            params.append(date_from)
        if date_to:
            sql += " AND date<=?"
            params.append(date_to)
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return
        for r in rows:
            texts = _parse_report_todos(r["todo"])
            self.sync_report(user_id, r["date"], r["report_id"], texts)
        # 清理日报已删除后遗留的自动待办（不影响手动待办）
        self.conn.execute(
            "DELETE FROM todos WHERE source='report' AND source_ref IS NOT NULL "
            "AND source_ref NOT IN (SELECT report_id FROM daily_reports)"
        )

    def delete_by_report(self, report_id: str) -> None:
        self.conn.execute("DELETE FROM todos WHERE source='report' AND source_ref=?", (report_id,))

    # ------------------------------------------------------------ 查询 / 修改
    def stats(self, user_id: str) -> dict:
        today = datetime.now().strftime("%Y-%m-%d")
        row = self.conn.execute(
            """SELECT
                 SUM(CASE WHEN done=0 THEN 1 ELSE 0 END) AS open,
                 SUM(CASE WHEN done=0 AND (due_date=? OR (due_date IS NULL AND date=?)) THEN 1 ELSE 0 END) AS today,
                 SUM(CASE WHEN done=0 AND due_date IS NOT NULL AND due_date<? THEN 1 ELSE 0 END) AS overdue,
                 SUM(CASE WHEN done=1 THEN 1 ELSE 0 END) AS done,
                 COUNT(*) AS total
               FROM todos WHERE user_id=?""",
            (today, today, today, user_id),
        ).fetchone()
        return {
            "open": int(row["open"] or 0),
            "today": int(row["today"] or 0),
            "overdue": int(row["overdue"] or 0),
            "done": int(row["done"] or 0),
            "total": int(row["total"] or 0),
        }

    def list(self, user_id: str, status: str = "all", source: Optional[str] = None,
             date_from: Optional[str] = None, date_to: Optional[str] = None,
             sync: bool = True) -> dict:
        if sync:
            self.sync_from_reports(user_id, date_from, date_to)
        where = ["user_id=?"]
        params: list = [user_id]
        if status == "open":
            where.append("done=0")
        elif status == "done":
            where.append("done=1")
        if source:
            where.append("source=?")
            params.append(source)
        if date_from:
            where.append("date>=?")
            params.append(date_from)
        if date_to:
            where.append("date<=?")
            params.append(date_to)
        sql = (
            "SELECT * FROM todos WHERE " + " AND ".join(where) +
            " ORDER BY done ASC, CASE WHEN due_date IS NULL THEN 1 ELSE 0 END, "
            "due_date ASC, date DESC, created_at DESC"
        )
        items = [_row(r) for r in self.conn.execute(sql, params).fetchall()]
        return {"items": items, "stats": self.stats(user_id)}

    def create(self, user_id: str, text: str, date: Optional[str] = None,
               due_date: Optional[str] = None) -> dict:
        text = (text or "").strip()
        if not text:
            raise ValueError("empty_text")
        date = (date or "").strip() or datetime.now().strftime("%Y-%m-%d")
        due = (due_date or "").strip() or None
        stamp = now_iso()
        todo_id = f"todo_{uuid.uuid4().hex[:10]}"
        self.conn.execute(
            "INSERT INTO todos (todo_id, user_id, text, source, source_ref, date, "
            "due_date, done, created_at, updated_at) "
            "VALUES (?, ?, ?, 'manual', NULL, ?, ?, 0, ?, ?) "
            "ON CONFLICT(user_id, date, text) DO UPDATE SET updated_at=excluded.updated_at",
            (todo_id, user_id, text, date, due, stamp, stamp),
        )
        row = self.conn.execute(
            "SELECT * FROM todos WHERE user_id=? AND date=? AND text=?",
            (user_id, date, text),
        ).fetchone()
        return _row(row) if row else None

    def create_for_source(self, user_id: str, text: str, source: str,
                          source_ref: str, due_date: Optional[str] = None) -> Optional[dict]:
        """按来源幂等创建待办（缺口邀请等系统任务用）。

        同一 user + source + source_ref 只保留一条，重复调用直接返回已有记录。
        """
        text = (text or "").strip()
        if not text or not user_id or not source_ref:
            return None
        existing = self.conn.execute(
            "SELECT * FROM todos WHERE user_id=? AND source=? AND source_ref=? LIMIT 1",
            (user_id, source, source_ref),
        ).fetchone()
        if existing:
            return _row(existing)
        date = datetime.now().strftime("%Y-%m-%d")
        due = (due_date or "").strip() or None
        stamp = now_iso()
        todo_id = f"todo_{uuid.uuid4().hex[:10]}"
        self.conn.execute(
            "INSERT OR IGNORE INTO todos (todo_id, user_id, text, source, source_ref, "
            "date, due_date, done, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (todo_id, user_id, text, source, source_ref, date, due, stamp, stamp),
        )
        row = self.conn.execute(
            "SELECT * FROM todos WHERE user_id=? AND source=? AND source_ref=? LIMIT 1",
            (user_id, source, source_ref),
        ).fetchone()
        return _row(row) if row else None

    def get(self, todo_id: str, user_id: Optional[str] = None) -> Optional[dict]:
        sql = "SELECT * FROM todos WHERE todo_id=?"
        params: list = [todo_id]
        if user_id:
            sql += " AND user_id=?"
            params.append(user_id)
        row = self.conn.execute(sql, params).fetchone()
        return _row(row) if row else None

    def update(self, todo_id: str, user_id: str, patch: dict) -> Optional[dict]:
        sets: list[str] = []
        params: list = []
        if "text" in patch and patch["text"] is not None:
            text = str(patch["text"]).strip()
            if text:
                sets.append("text=?")
                params.append(text)
        if "done" in patch and patch["done"] is not None:
            sets.append("done=?")
            params.append(1 if patch["done"] else 0)
        if "due_date" in patch:
            due = str(patch["due_date"] or "").strip() or None
            sets.append("due_date=?")
            params.append(due)
        if not sets:
            return self.get(todo_id, user_id)
        sets.append("updated_at=?")
        params.append(now_iso())
        params.extend([todo_id, user_id])
        self.conn.execute(
            "UPDATE todos SET " + ", ".join(sets) + " WHERE todo_id=? AND user_id=?",
            params,
        )
        return self.get(todo_id, user_id)

    def delete(self, todo_id: str, user_id: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM todos WHERE todo_id=? AND user_id=?", (todo_id, user_id)
        )
        return cur.rowcount > 0


_store: Optional[TodoStore] = None


def get_todo_store() -> TodoStore:
    global _store
    if _store is None:
        _store = TodoStore()
    return _store
