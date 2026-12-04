# -*- coding: utf-8 -*-
"""统一可见性判定：密级 + caller 隔离（Web 与 MCP 共用同一口径）。

为什么单独成模块：密级过滤原先只在 web/api/search.py 实现，对话 / 推送 / 卡片详情
各自绕过，导致"搜不到却能直读、能引用、能推送"。此模块提供纯函数，各入口统一调用。

约束：纯函数层不 import web。调用方（Web 路由 / MCP 工具）负责传入
max_classification 与 caller_id；默认值 L4 / 空 保持既有行为（零回归）。
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

# 密级顺序：L0 公开 ≤ L1 内部 ≤ L2 秘密 ≤ L3 机密 ≤ L4 绝密
_CLASS_RANK = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}
_DEFAULT_MAX = "L4"


def class_rank(c: Optional[str]) -> int:
    """密级 → 可比整数；缺失/非法按 L1（内部）处理。"""
    return _CLASS_RANK.get((c or "L1").strip().upper(), 1)


def max_rank(max_classification: Optional[str]) -> int:
    """密级上限 → 整数；缺失/非法按 L4（不额外限制）。"""
    v = (max_classification or _DEFAULT_MAX).strip().upper()
    return _CLASS_RANK.get(v, _CLASS_RANK[_DEFAULT_MAX])


def is_within_classification(obj: Any, max_classification: Optional[str] = "L4") -> bool:
    """判断卡片/结果 dict 的密级是否在上限内。obj 可为 dict 或带 classification 属性的对象。"""
    cls = obj.get("classification") if isinstance(obj, dict) else getattr(obj, "classification", None)
    return class_rank(cls) <= max_rank(max_classification)


def filter_by_classification(items: Iterable[Any],
                            max_classification: Optional[str] = "L4") -> list:
    """按密级上限过滤；max_classification 为 L4/空时等价于不过滤。"""
    limit = max_rank(max_classification)
    return [x for x in items
            if class_rank(x.get("classification") if isinstance(x, dict)
                          else getattr(x, "classification", None)) <= limit]


def _owner(obj: Any, fields: tuple[str, ...]) -> str:
    for f in fields:
        v = obj.get(f) if isinstance(obj, dict) else getattr(obj, f, None)
        if v:
            return str(v)
    return ""


def filter_by_caller(items: Iterable[Any], caller_id: Optional[str],
                     fields: tuple[str, ...] = ("contributor_id", "user_id")) -> list:
    """按 caller 隔离过滤（卡片用 contributor_id，碎片/日报用 user_id）。

    caller_id 为空 → 不过滤（本地无登录体系的默认，保持既有行为）。
    条目自身无归属字段（空）→ 视为公共可见，不剔除。
    """
    caller = (caller_id or "").strip()
    if not caller:
        return list(items)
    out = []
    for x in items:
        owner = _owner(x, fields)
        if not owner or owner == caller:
            out.append(x)
    return out


def caller_allows(obj: Any, caller_id: Optional[str],
                  fields: tuple[str, ...] = ("contributor_id", "user_id")) -> bool:
    """单个对象是否对 caller 可见（无归属视为公共）。"""
    caller = (caller_id or "").strip()
    if not caller:
        return True
    owner = _owner(obj, fields)
    return (not owner) or owner == caller
