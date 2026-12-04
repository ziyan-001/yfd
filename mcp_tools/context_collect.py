# -*- coding: utf-8 -*-
"""场景上下文收集（确定性，不调 LLM）。

供「场景化答案适配」与「上下文感知前置」共用：
  - 用户画像：fragments.db.user_profiles 的 domain / role；
  - 近期主题：knowledge_meta.db.query_events 中该用户近 N 天查询去重 top；
  - 技术栈推断：项目团队卡 / 碎片的 tags 聚合（projects 表暂无 tech_stack 字段）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from storage import KnowledgeStore

_DIR = Path(__file__).resolve().parent.parent  # knowledge/
_FRAGMENTS_DB = Path(os.environ.get("FRAGMENT_DB_PATH", _DIR / "fragments.db"))
_META_DB = Path(os.environ.get("KNOWLEDGE_META_DB_PATH", _DIR / "knowledge_meta.db"))

_profile_cache: dict[str, dict] = {}
_profile_loaded = False
_lock = threading.Lock()


def _load_profiles() -> None:
    global _profile_loaded
    if _profile_loaded:
        return
    with _lock:
        if _profile_loaded:
            return
        try:
            conn = sqlite3.connect(str(_FRAGMENTS_DB), timeout=5)
            for r in conn.execute("SELECT user_id, name, domain, role FROM user_profiles"):
                if r[0]:
                    _profile_cache[r[0]] = {
                        "user_id": r[0], "name": r[1] or "",
                        "domain": r[2] or "", "role": r[3] or "",
                    }
            conn.close()
        except Exception:
            pass
        _profile_loaded = True


def user_profile(user_id: str) -> dict:
    """读取用户画像（domain / role / name）；无画像返回空 dict。"""
    if not user_id:
        return {}
    _load_profiles()
    return dict(_profile_cache.get(user_id) or {})


def recent_query_topics(user_id: str, days: int = 7, limit: int = 5) -> list[str]:
    """近 N 天查询去重 top（按出现次数降序），用于适配上下文与前置检索词。"""
    uid = (user_id or "").strip()
    if not uid:
        return []
    since = time.time() - max(1, int(days)) * 86400
    try:
        conn = sqlite3.connect(str(_META_DB), timeout=5)
        rows = conn.execute(
            "SELECT query_text FROM query_events WHERE user_id=? AND created_at>=? "
            "AND query_text<>'' ORDER BY created_at DESC LIMIT 200",
            (uid, since),
        ).fetchall()
        conn.close()
    except Exception:
        return []
    counts: dict[str, int] = {}
    order: list[str] = []
    for (text,) in rows:
        q = (text or "").strip()
        if not q:
            continue
        # 长文本 / 多行多为粘贴的日志或报错，不作为“近期主题”注入推荐与适配上下文
        if len(q) > 80 or "\n" in q:
            continue
        key = q[:60]
        if key not in counts:
            order.append(key)
        counts[key] = counts.get(key, 0) + 1
    first_pos = {k: i for i, k in enumerate(order)}
    order.sort(key=lambda x: (-counts[x], first_pos[x]))
    return order[: max(1, int(limit))]


def project_tech_stack(project_id: str, store: Optional["KnowledgeStore"] = None,
                       limit: int = 60) -> str:
    """从项目团队卡的 tags 聚合技术关键词（推断栈），去重后取前 8 个。"""
    if not project_id:
        return ""
    tags: list[str] = []
    try:
        if store is None:
            from storage import get_store
            store = get_store()
        cards = store.list_cards_by_project(project_id, library="team", limit=limit)
    except Exception:
        cards = []
    for c in cards:
        for t in (getattr(c, "tags", None) or []):
            t = str(t).strip()
            if t and t not in tags and len(t) <= 20:
                tags.append(t)
    return "、".join(tags[:8])


def build_adapt_context(user_id: str, project: Optional[dict] = None,
                        store: Optional["KnowledgeStore"] = None) -> dict:
    """组装适配上下文（项目 + 用户 + 近期主题 + 推断技术栈）。"""
    project = project or {}
    profile = user_profile(user_id)
    pid = (project.get("project_id") or "").strip()
    return {
        "project": {
            "project_id": pid,
            "name": project.get("name") or "",
            "domain": project.get("domain") or "",
            "description": project.get("description") or "",
            "tech_stack": project_tech_stack(pid, store) if pid else "",
        },
        "user": {
            "user_id": user_id or "",
            "name": profile.get("name") or "",
            "domain": profile.get("domain") or "",
            "role": profile.get("role") or "",
        },
        "recent_topics": recent_query_topics(user_id, days=7, limit=3),
    }
