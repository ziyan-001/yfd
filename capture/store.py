# -*- coding: utf-8 -*-
"""capture-mcp 的本地持久化层（SQLite 单文件，仅本机，不上传）。

两张表：
  - capture_queue   Capture 队列（含已处理 / 已丢弃，按保留策略 purge）
  - capture_settings 键值配置（热键绑定、来源黑名单、保留天数等）

设计原则：
  - 连接 check_same_thread=False，热键线程 / Tkinter 线程 / MCP 调用线程均可读写；
  - 所有写操作即时 commit，保证浮窗点击即落盘、不丢失；
  - 不与知识库 knowledge.db 混库，采集队列可独立按来源撤回 / 清空。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from .models import (
    Capture, CaptureStatus, SourceType, UserIntent, new_capture_id, now_iso,
)

_PKG_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("CAPTURE_DATA_DIR", _PKG_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "capture.db"
IMG_DIR = DATA_DIR / "images"
IMG_DIR.mkdir(parents=True, exist_ok=True)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_queue (
    capture_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_ref TEXT,
    captured_at TEXT NOT NULL,
    captured_epoch REAL NOT NULL,
    raw_content TEXT,
    ocr_text TEXT,
    image_path TEXT,
    source_app TEXT,
    raw_meta TEXT,
    status TEXT NOT NULL DEFAULT 'raw',
    user_intent TEXT NOT NULL DEFAULT 'none',
    topic TEXT,
    experience_type TEXT,
    contains_sensitive INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cap_status ON capture_queue(status);
CREATE INDEX IF NOT EXISTS idx_cap_epoch ON capture_queue(captured_epoch);
CREATE INDEX IF NOT EXISTS idx_cap_intent ON capture_queue(user_intent);

CREATE TABLE IF NOT EXISTS capture_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 默认配置
_DEFAULTS: dict[str, Any] = {
    "hotkey.screenshot": "ctrl+alt+k",
    "hotkey.capture_selection": "ctrl+alt+c",
    "monitor.clipboard.enabled": False,
    "retention.days": 7,
    "source_blacklist": [],   # list[str]
    "first_run_screenshot": True,
    "first_run_clipboard": True,
}


class CaptureStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()
        self._seed_defaults()

    def _seed_defaults(self) -> None:
        for k, v in _DEFAULTS.items():
            cur = self.conn.execute("SELECT value FROM capture_settings WHERE key=?", (k,))
            if cur.fetchone() is None:
                self.conn.execute(
                    "INSERT INTO capture_settings(key,value) VALUES(?,?)",
                    (k, json.dumps(v, ensure_ascii=False)),
                )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value FROM capture_settings WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return _DEFAULTS.get(key, default)
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO capture_settings(key,value) VALUES(?,?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        self.conn.commit()

    def all_settings(self) -> dict[str, Any]:
        rows = self.conn.execute("SELECT key,value FROM capture_settings").fetchall()
        out = dict(_DEFAULTS)
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except (json.JSONDecodeError, TypeError):
                out[r["key"]] = r["value"]
        return out

    # ------------------------------------------------------------- blacklist
    def get_blacklist(self) -> list[str]:
        return list(self.get_setting("source_blacklist", []) or [])

    def set_blacklist_app(self, app: str, enabled: bool = True) -> list[str]:
        bl = self.get_blacklist()
        app = (app or "").strip()
        if not app:
            return bl
        if enabled and app not in bl:
            bl.append(app)
        elif not enabled and app in bl:
            bl.remove(app)
        self.set_setting("source_blacklist", bl)
        return bl

    def is_blacklisted(self, app: str) -> bool:
        app = (app or "").strip().lower()
        return any(b and b.lower() in app for b in self.get_blacklist())

    # ------------------------------------------------------------- capture CRUD
    def add_capture(
        self,
        source_type: SourceType | str,
        *,
        raw_content: str = "",
        ocr_text: str = "",
        image_path: str = "",
        source_app: str = "",
        source_ref: str = "",
        raw_meta: Optional[dict] = None,
        contains_sensitive: bool = False,
        error: str = "",
    ) -> Capture:
        cap = Capture(
            capture_id=new_capture_id(),
            source_type=source_type if isinstance(source_type, SourceType) else SourceType(source_type),
            source_ref=source_ref,
            raw_content=raw_content,
            ocr_text=ocr_text,
            image_path=image_path,
            source_app=source_app,
            raw_meta=raw_meta or {},
            contains_sensitive=contains_sensitive,
            error=error,
        )
        self._insert(cap)
        return cap

    def _insert(self, cap: Capture) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO capture_queue
               (capture_id, source_type, source_ref, captured_at, captured_epoch,
                raw_content, ocr_text, image_path, source_app, raw_meta,
                status, user_intent, topic, experience_type, contains_sensitive, error, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cap.capture_id, cap.source_type.value, cap.source_ref,
                cap.captured_at, cap.captured_epoch,
                cap.raw_content, cap.ocr_text, cap.image_path, cap.source_app,
                json.dumps(cap.raw_meta, ensure_ascii=False),
                cap.status.value, cap.user_intent.value, cap.topic, cap.experience_type,
                int(cap.contains_sensitive), cap.error, cap.updated_at,
            ),
        )
        self.conn.commit()

    def get_capture(self, capture_id: str) -> Optional[Capture]:
        row = self.conn.execute(
            "SELECT * FROM capture_queue WHERE capture_id=?", (capture_id,)
        ).fetchone()
        return _row_to_capture(row) if row else None

    def list_captures(
        self,
        status: Optional[str] = None,
        source_type: Optional[str] = None,
        intent: Optional[str] = None,
        date_from: Optional[str] = None,   # ISO date or datetime
        date_to: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Capture]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status=?"); params.append(status)
        if source_type:
            where.append("source_type=?"); params.append(source_type)
        if intent:
            where.append("user_intent=?"); params.append(intent)
        if date_from:
            where.append("captured_at>=?"); params.append(date_from)
        if date_to:
            where.append("captured_at<=?"); params.append(date_to)
        sql = "SELECT * FROM capture_queue"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY captured_epoch DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_capture(r) for r in rows]

    def count(self, status: Optional[str] = None) -> int:
        if status:
            return self.conn.execute(
                "SELECT COUNT(*) FROM capture_queue WHERE status=?", (status,)
            ).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM capture_queue").fetchone()[0]

    def update_fields(self, capture_id: str, **fields: Any) -> Optional[Capture]:
        cap = self.get_capture(capture_id)
        if cap is None:
            return None
        for k, v in fields.items():
            if hasattr(cap, k) and v is not None:
                setattr(cap, k, v)
        cap.updated_at = now_iso()
        sets = []
        params: list[Any] = []
        col_map = {
            "source_ref": "source_ref", "raw_content": "raw_content",
            "ocr_text": "ocr_text", "image_path": "image_path",
            "source_app": "source_app", "status": "status",
            "user_intent": "user_intent", "topic": "topic",
            "experience_type": "experience_type",
            "contains_sensitive": "contains_sensitive", "error": "error",
        }
        for k, v in fields.items():
            col = col_map.get(k)
            if not col or v is None:
                continue
            sets.append(f"{col}=?")
            if k == "status":
                params.append(v.value if hasattr(v, "value") else v)
            elif k == "user_intent":
                params.append(v.value if hasattr(v, "value") else v)
            elif k == "contains_sensitive":
                params.append(int(bool(v)))
            else:
                params.append(v)
        if sets:
            sets.append("updated_at=?"); params.append(now_iso())
            params.append(capture_id)
            self.conn.execute(
                f"UPDATE capture_queue SET {', '.join(sets)} WHERE capture_id=?",
                params,
            )
            self.conn.commit()
        return self.get_capture(capture_id)

    def confirm_capture(
        self,
        capture_id: str,
        intent: str | UserIntent,
        topic: Optional[str] = None,
        experience_type: Optional[str] = None,
    ) -> Optional[Capture]:
        """消费端 / 浮窗写回用户选择。discard 会把 status 置为 discarded。"""
        intent_enum = intent if isinstance(intent, UserIntent) else UserIntent(intent)
        fields: dict[str, Any] = {"user_intent": intent_enum}
        if topic is not None:
            fields["topic"] = topic
        if experience_type is not None:
            fields["experience_type"] = experience_type
        if intent_enum == UserIntent.DISCARD:
            fields["status"] = CaptureStatus.DISCARDED
        elif intent_enum == UserIntent.SAVE_IMAGE:
            # 仅保存图片：原图已归档，不进知识处理管道，标记已处理避免重复消费
            fields["status"] = CaptureStatus.PROCESSED
        return self.update_fields(capture_id, **fields)

    def mark_processed(self, capture_id: str) -> Optional[Capture]:
        return self.update_fields(capture_id, status=CaptureStatus.PROCESSED)

    def reprocess(self, capture_id: str) -> Optional[Capture]:
        """重置为 raw，供重新处理。"""
        return self.update_fields(
            capture_id,
            status=CaptureStatus.RAW,
            user_intent=UserIntent.NONE,
            error="",
        )

    def delete_capture(self, capture_id: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM capture_queue WHERE capture_id=?", (capture_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def purge(self, retention_days: Optional[int] = None) -> int:
        """清理超过保留期的记录（processed/discarded），返回删除行数。"""
        days = retention_days if retention_days is not None else int(self.get_setting("retention.days", 7))
        cutoff = time.time() - days * 86400
        cur = self.conn.execute(
            "DELETE FROM capture_queue WHERE status IN ('processed','discarded') AND captured_epoch < ?",
            (cutoff,),
        )
        self.conn.commit()
        return cur.rowcount


def _row_to_capture(row: sqlite3.Row) -> Capture:
    try:
        raw_meta = json.loads(row["raw_meta"] or "{}")
    except (json.JSONDecodeError, TypeError):
        raw_meta = {}
    return Capture(
        capture_id=row["capture_id"],
        source_type=SourceType(row["source_type"]),
        source_ref=row["source_ref"] or "",
        captured_at=row["captured_at"],
        captured_epoch=row["captured_epoch"],
        raw_content=row["raw_content"] or "",
        ocr_text=row["ocr_text"] or "",
        image_path=row["image_path"] or "",
        source_app=row["source_app"] or "",
        raw_meta=raw_meta,
        status=CaptureStatus(row["status"]),
        user_intent=UserIntent(row["user_intent"]),
        topic=row["topic"] or "",
        experience_type=row["experience_type"] or "",
        contains_sensitive=bool(row["contains_sensitive"]),
        error=row["error"] or "",
        updated_at=row["updated_at"] or "",
    )


# ----------------------------------------------------------- 模块级单例
_store: Optional[CaptureStore] = None


def get_store(db_path: str | Path | None = None) -> CaptureStore:
    global _store
    if _store is None or db_path is not None:
        _store = CaptureStore(db_path or DB_PATH)
    return _store
