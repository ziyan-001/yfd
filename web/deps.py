# -*- coding: utf-8 -*-
"""Web 层依赖注入：store / 当前用户标识 / 密级上限。

同进程直接 import 复用 storage 单例；caller_id 与密级上限在 Phase 2 由
config_store 提供，未配置时走安全默认值。
"""
from __future__ import annotations

from typing import Optional

from storage import KnowledgeStore, get_store  # noqa: E402

# 密级顺序：L0 公开 ≤ L1 内部 ≤ L2 秘密 ≤ L3 机密 ≤ L4 绝密
_CLASS_RANK = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}


def class_rank(c: Optional[str]) -> int:
    """密级 → 可比整数；非法值按 L1 内部处理。"""
    return _CLASS_RANK.get((c or "L1").strip().upper(), 1)


def get_store_dep() -> KnowledgeStore:
    return get_store()


def get_caller_id() -> str:
    """当前用户标识（personal 库隔离 / 反馈 user_id 用）。

    Phase 2 从 config_store 读取；未配置时返回空串。
    """
    try:
        from web.config_store import load_settings  # type: ignore

        return str(load_settings().get("caller_id") or "").strip()
    except Exception:
        return ""


def get_user_max_classification() -> str:
    """当前用户密级上限。

    本地无登录体系：默认 L4（不额外过滤，保证本地可见全部数据），
    Phase 2 设置页可收紧到用户真实 clearance。过滤逻辑始终在后端生效。
    """
    try:
        from web.config_store import load_settings  # type: ignore

        v = str(load_settings().get("max_classification") or "").strip().upper()
        if v in _CLASS_RANK:
            return v
    except Exception:
        pass
    return "L4"


def get_user_domain(caller_id: Optional[str] = None) -> str:
    """取用户画像中的业务域（it / investment）；缺失或非法返回空串。"""
    try:
        from taxonomy import ALL_DOMAINS
        from user_profile_store import get_user_profile_store

        uid = (caller_id or get_caller_id() or "").strip()
        if not uid:
            return ""
        prof = get_user_profile_store().get(uid) or {}
        domain = str(prof.get("domain") or "").strip().lower()
        return domain if domain in ALL_DOMAINS else ""
    except Exception:
        return ""


def resolve_domain_scope(domain_scope: Optional[str], domain: Optional[str] = None,
                         caller_id: Optional[str] = None) -> tuple[str, bool]:
    """解析检索域范围。

    own 只允许本人画像域；all 允许显式域或全部域。
    返回 (实际域过滤值, 是否成功解析到域)；空字符串表示不过滤。
    """
    scope = (domain_scope or "all").strip().lower()
    if scope == "own":
        own = get_user_domain(caller_id)
        return own, bool(own)
    try:
        from taxonomy import ALL_DOMAINS
    except Exception:
        return "", False
    explicit = (domain or "").strip().lower()
    if explicit in ALL_DOMAINS:
        return explicit, True
    return "", False
