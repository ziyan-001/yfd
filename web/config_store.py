# -*- coding: utf-8 -*-
"""用户设置的加密持久化（Phase 2）。

- API Key 等敏感字段用 Fernet 对称加密，密文落 knowledge_meta.db 的 user_settings 表。
- 主密钥优先取环境变量 KB_ENCRYPTION_KEY；缺失时生成一次并存本地 keyfile
  （不入库、不写死代码），启动时打印告警——安全级别降为"防 db 文件泄露，不防本机持钥者"
  （与《前端方案设计》§九.5 一致）。
- 明文 API Key 绝不返回给前端；load_settings() 只给是否已配置 + 末 4 位掩码。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

_HERE = Path(__file__).resolve().parent  # knowledge/web
_KNOW = _HERE.parent
META_DB = _KNOW / "knowledge_meta.db"
KEYFILE = _KNOW / ".kb_master.key"
ENV_KEY = "KB_ENCRYPTION_KEY"

_VALID_MAX = {"L0", "L1", "L2", "L3", "L4"}

_settings_cache: dict | None = None


def _print_warn(msg: str) -> None:
    print(f"[config_store] {msg}", file=sys.stderr)


def _get_master_key() -> bytes:
    env = os.environ.get(ENV_KEY, "").strip()
    if env:
        try:
            Fernet(env.encode())
            return env.encode()
        except Exception:
            _print_warn(f"{ENV_KEY} 不是合法 Fernet key，忽略并回退到 keyfile")
    if KEYFILE.exists():
        try:
            data = KEYFILE.read_text(encoding="utf-8").strip().encode()
            Fernet(data)
            return data
        except Exception:
            _print_warn("keyfile 损坏，重新生成")
    key = Fernet.generate_key()
    KEYFILE.write_text(key.decode(), encoding="utf-8")
    try:
        os.chmod(KEYFILE, 0o600)
    except Exception:
        pass
    _print_warn(f"未设置 {ENV_KEY}，主密钥已生成并存入 {KEYFILE}（本机可读，请妥善保管或改用环境变量）")
    return key


def _fernet() -> Fernet:
    return Fernet(_get_master_key())


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(str(META_DB))
    con.execute(
        "CREATE TABLE IF NOT EXISTS user_settings ("
        "id INTEGER PRIMARY KEY CHECK (id=1), payload TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    return con


def _defaults() -> dict:
    return {
        "api_key": "", "base_url": "", "model": "", "caller_id": "", "max_classification": "L4",
        "feishu_auto_send": False, "feishu_send_time": "18:30", "feishu_include_docs": True,
        "feishu_docs": "",
        # 自动搜索「我当天编辑过」的飞书文档（需 search:docs:read 权限）
        "feishu_doc_search": False,
        # 日报生成后自动推送相关公开经验
        "report_auto_push": True,
        # 周报 / 月报自动生成（上一个完整周期）
        "weekly_report_enabled": True, "weekly_report_time": "19:00",
        "monthly_report_enabled": True, "monthly_report_time": "19:00",
        # 项目知识资产包自动归纳（只生成草稿，不自动发布）
        "project_pack_auto_enabled": True,
        "project_pack_debounce_minutes": 5,
        "project_pack_notify_owner": True,
    }


def _read_raw() -> dict:
    global _settings_cache
    if _settings_cache is not None:
        return _settings_cache
    data = _defaults()
    try:
        con = _conn()
        row = con.execute("SELECT payload FROM user_settings WHERE id=1").fetchone()
        con.close()
        if row:
            try:
                plain = _fernet().decrypt(row[0].encode()).decode("utf-8")
                merged = _defaults()
                merged.update(json.loads(plain))
                data = merged
            except (InvalidToken, ValueError) as e:
                _print_warn(f"设置密文解密失败，使用默认值: {e}")
    except Exception as e:
        _print_warn(f"读取设置失败: {e}")
    _settings_cache = data
    return data


def _write_raw(data: dict) -> None:
    global _settings_cache
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    token = _fernet().encrypt(payload).decode("utf-8")
    import time

    con = _conn()
    con.execute(
        "INSERT INTO user_settings (id, payload, updated_at) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
        (token, time.time()),
    )
    con.commit()
    con.close()
    _settings_cache = dict(data)


def load_settings() -> dict:
    """返回前端可见的设置（不含明文 key）。"""
    raw = _read_raw()
    key = raw.get("api_key") or ""
    return {
        "caller_id": raw.get("caller_id") or "",
        "max_classification": raw.get("max_classification") if raw.get("max_classification") in _VALID_MAX else "L4",
        "api_key_configured": bool(key),
        "api_key_tail": key[-4:] if len(key) >= 4 else "",
        "feishu_auto_send": bool(raw.get("feishu_auto_send")),
        "feishu_send_time": raw.get("feishu_send_time") or "18:30",
        "feishu_include_docs": raw.get("feishu_include_docs") is not False,
        "feishu_docs": raw.get("feishu_docs") or "",
        "feishu_doc_search": bool(raw.get("feishu_doc_search")),
        "report_auto_push": raw.get("report_auto_push") is not False,
        "weekly_report_enabled": raw.get("weekly_report_enabled") is not False,
        "weekly_report_time": raw.get("weekly_report_time") or "19:00",
        "monthly_report_enabled": raw.get("monthly_report_enabled") is not False,
        "monthly_report_time": raw.get("monthly_report_time") or "19:00",
        "project_pack_auto_enabled": raw.get("project_pack_auto_enabled") is not False,
        "project_pack_debounce_minutes": int(raw.get("project_pack_debounce_minutes") or 5),
        "project_pack_notify_owner": raw.get("project_pack_notify_owner") is not False,
    }


def _norm_time(value, default: str) -> str:
    """校验 HH:MM；非法或未提供时保留原值/默认值。"""
    import re

    s = str(value or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return default


def save_settings(patch: dict) -> dict:
    """合并保存：未提供 api_key 时保留原值（避免清空）。"""
    raw = _read_raw()
    for k in ("base_url", "model", "caller_id"):
        if k in patch:
            raw[k] = str(patch[k] or "").strip()
    mc = patch.get("max_classification")
    if mc in _VALID_MAX:
        raw["max_classification"] = mc
    if "feishu_auto_send" in patch:
        raw["feishu_auto_send"] = bool(patch["feishu_auto_send"])
    if "feishu_include_docs" in patch:
        raw["feishu_include_docs"] = bool(patch["feishu_include_docs"])
    if "feishu_docs" in patch:
        raw["feishu_docs"] = str(patch["feishu_docs"] or "").strip()
    if "feishu_doc_search" in patch:
        raw["feishu_doc_search"] = bool(patch["feishu_doc_search"])
    for key in ("report_auto_push", "weekly_report_enabled", "monthly_report_enabled",
                "project_pack_auto_enabled", "project_pack_notify_owner"):
        if key in patch:
            raw[key] = bool(patch[key])
    if "project_pack_debounce_minutes" in patch:
        try:
            minutes = int(patch["project_pack_debounce_minutes"])
            raw["project_pack_debounce_minutes"] = min(60, max(1, minutes))
        except (TypeError, ValueError):
            pass
    raw["feishu_send_time"] = _norm_time(patch.get("feishu_send_time"),
                                         raw.get("feishu_send_time") or "18:30")
    raw["weekly_report_time"] = _norm_time(patch.get("weekly_report_time"),
                                           raw.get("weekly_report_time") or "19:00")
    raw["monthly_report_time"] = _norm_time(patch.get("monthly_report_time"),
                                            raw.get("monthly_report_time") or "19:00")
    new_key = patch.get("api_key")
    if new_key:  # 仅在显式提供非空时更新
        raw["api_key"] = str(new_key).strip()
    _write_raw(raw)
    return load_settings()


def apply_to_env() -> None:
    """把已持久化的 LLM 配置注入环境变量并重置 llm 客户端单例。"""
    raw = _read_raw()
    changed = False
    if raw.get("api_key"):
        os.environ["OPENAI_API_KEY"] = raw["api_key"]
        changed = True
    if raw.get("base_url"):
        os.environ["OPENAI_BASE_URL"] = raw["base_url"]
        changed = True
    if raw.get("model"):
        os.environ["OPENAI_MODEL"] = raw["model"]
        changed = True
    if changed:
        try:
            import llm_client

            llm_client.reset_client()
        except Exception as e:
            _print_warn(f"reset_client 失败: {e}")
