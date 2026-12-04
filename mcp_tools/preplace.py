# -*- coding: utf-8 -*-
"""上下文感知的经验前置：在用户没主动搜时，把高相关、高验证的经验卡送到面前。

复用 push_relevant_cards 的「检索 + 硬门槛 + 排序」思路（不重复实现），新增：
  - 多来源上下文（近期 query_events 主题 / 参与项目 / 用户域）；
  - 曝光去重与每日配额（user_card_exposure）；
  - 三个落点：概览「为你推荐」、项目加入通知、每周摘要。

精度优先：preplace_min_relevance 硬门槛 + 标题/标签确定性命中兜底，空结果不推。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from mcp_tools.push_experience import _title_hit
from mcp_tools.search import knowledge_search_ex
from mcp_tools.search_config import SearchConfig, get_config
from mcp_tools.visibility import filter_by_classification
from preplace_store import PreplaceConfig, get_preplace_config

if TYPE_CHECKING:
    from storage import KnowledgeStore


def _search_cfg(cfg: SearchConfig) -> SearchConfig:
    return SearchConfig.from_dict(
        {**cfg.to_dict(), "search_rewrite_mode": "off", "enable_query_rewrite": False})


def _to_item(card: dict, topic: str, reason: str, trigger: str) -> dict:
    sol = (card.get("solution") or "").strip()
    return {
        "card_id": card.get("card_id"),
        "question": card.get("question") or "",
        "solution": sol[:180],
        "similarity": round(float(card.get("similarity") or 0.0), 4),
        "confidence": card.get("confidence"),
        "final_score": round(float(card.get("final_score") or 0.0), 4),
        "authority_level": card.get("authority_level"),
        "verify_count": card.get("verify_count") or 0,
        "disputed": bool(card.get("disputed")),
        "source_name": card.get("source_name") or "",
        "matched_topic": topic,
        "reason": reason,
        "trigger": trigger,
    }


def _pinned_items(
    user_id: str,
    pre_cfg: PreplaceConfig,
    store: Optional["KnowledgeStore"],
    max_classification: str,
    trigger: str,
) -> list[dict]:
    """演示置顶推荐：按配置顺序返回固定卡片，跳过主题检索与曝光过滤。"""
    ids = (getattr(pre_cfg, "preplace_pinned_cards", {}) or {}).get(user_id) or []
    if not ids:
        return []
    if store is None:
        try:
            from storage import get_store

            store = get_store()
        except Exception:
            return []
    try:
        found = store.get_cards_by_ids([str(i) for i in ids])
    except Exception:
        return []
    out: list[dict] = []
    for cid in ids:
        c = found.get(str(cid))
        if c is None:
            continue
        if getattr(c, "status", "published") != "published":
            continue
        if not _within({"classification": getattr(c, "classification", None)},
                       max_classification):
            continue
        out.append(_to_item({
            "card_id": getattr(c, "card_id", ""),
            "question": getattr(c, "question", "") or "",
            "solution": getattr(c, "solution", "") or "",
            "similarity": 1.0,
            "confidence": (getattr(c, "posterior_mean", None)
                           or getattr(c, "confidence", None)),
            "final_score": 1.0,
            "authority_level": getattr(c, "authority_level", None),
            "verify_count": getattr(c, "verify_count", 0) or 0,
            "disputed": bool(getattr(c, "disputed", False)),
            "source_name": getattr(c, "source_name", "") or "",
        }, "置顶推荐", "近期重点关注", trigger))
    return out[:max(1, int(pre_cfg.preplace_home_panel_max))]


def retrieve_for_queries(
    queries: list[tuple[str, str]],
    user_id: str,
    store: Optional["KnowledgeStore"] = None,
    search_cfg: Optional[SearchConfig] = None,
    pre_cfg: Optional[PreplaceConfig] = None,
    max_classification: str = "L4",
    limit: int = 3,
    trigger: str = "preplace",
    domain: Optional[str] = None,
) -> list[dict]:
    """把 [(query, reason)] 转成推荐卡列表：硬门槛 → 密级 → 曝光去重 → 配额排序。

    不写曝光表，由调用方按实际展示的卡统一记录。
    """
    uid = (user_id or "").strip()
    if not uid or not queries:
        return []
    pre_cfg = pre_cfg or get_preplace_config()
    if not pre_cfg.preplace_enable:
        return []
    search_cfg = search_cfg or get_config(store)
    cfg = _search_cfg(search_cfg)
    min_rel = float(pre_cfg.preplace_min_relevance)

    blocked: set[str] = set()
    remaining = max(0, int(pre_cfg.preplace_user_daily_cap)
                    - _today_count(uid))
    try:
        from exposure_store import get_exposure_store

        blocked = get_exposure_store().blocked_card_ids(
            uid, repeat_days=pre_cfg.preplace_exposure_repeat_days)
    except Exception:
        blocked = set()
    quota = min(max(1, int(limit)), remaining)
    if quota <= 0:
        return []

    pool: dict[str, dict] = {}
    for query, reason in queries:
        q = (query or "").strip()
        if not q:
            continue
        try:
            hits = knowledge_search_ex(q, k=10, config=cfg, store=store,
                                       library="shared", domain=domain)
        except Exception:
            continue
        for h in hits:
            cid = h.get("card_id")
            if not cid or cid in blocked:
                continue
            rel = float(h.get("similarity") or 0.0)
            if rel < min_rel and not _title_hit(q, h):
                continue
            if not _within(h, max_classification):
                continue
            item = _to_item(h, q, reason, trigger)
            prev = pool.get(cid)
            if prev is None or item["final_score"] > prev["final_score"]:
                pool[cid] = item

    items = sorted(pool.values(), key=lambda x: (-x["final_score"], -x["similarity"]))
    return items[:quota]


def _within(card: dict, max_classification: str) -> bool:
    return bool(filter_by_classification([card], max_classification))


def _today_count(user_id: str) -> int:
    try:
        from exposure_store import get_exposure_store

        return get_exposure_store().daily_count(user_id, "preplace")
    except Exception:
        return 0


def _context_queries(user_id: str, store: Optional["KnowledgeStore"]) -> list[tuple[str, str]]:
    """近期主题 + 参与项目 → 检索词与推荐理由（确定性，不调 LLM）。"""
    queries: list[tuple[str, str]] = []
    try:
        from mcp_tools.context_collect import recent_query_topics

        for t in recent_query_topics(user_id, days=7, limit=3):
            queries.append((t, f"你近期关注「{t[:24]}」"))
    except Exception:
        pass
    try:
        from project_store import get_project_store

        ps = get_project_store()
        projects = ps.list_projects_for_user(user_id)[:2]
        for p in projects:
            name = p.get("name") or p.get("project_id") or ""
            desc = (p.get("description") or "").strip()
            q = f"{name} {desc[:60]}".strip()
            if q:
                queries.append((q, f"来自你参与的项目「{name}」"))
    except Exception:
        pass
    return queries


def recommend_for_user(
    user_id: str,
    store: Optional["KnowledgeStore"] = None,
    max_classification: str = "L4",
    trigger: str = "preplace",
) -> dict:
    """概览「为你推荐」：基于近期主题 + 参与项目的主动推卡。"""
    uid = (user_id or "").strip()
    if not uid:
        return {"ok": True, "items": [], "reason": "not_logged_in"}
    pre_cfg = get_preplace_config()
    if not pre_cfg.preplace_enable:
        return {"ok": True, "items": [], "reason": "disabled"}
    pinned = _pinned_items(uid, pre_cfg, store, max_classification, trigger)
    if pinned:
        return {"ok": True, "items": pinned, "reason": "pinned",
                "meta": {"pinned": True}}
    queries = _context_queries(uid, store)
    if not queries:
        return {"ok": True, "items": [], "reason": "no_context"}
    items = retrieve_for_queries(
        queries, uid, store=store, pre_cfg=pre_cfg,
        max_classification=max_classification,
        limit=int(pre_cfg.preplace_home_panel_max),
        trigger=trigger,
    )
    _record_exposure(uid, items, trigger)
    return {"ok": True, "items": items,
            "reason": "" if items else "no_match",
            "meta": {"queries": [q for q, _ in queries],
                     "cap": pre_cfg.preplace_user_daily_cap}}


def _record_exposure(user_id: str, items: list[dict], trigger: str) -> None:
    if not items:
        return
    try:
        from exposure_store import get_exposure_store

        get_exposure_store().record_exposure(
            user_id, [i.get("card_id") for i in items if i.get("card_id")], trigger)
    except Exception:
        pass


def weekly_digest(
    user_id: str,
    store: Optional["KnowledgeStore"] = None,
    max_classification: str = "L4",
) -> list[dict]:
    """每周摘要：近期 query_signature 去重 top-5 检索，输出高验证卡。"""
    pre_cfg = get_preplace_config()
    if not pre_cfg.preplace_enable or not pre_cfg.preplace_weekly_digest:
        return []
    try:
        from mcp_tools.context_collect import recent_query_topics
    except Exception:
        return []
    topics = recent_query_topics(user_id, days=7, limit=5)
    queries = [(t, f"本周你关注「{t[:24]}」") for t in topics]
    items = retrieve_for_queries(
        queries, user_id, store=store, pre_cfg=pre_cfg,
        max_classification=max_classification,
        limit=int(pre_cfg.preplace_home_panel_max),
        trigger="preplace_weekly",
    )
    _record_exposure(user_id, items, "preplace_weekly")
    return items


def notify_project_join(
    project_id: str,
    user_id: str,
    store: Optional["KnowledgeStore"] = None,
    max_classification: str = "L4",
) -> bool:
    """用户加入项目时推一次该项目踩坑/高验证卡（幂等：同项目只通知一次）。"""
    pre_cfg = get_preplace_config()
    uid = (user_id or "").strip()
    pid = (project_id or "").strip()
    if not pre_cfg.preplace_enable or not pre_cfg.preplace_on_project_join:
        return False
    if not uid or not pid:
        return False
    try:
        from project_store import get_project_store

        ps = get_project_store()
        project = ps.get(pid)
        if not project or not ps.is_member(pid, uid):
            return False
    except Exception:
        return False
    if _already_notified_project(uid, pid):
        return False

    name = project.get("name") or pid
    desc = (project.get("description") or "").strip()
    queries = [(f"{name} {desc[:60]}".strip(), f"你刚加入项目「{name}」")]
    if project.get("domain"):
        queries.append((f"{name} {project['domain']}", f"项目「{name}」相关经验"))
    items = retrieve_for_queries(
        queries, uid, store=store, pre_cfg=pre_cfg,
        max_classification=max_classification,
        limit=int(pre_cfg.preplace_project_join_max),
        trigger="preplace_project",
    )
    if not items:
        return False
    from notification_store import notify

    first = items[0]
    body = f"{name}：{first.get('question')}"
    if len(items) > 1:
        body += f" 等 {len(items)} 条经验"
    notify(uid, "preplace_project", f"加入项目「{name}」的经验提醒", body,
           {"kind": "card", "card_id": first.get("card_id"), "project_id": pid})
    _record_exposure(uid, items, "preplace_project")
    return True


def _already_notified_project(user_id: str, project_id: str) -> bool:
    try:
        from notification_store import get_notification_store

        rows = get_notification_store().list(user_id, limit=200)
        for r in rows:
            p = r.get("payload") or {}
            if r.get("type") == "preplace_project" and p.get("project_id") == project_id:
                return True
    except Exception:
        pass
    return False


def _parse_iso(value: str) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        try:
            return time.mktime(time.strptime(str(value)[:10], "%Y-%m-%d"))
        except Exception:
            return None


def ensure_recent_project_joins(user_id: str, store: Optional["KnowledgeStore"] = None,
                                max_classification: str = "L4") -> int:
    """扫描用户近 N 天新加入的项目并补发提醒（幂等）。

    没有显式「加入项目」接口时，由概览/调度器触发，保证老数据也能演示。
    """
    pre_cfg = get_preplace_config()
    if not pre_cfg.preplace_enable or not pre_cfg.preplace_on_project_join:
        return 0
    try:
        from project_store import get_project_store

        joins = get_project_store().list_memberships(user_id)
    except Exception:
        return 0
    cutoff = time.time() - max(0, int(pre_cfg.preplace_project_join_days)) * 86400
    sent = 0
    for m in joins:
        ts = _parse_iso(m.get("joined_at") or "")
        if ts is None or ts < cutoff:
            continue
        if notify_project_join(m.get("project_id") or "", user_id, store,
                               max_classification):
            sent += 1
    return sent
