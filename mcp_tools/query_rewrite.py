# -*- coding: utf-8 -*-
"""Query 改写（可插拔，默认关闭）：检索前用 LLM 把用户问题改写为更利于召回的检索式。

对齐《检索加速与并发改造方案》：
  - 三态模式 search_rewrite_mode：off（默认，不调 LLM）/ auto（长自然语言且关键词弱时）/
    always（调试或特殊场景）。
  - auto 判定：字符数 ≥ rewrite_min_chars、含中文自然语言特征、不含代码标识符特征。
  - 改写结果按归一化 query 缓存（TTL 可配，记录模型名，模型切换自动失效）。
  - 每分钟/每日调用预算，超预算直接用原 query，不阻塞检索。
改写只影响召回，不改变引用锚点（结果引用仍对应用户原问题）。
"""
from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp_tools.search_config import SearchConfig

_SYSTEM = (
    "你是检索查询改写助手。把用户问题改写为更适合知识库语义+关键词检索的查询式："
    "补充同义术语、关键技术名词、可能的英文/代码标识符；去掉口语化冗余。"
    "只输出改写后的查询文本，不要解释、不要加引号、不要分点。"
    "若原问题已经足够清晰，原样返回。"
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CODE_CALL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\s*\(")

# 进程内改写缓存：norm_query -> (expires_at, final_query, model)
_CACHE: dict[str, tuple[float, str, str]] = {}
_CACHE_MAX = 2000
_LOCK = threading.Lock()

# 调用预算（进程级）：每分钟 60 次、每日 500 次
_MINUTE_LIMIT = 60
_DAILY_LIMIT = 500
_calls: deque[float] = deque()
_day_key = ""
_day_count = 0


def _clean(text: str) -> str:
    text = (text or "").strip()
    # 去掉模型可能加的引号 / 序号前缀
    text = text.strip("\"'“”‘’")
    text = re.sub(r"^\s*\d+[\.\、\)]\s*", "", text)
    return text.strip()


def _norm(query: str) -> str:
    return re.sub(r"\s+", " ", (query or "").strip().lower())


def _model_name() -> str:
    name = os.getenv("OPENAI_MODEL", "")
    if name:
        return name
    try:
        import llm_client
        return str(getattr(llm_client, "MODEL", "") or getattr(llm_client, "_MODEL", "") or "default")
    except Exception:
        return "default"


def _cache_get(query: str, ttl: int) -> str:
    key = _norm(query)
    if not key:
        return ""
    with _LOCK:
        item = _CACHE.get(key)
        if not item:
            return ""
        expires, final, model = item
        if expires < time.time() or model != _model_name():
            _CACHE.pop(key, None)
            return ""
        return final


def _cache_set(query: str, final: str, ttl: int, model: str) -> None:
    key = _norm(query)
    if not key or ttl <= 0:
        return
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            # 简单淘汰：清掉最早到期的一部分
            for k in list(_CACHE)[: _CACHE_MAX // 5]:
                _CACHE.pop(k, None)
        _CACHE[key] = (time.time() + ttl, final, model)


def _budget_ok() -> bool:
    """滑动一分钟窗口 + 当日计数；超限返回 False（不改状态）。"""
    global _day_key, _day_count
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if today != _day_key:
        _day_key, _day_count = today, 0
    return len(_calls) < _MINUTE_LIMIT and _day_count < _DAILY_LIMIT


def _budget_consume() -> None:
    global _day_count
    _calls.append(time.time())
    _day_count += 1


def _looks_natural(query: str, min_chars: int) -> bool:
    """auto 模式启发式：够长、含中文、不像代码/标识符。"""
    q = query or ""
    if len(q) < max(1, min_chars):
        return False
    if not _CJK_RE.search(q):
        return False
    if "_" in q or "`" in q or _CODE_CALL_RE.search(q):
        return False
    return True


def _do_rewrite(original: str) -> tuple[str, str]:
    """真正调用 LLM；返回 (检索用 query, 模型名)。失败/不可用返回原 query。"""
    model = _model_name()
    try:
        import llm_client
        if not llm_client.is_configured():
            return original, model
        _budget_consume()
        res = llm_client.call_llm(
            f"请改写以下检索问题：\n{original}",
            system=_SYSTEM,
            temperature=0.1,
            scene="aux",
        )
        if res.get("available"):
            rewritten = _clean(str(res.get("data") or ""))
            if rewritten:
                # 保留原 query 关键词并入改写式，避免改写丢词
                return rewritten + " " + original, model
    except Exception:
        pass
    return original, model


def rewrite_query_cached(query: str, cfg: "SearchConfig") -> tuple[str, str, bool, str]:
    """按配置三态改写；返回 (检索用 query, 原始 query, 是否改写, 决策原因)。

    原因取值：off / cache / auto_rule_skip / auto_budget / auto / always / empty。
    """
    original = (query or "").strip()
    if not original:
        return "", "", False, "empty"
    mode = getattr(cfg, "search_rewrite_mode", "off")
    if mode == "off":
        return original, original, False, "off"

    cached = _cache_get(original, int(getattr(cfg, "rewrite_cache_ttl", 604800)))
    if cached:
        return cached, original, cached != original, "cache"

    if mode == "auto":
        if not _looks_natural(original, int(getattr(cfg, "rewrite_min_chars", 20))):
            return original, original, False, "auto_rule_skip"
        if not _budget_ok():
            return original, original, False, "auto_budget"

    final, model = _do_rewrite(original)
    if final != original:
        _cache_set(original, final, int(getattr(cfg, "rewrite_cache_ttl", 604800)), model)
    return final, original, final != original, mode


def rewrite_query(query: str, enabled: bool = True) -> tuple[str, str]:
    """旧签名兼容：返回 (检索用 query, 原始 query)。enabled=False 直接原样返回。"""
    original = (query or "").strip()
    if not original:
        return "", ""
    if not enabled:
        return original, original
    if not _budget_ok():
        return original, original
    final, _ = _do_rewrite(original)
    return final, original


def clear_cache() -> None:
    """清空改写缓存（配置变更或排查时使用）。"""
    with _LOCK:
        _CACHE.clear()
