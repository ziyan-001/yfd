# -*- coding: utf-8 -*-
"""生产碎片持久化层（SQLite 单文件，仅本机，不上传）。

对齐三份权威文档：
  - 数据模型与字段定义.md §4.1  临时库碎片 fragment 字段
  - mock_data/schema.yaml       experience_fragment（日报消费侧所需字段）
  - 捕获管线与分层审核方案.md §十一  入库契约：个人库 / L3 / inbox /
                                   original_snapshot / 幂等 / 永不丢数据
  - 质量溯源与状态机方案.md       生命周期五态 + clean_status 子标记

与 capture.db（采集队列）、knowledge.db（A 类 QA 卡片）分库，职责单一：
    capture_queue（临时采集） → fragments（个人库 inbox，日报输入） → daily_report / A 类
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))

_NORM_RE = re.compile(r"\s+")

# L2/L3 扩展列：对已存在的旧库用 ALTER TABLE ADD COLUMN 兼容迁移，不重建表、不丢数据。
# 新列全部可空，capture-ingest 旧调用（不传这些字段）INSERT 不受影响。
_L2_EXTENDED_COLUMNS: list[tuple[str, str]] = [
    ("bucket", "TEXT"),
    ("action_items", "TEXT"),
    ("decisions", "TEXT"),
    ("info_for_me", "TEXT"),
    ("evidence", "TEXT"),
    ("project_id", "TEXT"),
    ("quality_score", "REAL"),
    ("llm_extracted_at", "TEXT"),
    ("classification", "TEXT"),
]

_JSON_COLUMNS = {"asset_refs", "risk_categories", "meta",
                 "action_items", "decisions", "info_for_me", "evidence"}


def _ensure_columns(conn: sqlite3.Connection) -> None:
    existing = {r[1] for r in conn.execute("PRAGMA table_info(fragments)").fetchall()}
    for col, typ in _L2_EXTENDED_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE fragments ADD COLUMN {col} {typ}")
    conn.commit()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS fragments (
    fragment_id       TEXT PRIMARY KEY,
    capture_id        TEXT NOT NULL,             -- 溯源：来源 capture（幂等键 #1）
    user_id           TEXT NOT NULL,             -- 贡献人；个人库默认 'self'
    captured_at       TEXT NOT NULL,
    captured_epoch    REAL NOT NULL,
    date              TEXT NOT NULL,             -- YYYY-MM-DD，日报聚合键
    week              TEXT NOT NULL,             -- ISO 周，如 2026-W43
    type              TEXT NOT NULL,             -- text / image / screenshot / file
    source            TEXT NOT NULL,             -- 手动输入 / 自动提取 / 截图粘贴 / 文件上传
    source_type       TEXT NOT NULL,             -- capture 原始 source_type，留痕
    source_ref        TEXT,
    source_app        TEXT,
    topic             TEXT,
    experience_type   TEXT,
    summary           TEXT,                      -- 清洗/脱敏后文本（碎片正文，日报消费）
    raw_content       TEXT,                      -- original_snapshot：脱敏前原文（受限层）
    ocr_text          TEXT,
    image_path        TEXT,
    asset_refs        TEXT,                      -- JSON list
    content_hash      TEXT NOT NULL,             -- 归一化原文 md5（幂等键 #2，精确去重）
    status            TEXT NOT NULL DEFAULT 'inbox',
    clean_status      TEXT NOT NULL DEFAULT 'clean',
    authority_level   TEXT NOT NULL DEFAULT 'L3',
    visibility        TEXT NOT NULL DEFAULT 'personal',
    contains_sensitive INTEGER NOT NULL DEFAULT 0,
    risk_categories   TEXT,                      -- JSON list，全部 guardrail 命中类别（审计）
    classification    TEXT,                      -- 密级 L0~L4（L2 回填，summary_with_redaction 脱敏分级用）
    derived_experience TEXT,                     -- B→A 提炼出的 A 类 knowledge_id（L2 回填）
    bucket            TEXT,                      -- L2 分桶标签：progress/decision/blocker/learning
    action_items      TEXT,                      -- JSON list，L2 我视角抽取的待办
    decisions         TEXT,                      -- JSON list，L2 抽取的决策
    info_for_me       TEXT,                      -- JSON list，L2 抽取的与我相关信息
    evidence          TEXT,                      -- JSON，证据锚定：断言 → [capture_id]
    project_id        TEXT,                      -- L2 关联的项目
    quality_score     REAL,                      -- 质量分 0~1（L2 / 审核回填）
    llm_extracted_at  TEXT,                      -- L2 抽取完成时间
    pushed_public     INTEGER NOT NULL DEFAULT 0,
    meta              TEXT,                      -- JSON，预留 meta 治理扩展
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_frag_status  ON fragments(status);
CREATE INDEX IF NOT EXISTS idx_frag_date    ON fragments(date);
CREATE INDEX IF NOT EXISTS idx_frag_capture ON fragments(capture_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_frag_hash ON fragments(content_hash);
"""


# --------------------------------------------------------------------- helpers
def new_fragment_id() -> str:
    return f"frag_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def normalize_for_hash(text: str) -> str:
    """去空白 + 小写，作为精确去重 hash 输入（对齐 mcp_tools.dedup._normalize_key 的轻量子集）。"""
    return _NORM_RE.sub("", text or "").lower()


def content_hash(text: str) -> str:
    return hashlib.md5(normalize_for_hash(text).encode("utf-8")).hexdigest()


def iso_week_and_date(epoch: float) -> tuple[str, str]:
    """返回 (date 'YYYY-MM-DD', week 'YYYY-Www')，本地时区。"""
    dt = datetime.fromtimestamp(epoch)
    iso = dt.isocalendar()
    return dt.strftime("%Y-%m-%d"), f"{iso[0]}-W{iso[1]:02d}"


# ----------------------------------------------------------------------- store
class FragmentStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：autocommit，SELECT 不开隐式事务、不持读锁，
        # 避免与 daily_report_store 写连接互锁（同库）。WAL 叠加提升并发读。
        self.conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(_SCHEMA)
        _ensure_columns(self.conn)  # 旧库补 L2/L3 扩展列（幂等、不丢数据）
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- queries
    def get(self, fragment_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM fragments WHERE fragment_id=?", (fragment_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def get_by_capture_id(self, capture_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM fragments WHERE capture_id=?", (capture_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def get_by_content_hash(self, h: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM fragments WHERE content_hash=?", (h,)
        ).fetchone()
        return _row_to_dict(row) if row else None

    def list_fragments(
        self,
        status: Optional[str] = None,
        clean_status: Optional[str] = None,
        date_from: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status=?"); params.append(status)
        if clean_status:
            where.append("clean_status=?"); params.append(clean_status)
        if date_from:
            where.append("date>=?"); params.append(date_from)
        sql = "SELECT * FROM fragments"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY captured_epoch DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_by_window(
        self,
        user_id: Optional[str] = None,
        project_id: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict]:
        """经历回溯窗口查询：按人 / 项目 / 期间过滤碎片，任意参数可省略。

        用于 experience_search 过滤、period_report_generate、growth_trajectory、
        decision_recall 等经历侧工具。与 list_fragments 不同：默认按时间正序（回溯视角）。
        """
        where: list[str] = []
        params: list[Any] = []
        if user_id:
            where.append("user_id=?"); params.append(user_id)
        if project_id:
            where.append("project_id=?"); params.append(project_id)
        if date_from:
            where.append("date>=?"); params.append(date_from)
        if date_to:
            where.append("date<=?"); params.append(date_to)
        if status:
            where.append("status=?"); params.append(status)
        sql = "SELECT * FROM fragments"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY date ASC, captured_epoch ASC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_by_ids(self, fragment_ids: list[str]) -> list[dict]:
        """按 id 批量取碎片（保持传入顺序），供总结类工具消费。"""
        if not fragment_ids:
            return []
        placeholders = ",".join("?" * len(fragment_ids))
        rows = self.conn.execute(
            f"SELECT * FROM fragments WHERE fragment_id IN ({placeholders})",
            fragment_ids,
        ).fetchall()
        by_id = {r["fragment_id"]: _row_to_dict(r) for r in rows}
        return [by_id[fid] for fid in fragment_ids if fid in by_id]

    def count(self, status: Optional[str] = None) -> int:
        if status:
            return self.conn.execute(
                "SELECT COUNT(*) FROM fragments WHERE status=?", (status,)
            ).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM fragments").fetchone()[0]

    def list_for_l2(self, limit: int = 50) -> list[dict]:
        """L2 signal-extraction 待处理队列。

        选取 status=inbox 且尚未抽取（llm_extracted_at IS NULL）的碎片，
        范围：clean_status=pending_llm_clean（长文本待清洗）+ clean 但 topic 为空（待补分类）。
        已有 topic 的 clean 碎片不重复抽取（控成本，设计目标 LLM 调用率 ≤25%）。
        旧数据 llm_extracted_at 为 NULL 时正常纳入（兼容）。
        """
        rows = self.conn.execute(
            """SELECT * FROM fragments
               WHERE status='inbox'
                 AND (llm_extracted_at IS NULL OR llm_extracted_at = '')
                 AND (clean_status='pending_llm_clean'
                      OR topic IS NULL OR topic='')
               ORDER BY captured_epoch ASC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------- writes
    def add_fragment(self, **fields: Any) -> tuple[str, bool]:
        """幂等写入。返回 (fragment_id, inserted)。

        已存在同 capture_id 或同 content_hash → 不插入，inserted=False。
        """
        cap_id = fields.get("capture_id")
        ch = fields.get("content_hash")
        if cap_id and self.get_by_capture_id(cap_id):
            return self.get_by_capture_id(cap_id)["fragment_id"], False
        if ch and self.get_by_content_hash(ch):
            return self.get_by_content_hash(ch)["fragment_id"], False

        fid = fields.get("fragment_id") or new_fragment_id()
        date, week = iso_week_and_date(float(fields["captured_epoch"]))
        ts = now_iso()
        asset_refs = fields.get("asset_refs") or []
        risk_cats = fields.get("risk_categories") or []
        meta = fields.get("meta") or {}
        try:
            cols = [
                "fragment_id", "capture_id", "user_id", "captured_at", "captured_epoch",
                "date", "week", "type", "source", "source_type", "source_ref", "source_app",
                "topic", "experience_type", "summary", "raw_content", "ocr_text", "image_path",
                "asset_refs", "content_hash", "status", "clean_status", "authority_level",
                "visibility", "contains_sensitive", "risk_categories", "derived_experience",
                "bucket", "action_items", "decisions", "info_for_me", "evidence",
                "project_id", "quality_score", "llm_extracted_at",
                "pushed_public", "meta", "created_at", "updated_at",
            ]
            vals = [
                fid, cap_id, fields.get("user_id", "self"),
                fields["captured_at"], float(fields["captured_epoch"]),
                date, week, fields["type"], fields["source"], fields["source_type"],
                fields.get("source_ref", ""), fields.get("source_app", ""),
                fields.get("topic", ""), fields.get("experience_type", ""),
                fields.get("summary", ""), fields.get("raw_content", ""),
                fields.get("ocr_text", ""), fields.get("image_path", ""),
                json.dumps(asset_refs, ensure_ascii=False), ch,
                fields.get("status", "inbox"), fields.get("clean_status", "clean"),
                fields.get("authority_level", "L3"), fields.get("visibility", "personal"),
                int(bool(fields.get("contains_sensitive", False))),
                json.dumps(risk_cats, ensure_ascii=False),
                fields.get("derived_experience", ""),
                fields.get("bucket", ""),
                json.dumps(fields.get("action_items") or [], ensure_ascii=False),
                json.dumps(fields.get("decisions") or [], ensure_ascii=False),
                json.dumps(fields.get("info_for_me") or [], ensure_ascii=False),
                json.dumps(fields.get("evidence") or {}, ensure_ascii=False),
                fields.get("project_id"),
                fields.get("quality_score"),
                fields.get("llm_extracted_at"),
                int(bool(fields.get("pushed_public", False))),
                json.dumps(meta, ensure_ascii=False), ts, ts,
            ]
            placeholders = ",".join("?" * len(cols))
            self.conn.execute(
                f"INSERT INTO fragments ({','.join(cols)}) VALUES ({placeholders})", vals,
            )
            self.conn.commit()
            return fid, True
        except sqlite3.IntegrityError:
            # 并发下 hash 唯一冲突：归并为已存在
            existing = self.get_by_content_hash(ch) if ch else None
            return (existing["fragment_id"] if existing else fid), False

    def mark_cleaned(self, fragment_id: str, clean_status: str = "clean") -> None:
        self.conn.execute(
            "UPDATE fragments SET clean_status=?, updated_at=? WHERE fragment_id=?",
            (clean_status, now_iso(), fragment_id),
        )
        self.conn.commit()

    def update_status(self, fragment_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE fragments SET status=?, updated_at=? WHERE fragment_id=?",
            (status, now_iso(), fragment_id),
        )
        self.conn.commit()

    def update_note(self, fragment_id: str, note: str) -> bool:
        """手动备注：写入 meta.note，不覆盖正文与已有 meta。"""
        row = self.get(fragment_id)
        if not row:
            return False
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        meta = dict(meta or {})
        meta["note"] = (note or "").strip()
        self.conn.execute(
            "UPDATE fragments SET meta=?, updated_at=? WHERE fragment_id=?",
            (json.dumps(meta, ensure_ascii=False), now_iso(), fragment_id),
        )
        self.conn.commit()
        return True

    def delete(self, fragment_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM fragments WHERE fragment_id=?", (fragment_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def update_ocr(self, fragment_id: str, ocr_text: str, *,
                   meta_patch: Optional[dict] = None,
                   summary: Optional[str] = None) -> bool:
        """回填延迟 OCR：更新 ocr_text / raw_content / summary 与 meta 标记。

        仅用于截图碎片在提取日报时的后台识别，不改动 bucket、提炼结果等 L2 字段。
        """
        row = self.get(fragment_id)
        if not row:
            return False
        text = (ocr_text or "").strip()
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        meta = dict(meta or {})
        meta.update(meta_patch or {})
        meta["pending_ocr"] = False
        new_summary = summary if summary is not None else (row.get("summary") or "")
        if text:
            current = (row.get("summary") or "").strip()
            # 占位摘要才替换，避免覆盖用户已有备注/整理结果
            if not current or current.startswith("截图（"):
                new_summary = text[:200]
        clean_status = "pending_llm_clean" if len(text) > 500 else "clean"
        self.conn.execute(
            "UPDATE fragments SET ocr_text=?, raw_content=?, summary=?, meta=?, "
            "clean_status=?, updated_at=? WHERE fragment_id=?",
            (text, text, new_summary, json.dumps(meta, ensure_ascii=False),
             clean_status, now_iso(), fragment_id),
        )
        self.conn.commit()
        return True

    def update_llm_fields(
        self,
        fragment_id: str,
        *,
        bucket: Optional[str] = None,
        action_items: Optional[list] = None,
        decisions: Optional[list] = None,
        info_for_me: Optional[list] = None,
        evidence: Optional[dict] = None,
        project_id: Optional[str] = None,
        quality_score: Optional[float] = None,
        topic: Optional[str] = None,
        experience_type: Optional[str] = None,
    ) -> None:
        """L2 signal-extraction 回填入口。仅更新显式传入的字段，并置 llm_extracted_at。

        未传入的字段保持原值（None 表示"不更新"，而非置空），保证 L1 已有数据不被覆盖。
        """
        mapping = {
            "bucket": bucket, "action_items": action_items, "decisions": decisions,
            "info_for_me": info_for_me, "evidence": evidence, "project_id": project_id,
            "quality_score": quality_score, "topic": topic,
            "experience_type": experience_type,
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in mapping.items():
            if v is not None:
                sets.append(f"{k}=?")
                params.append(json.dumps(v, ensure_ascii=False) if k in _JSON_COLUMNS else v)
        if not sets:
            return
        sets.append("llm_extracted_at=?")
        params.append(now_iso())
        sets.append("updated_at=?")
        params.append(now_iso())
        params.append(fragment_id)
        self.conn.execute(
            f"UPDATE fragments SET {', '.join(sets)} WHERE fragment_id=?", params,
        )
        self.conn.commit()


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in _JSON_COLUMNS:
        v = d.get(k)
        if isinstance(v, str):
            try:
                d[k] = json.loads(v)
            except (json.JSONDecodeError, TypeError):
                pass
    d["contains_sensitive"] = bool(d.get("contains_sensitive", 0))
    d["pushed_public"] = bool(d.get("pushed_public", 0))
    return d


# ----------------------------------------------------------- 模块级单例
_store: Optional[FragmentStore] = None


def get_fragment_store(db_path: str | Path | None = None) -> FragmentStore:
    global _store
    if _store is None or db_path is not None:
        _store = FragmentStore(db_path or DB_PATH)
    return _store
