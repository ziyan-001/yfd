# -*- coding: utf-8 -*-
"""Q 规范化旁表（card_question_norm）。

原始 Q / 规则清洗 / 规范 Q 三态并存，A 类卡片字段不动：
  question_raw   —— 原始 Q（溯源展示）
  question_clean —— 规则预清洗结果（失败时的兜底 Q）
  question_norm  —— 校验通过的规范 Q（检索、去重、向量、前端优先展示）
  must_keep_json —— 必须保留的实体（校验依据）
  confidence     —— 模型自评（仅门控）
  status         —— normalized / fallback / pending_review
  version        —— 规范化版本（换 Prompt/模型后按版本重跑）
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Iterable, Optional

_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DB = os.path.join(_DIR, "knowledge_meta.db")

VERSION = 1
STATUSES = ("normalized", "fallback", "pending_review")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS card_question_norm (
    card_id         TEXT PRIMARY KEY,
    question_raw    TEXT,
    question_clean  TEXT,
    question_norm   TEXT,
    must_keep_json  TEXT,
    confidence      REAL,
    status          TEXT,
    model           TEXT,
    version         INTEGER,
    updated_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_qn_status  ON card_question_norm(status);
CREATE INDEX IF NOT EXISTS idx_qn_version ON card_question_norm(version);
"""


class QuestionNormStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or _DEFAULT_DB
        self._local = threading.local()
        self._ensure()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn = conn
        return conn

    def _ensure(self) -> None:
        conn = self._conn()
        conn.executescript(_SCHEMA)
        conn.commit()

    def upsert(self, card_id: str, question_raw: str, question_clean: str,
               question_norm: str, must_keep: Iterable[str] | None,
               confidence: float, status: str, model: str = "") -> None:
        if not card_id:
            return
        if status not in STATUSES:
            status = "fallback"
        conn = self._conn()
        conn.execute(
            """INSERT INTO card_question_norm
               (card_id, question_raw, question_clean, question_norm, must_keep_json,
                confidence, status, model, version, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(card_id) DO UPDATE SET
                 question_raw=excluded.question_raw, question_clean=excluded.question_clean,
                 question_norm=excluded.question_norm, must_keep_json=excluded.must_keep_json,
                 confidence=excluded.confidence, status=excluded.status,
                 model=excluded.model, version=excluded.version, updated_at=excluded.updated_at""",
            (card_id, question_raw or "", question_clean or "", question_norm or "",
             json.dumps(list(must_keep or []), ensure_ascii=False), float(confidence or 0.0),
             status, model or "", VERSION, time.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()

    def get(self, card_id: str) -> Optional[dict]:
        row = self._conn().execute(
            "SELECT * FROM card_question_norm WHERE card_id=?", (card_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "card_id": row[0], "question_raw": row[1], "question_clean": row[2],
            "question_norm": row[3], "must_keep": json.loads(row[4] or "[]"),
            "confidence": row[5], "status": row[6], "model": row[7],
            "version": row[8], "updated_at": row[9],
        }

    def get_norms(self, card_ids: Iterable[str]) -> dict[str, str]:
        ids = [c for c in card_ids if c]
        if not ids:
            return {}
        ph = ",".join("?" * len(ids))
        rows = self._conn().execute(
            f"SELECT card_id, question_norm FROM card_question_norm WHERE card_id IN ({ph})",
            ids,
        ).fetchall()
        return {r[0]: r[1] for r in rows if r[1]}

    def all_norms(self) -> dict[str, str]:
        rows = self._conn().execute(
            "SELECT card_id, question_norm FROM card_question_norm WHERE question_norm<>''"
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def stats(self) -> dict:
        rows = self._conn().execute(
            "SELECT status, COUNT(1) FROM card_question_norm GROUP BY status"
        ).fetchall()
        total = self._conn().execute("SELECT COUNT(1) FROM card_question_norm").fetchone()[0]
        return {"total": total, "by_status": {r[0]: r[1] for r in rows}}


_store: Optional[QuestionNormStore] = None
_lock = threading.Lock()


def get_question_norm_store() -> QuestionNormStore:
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                _store = QuestionNormStore()
    return _store
