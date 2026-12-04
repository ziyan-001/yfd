# -*- coding: utf-8 -*-
"""上下文感知经验前置配置 preplace_config。

与 gap_config / search_config 同构：单行 JSON 落 knowledge_meta.db，缺表/缺行返回
生产默认；环境变量 KNOWLEDGE_PREPLACE_PROFILE=test 或 set_config(_profile="test")
可一键切到演示预设（阈值调低、配额放大）。

本模块只承载配置，不做检索与推送编排（编排在 mcp_tools/preplace.py）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

_DIR = Path(__file__).resolve().parent
_DEFAULT_DB = Path(os.environ.get("KNOWLEDGE_META_DB_PATH", _DIR / "knowledge_meta.db"))

_TABLE = "preplace_config"
_ROW_ID = 1


@dataclass
class PreplaceConfig:
    """前置推送旋钮。触发器独立开关 + 精度门槛 + 配额，全部有默认值。"""

    preplace_enable: bool = True              # 总开关
    preplace_on_project_join: bool = True     # 项目加入触发通知
    preplace_in_chat: bool = True             # 对话内联推荐（P1 预留开关）
    preplace_weekly_digest: bool = True       # 每周摘要
    preplace_min_relevance: float = 0.60      # 推送硬门槛（对齐 BM25 上限，避免高相关卡被卡在 0.62）
    preplace_user_daily_cap: int = 5          # 每用户每天推送合计上限
    preplace_home_panel_max: int = 3          # 概览「为你推荐」最大卡数
    preplace_exposure_repeat_days: int = 7    # 同卡重复推送间隔天数
    preplace_pinned_cards: dict = field(default_factory=dict)  # 演示置顶：user_id -> card_id 列表，命中时跳过主题检索与曝光过滤
    preplace_project_join_days: int = 7       # 项目加入后多少天内触发一次提醒
    preplace_project_join_max: int = 2        # 项目加入推送的最大卡数
    preplace_weekly_weekday: int = 1          # 周摘要触发星期（0=周一 ... 6=周日）
    preplace_weekly_hour: int = 9             # 周摘要触发小时
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PreplaceConfig":
        d = dict(d or {})
        valid = {f: d[f] for f in cls.__dataclass_fields__ if f in d}
        return cls(**valid)


DEFAULTS = PreplaceConfig()

# 演示 / 测试预设：降低门槛、放大配额，便于小数据现场演示
TEST_PRESET: dict[str, Any] = {
    "preplace_enable": True,
    "preplace_on_project_join": True,
    "preplace_in_chat": True,
    "preplace_weekly_digest": True,
    "preplace_min_relevance": 0.30,
    "preplace_user_daily_cap": 20,
    "preplace_home_panel_max": 5,
    "preplace_exposure_repeat_days": 0,
    "preplace_project_join_days": 60,
    "preplace_project_join_max": 3,
    "preplace_weekly_weekday": 1,
    "preplace_weekly_hour": 9,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS preplace_config (
    id          INTEGER PRIMARY KEY,
    config_json TEXT NOT NULL,
    updated_at  REAL
);
"""


class PreplaceStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = str(db_path or _DEFAULT_DB)
        self._local = threading.local()
        self._ensure()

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

    def get_config(self) -> PreplaceConfig:
        try:
            row = self._conn().execute(
                f"SELECT config_json FROM {_TABLE} WHERE id=?", (_ROW_ID,)
            ).fetchone()
            if row:
                return PreplaceConfig.from_dict(json.loads(row["config_json"]))
        except Exception:
            pass
        if (os.environ.get("KNOWLEDGE_PREPLACE_PROFILE") or "").strip().lower() == "test":
            return PreplaceConfig.from_dict(TEST_PRESET)
        return DEFAULTS

    def set_config(self, updates: dict[str, Any]) -> PreplaceConfig:
        cur = self.get_config()
        merged = cur.to_dict()
        updates = dict(updates or {})
        profile = str(updates.pop("_profile", "") or "").strip().lower()
        if profile == "test":
            merged.update(TEST_PRESET)
        elif profile in ("prod", "production"):
            merged.update(DEFAULTS.to_dict())
        for k, v in updates.items():
            if k in PreplaceConfig.__dataclass_fields__ and k != "updated_at":
                merged[k] = v
        merged["updated_at"] = time.time()
        cfg = PreplaceConfig.from_dict(merged)
        conn = self._conn()
        conn.execute(
            f"INSERT OR REPLACE INTO {_TABLE} (id, config_json, updated_at) VALUES (?,?,?)",
            (_ROW_ID, json.dumps(cfg.to_dict(), ensure_ascii=False), cfg.updated_at),
        )
        conn.commit()
        return cfg


_store: Optional[PreplaceStore] = None
_lock = threading.Lock()


def get_preplace_store(db_path: Optional[str] = None) -> PreplaceStore:
    global _store
    if db_path:
        return PreplaceStore(db_path)
    if _store is None:
        with _lock:
            if _store is None:
                _store = PreplaceStore()
    return _store


def get_preplace_config(db_path: Optional[str] = None) -> PreplaceConfig:
    return get_preplace_store(db_path).get_config()


def set_preplace_config(updates: dict[str, Any],
                        db_path: Optional[str] = None) -> PreplaceConfig:
    return get_preplace_store(db_path).set_config(updates)
