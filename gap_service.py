# -*- coding: utf-8 -*-
"""缺口闭环业务编排：采集信号 → 聚类 → 已覆盖判定 → 邀请 → 闭合回链。

对应《缺口驱动与知识补全闭环方案》P0：
  - 信号 1/2：搜索空结果/低相关、对话无引用/低相关（隐式采集，零点击）；
  - 准实时聚类 + 已覆盖判定 + 加权分 + 优先级 + 状态机；
  - 分享路由前两级（项目成员 → 专家地图）+ 邀请速率防护；
  - 通知 + 待办触达；新卡发布 → 覆盖判定 → 闭合 → 回链提问者。

约束：所有函数异常只记日志，不向上抛（Web 埋点、回调链路不得被缺口模块拖垮）。
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from gap_store import GapConfig, GapStore, get_gap_config, get_gap_store

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("open", "inviting", "assigned")
_FINAL_STATUSES = ("resolved", "dismissed")
_WS = re.compile(r"\s+")
_EDGE = re.compile(r"^[\s\-—:;,.。、?？!！]+|[\s\-—:;,.。、?？!！]+$")


# ============================================================= 文本归一化
def normalize_query(text: str) -> str:
    """查询归一化：复用 Q 规范化规则清洗，再做小写与去边缘标点。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    try:
        from mcp_tools.q_normalize import clean_question
        s = clean_question(raw)
    except Exception:
        s = raw
    s = _WS.sub(" ", s).strip().lower()
    return _EDGE.sub("", s)[:200].strip()


def signature_of(text: str) -> str:
    norm = normalize_query(text)
    return hashlib.md5(norm.encode("utf-8")).hexdigest() if norm else ""


# ============================================================= 信号采集
def record_query(
    scene: str,
    query: str,
    user_id: str,
    top_relevance: float = 0.0,
    cited_count: int = 0,
    project_id: str = "",
    session_id: str = "",
    message_id: Optional[int] = None,
    extra_tags: Optional[list[dict]] = None,
) -> Optional[int]:
    """记录一次查询并写入未解决信号（隐式、异步调用）。返回事件 id 或 None。

    extra_tags 用于诊断等场景追加固定标记（如 error_diagnosis / hit），
    与按相关度自动生成的信号标签合并后一起落库。
    """
    try:
        uid = (user_id or "").strip()
        q = (query or "").strip()
        if not uid or not q:
            return None
        cfg = get_gap_config()
        if not cfg.gap_enable:
            return None
        norm = normalize_query(q)
        sig = signature_of(q)
        if not sig:
            return None

        tags: list[dict] = []
        rel = float(top_relevance or 0.0)
        if scene == "chat":
            if int(cited_count or 0) <= 0 or rel < cfg.gap_signal_low_relevance:
                tags.append({"t": "no_citation", "w": 1.0})
        else:
            if rel < cfg.gap_signal_low_relevance:
                tags.append({"t": "low_relevance", "w": 1.0})
        for t in (extra_tags or []):
            if isinstance(t, dict) and t.get("t"):
                if not any(x.get("t") == t["t"] for x in tags):
                    tags.append(t)

        event_id = get_gap_store().add_event(
            user_id=uid, scene=scene or "search", query_text=q, query_norm=norm,
            query_signature=sig, project_id=project_id or "",
            session_id=session_id or "", message_id=message_id,
            top_relevance=rel, cited_count=int(cited_count or 0),
            hit=0, signal_tags=tags, dedup_window=cfg.gap_signal_dedup_window,
        )
        if tags:
            kick_cluster()
        return event_id
    except Exception as exc:  # noqa: BLE001
        logger.debug("record_query failed: %s", exc)
        return None


_kick_lock = threading.Lock()
_kick_timer: Optional[threading.Timer] = None


def kick_cluster(delay: float = 5.0) -> None:
    """去抖触发一次聚类（默认 5 秒），不阻塞调用方。"""
    global _kick_timer
    try:
        with _kick_lock:
            if _kick_timer is not None and _kick_timer.is_alive():
                return
            timer = threading.Timer(delay, _safe_cluster)
            timer.daemon = True
            _kick_timer = timer
            timer.start()
    except Exception:  # noqa: BLE001
        pass


def _safe_cluster() -> None:
    try:
        cluster_and_promote()
    except Exception as exc:  # noqa: BLE001
        logger.warning("cluster_and_promote failed: %s", exc)


# ============================================================= 聚类 / 升级
def _priority(weighted: float, distinct_users: int, age_days: float,
              cfg: GapConfig) -> float:
    half = max(1.0, float(cfg.gap_recency_half_life_days or 14))
    recency = math.exp(-max(0.0, age_days) / half)
    return round(float(weighted) * math.log2(max(1, int(distinct_users)) + 1) * recency, 4)


def _query_vec(text: str) -> Optional[list[float]]:
    try:
        from embedding import get_embedder

        emb = get_embedder()
        if not getattr(emb, "is_available", False):
            return None
        return emb.embed_query(text)
    except Exception:  # noqa: BLE001
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def is_covered(queries: list[str], cfg: GapConfig) -> bool:
    """已覆盖判定：任一原始问法的 top-1 语义相关度达到覆盖阈值即视为已有答案。

    使用 bge 原始余弦（噪声底 ~0.6，真命中 ≥0.73），与阈值表 calibration 同域；
    不用融合分，避免 RRF 量纲把无关卡抬到阈值之上。
    """
    threshold = float(cfg.gap_covered_relevance)
    if threshold >= 1.0:
        return False
    if threshold <= 0.0:
        return True
    try:
        from storage import get_store

        store = get_store()
    except Exception:  # noqa: BLE001
        return False
    for q in (queries or [])[:3]:
        if not q:
            continue
        vec = _query_vec(q)
        if not vec:
            continue
        try:
            hits = store.embedding_knn(vec, k=10)
            id2card = store.get_cards_by_ids([cid for cid, _ in hits]) if hits else {}
            for cid, sim in hits:
                card = id2card.get(cid)
                if card is None or getattr(card, "status", "published") != "published":
                    continue
                if float(sim) >= threshold:
                    return True
        except Exception:  # noqa: BLE001
            continue
    return False


_cluster_lock = threading.Lock()


def cluster_and_promote(cfg: Optional[GapConfig] = None) -> dict:
    """增量聚类入口：单飞执行，避免定时器 / 调度器 / 手动触发并发重复邀请。"""
    if not _cluster_lock.acquire(blocking=False):
        return {"ok": True, "skipped": "busy"}
    try:
        return _cluster_and_promote_impl(cfg)
    finally:
        _cluster_lock.release()


def _cluster_and_promote_impl(cfg: Optional[GapConfig] = None) -> dict:
    """增量聚类最近 7 天查询流水，达标的升级为缺口并按优先级发起邀请。"""
    cfg = cfg or get_gap_config()
    summary = {"ok": True, "enabled": bool(cfg.gap_enable), "groups": 0,
               "created": 0, "updated": 0, "covered": 0, "invited": 0}
    if not cfg.gap_enable:
        return summary

    gs = get_gap_store()
    now = time.time()
    events = gs.events_since(now - 7 * 86400)
    if not events:
        return summary

    groups: dict[tuple[str, str], dict] = {}
    for e in events:
        sig = e.get("query_signature") or ""
        if not sig:
            continue
        pid = e.get("project_id") or ""
        key = (sig, pid)
        agg = groups.get(key)
        if agg is None:
            agg = groups[key] = {
                "signature": sig, "project_id": pid, "count": 0, "weighted": 0.0,
                "miss": 0, "unsolved": 0, "users": [], "queries": [], "norms": [],
                "first": float(e.get("created_at") or now),
                "last": float(e.get("created_at") or now),
            }
        agg["count"] += 1
        uid = e.get("user_id") or ""
        if uid and uid not in agg["users"]:
            agg["users"].append(uid)
        qtext = (e.get("query_text") or "").strip()
        if qtext and qtext not in agg["queries"] and len(agg["queries"]) < 5:
            agg["queries"].append(qtext)
        qnorm = (e.get("query_norm") or "").strip()
        if qnorm:
            agg["norms"].append(qnorm)
        for tag in e.get("signal_tags") or []:
            try:
                w = float(tag.get("w") or 0.0)
            except (TypeError, ValueError):
                w = 0.0
            if w <= 0:
                continue
            agg["weighted"] += w
            agg["miss"] += 1
            if tag.get("t") == "no_citation":
                agg["unsolved"] += 1
        agg["first"] = min(agg["first"], float(e.get("created_at") or now))
        agg["last"] = max(agg["last"], float(e.get("created_at") or now))

    summary["groups"] = len(groups)
    for agg in groups.values():
        distinct = len(agg["users"])
        weighted = round(agg["weighted"], 4)
        can_upgrade = (
            (weighted >= cfg.gap_upgrade_score and distinct >= cfg.gap_upgrade_min_users)
            or distinct >= cfg.gap_upgrade_distinct_users
        )
        if not can_upgrade:
            continue

        samples = agg["queries"] or [agg["norms"][0] if agg["norms"] else ""]
        samples = [s for s in samples if s][:5]
        if not samples:
            continue

        existing = gs.find_gap(agg["signature"], agg["project_id"])
        if existing and existing.get("status") in _FINAL_STATUSES:
            continue  # 已闭合/已关闭，不重复打扰（新一波需求留待 P1 重开）

        if is_covered(samples, cfg):
            summary["covered"] += 1
            if existing:
                gs.update_gap(existing["gap_id"], status="dismissed",
                              resolved_card_id="", resolved_by="", resolved_at=now)
            continue

        topic = max(set(agg["norms"]), key=agg["norms"].count) if agg["norms"] else samples[0]
        created_at = float(existing.get("created_at") or agg["first"]) if existing else agg["first"]
        age_days = max(0.0, (now - created_at) / 86400.0)
        priority = _priority(weighted, distinct, age_days, cfg)
        status = existing.get("status") if existing and existing.get("status") in ACTIVE_STATUSES else "open"
        gap_id = existing.get("gap_id") if existing else f"gap_{uuid.uuid4().hex[:12]}"

        gap = gs.upsert_gap(
            gap_id=gap_id, query_signature=agg["signature"], topic=topic[:80],
            project_id=agg["project_id"], sample_queries=samples,
            occurrence_count=agg["count"], weighted_score=weighted,
            miss_count=agg["miss"], unsolved_count=agg["unsolved"],
            distinct_users=distinct, asker_ids=agg["users"], priority=priority,
            status=status, created_at=created_at, updated_at=now,
        )
        if existing:
            summary["updated"] += 1
        else:
            summary["created"] += 1
        if gap and gap.get("status") == "open" and priority >= cfg.gap_invite_priority:
            if invite_next(gap, cfg):
                summary["invited"] += 1
    return summary


# ============================================================= 邀请路由
def route_candidates(gap: dict, cfg: GapConfig) -> list[dict]:
    """分享路由前两级：项目成员（owner 优先）→ 专家地图；排除提问者。"""
    askers = set(gap.get("asker_ids") or [])
    cands: list[dict] = []
    seen: set[str] = set(askers)

    pid = gap.get("project_id") or ""
    if pid:
        try:
            from project_store import get_project_store
            members = get_project_store().list_members(pid)
            members.sort(key=lambda m: 0 if m.get("role") == "owner" else 1)
            for m in members:
                uid = (m.get("user_id") or "").strip()
                if uid and uid not in seen:
                    cands.append({"user_id": uid, "reason": "project_member"})
                    seen.add(uid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("project candidates failed: %s", exc)

    try:
        from mcp_tools.expert_map import expert_search
        first_asker = next(iter(askers), "") if askers else ""
        res = expert_search(query=gap.get("topic") or "", limit=5,
                            exclude_user_id=first_asker or None,
                            viewer_id=first_asker or None)
        for e in res.get("experts") or []:
            uid = (e.get("user_id") or "").strip()
            if uid and uid not in seen:
                cands.append({"user_id": uid, "reason": "expert_map"})
                seen.add(uid)
    except Exception as exc:  # noqa: BLE001
        logger.debug("expert candidates failed: %s", exc)
    return cands


def invite_next(gap: dict, cfg: Optional[GapConfig] = None,
                force: bool = False) -> Optional[dict]:
    """为缺口匹配并发出下一条邀请；返回邀请记录或 None。"""
    cfg = cfg or get_gap_config()
    if not gap:
        return None
    gs = get_gap_store()
    now = time.time()
    last = float(gap.get("last_invited_at") or 0.0)
    if not force and last and (now - last) < max(0, cfg.gap_invite_cooldown):
        return None

    askers = set(gap.get("asker_ids") or [])
    invited = {i.get("invitee_id") for i in gs.list_invitations(gap["gap_id"])}
    for cand in route_candidates(gap, cfg):
        uid = cand["user_id"]
        if uid in askers or uid in invited:
            continue
        if cfg.gap_invite_daily_cap and gs.count_invites_for_invitee_since(
                uid, now - 86400) >= cfg.gap_invite_daily_cap:
            continue
        if cfg.gap_invite_global_rate and gs.count_invites_since(
                now - 60) >= cfg.gap_invite_global_rate:
            break
        inv = gs.add_invitation(gap["gap_id"], uid)
        if not inv:
            continue
        _notify_invite(gap, uid)
        gs.update_gap(gap["gap_id"], status="inviting", last_invited_at=now)
        return inv
    return None


def _notify_invite(gap: dict, invitee_id: str) -> None:
    topic = gap.get("topic") or "未命名主题"
    samples = gap.get("sample_queries") or []
    try:
        from notification_store import notify
        notify(
            invitee_id, "gap_invite", f"有人求助：{topic}",
            "；".join(samples[:2])[:160],
            {"kind": "gap_invite", "gap_id": gap.get("gap_id"),
             "question": (samples[0] if samples else topic),
             "query_signature": gap.get("query_signature") or "",
             "project_id": gap.get("project_id") or ""},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("gap invite notify failed: %s", exc)
    try:
        from todo_store import get_todo_store
        due = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
        get_todo_store().create_for_source(
            invitee_id, f"补一张经验卡：{topic}", "gap", gap.get("gap_id") or "", due)
    except Exception as exc:  # noqa: BLE001
        logger.debug("gap invite todo failed: %s", exc)


# ============================================================= 邀请状态流转
def accept_invitation(gap_id: str, user_id: str) -> dict:
    gs = get_gap_store()
    inv = gs.get_invitation(gap_id, user_id)
    if not inv:
        return {"ok": False, "reason": "invitation_not_found"}
    gs.update_invitation(gap_id, user_id, status="accepted", acted_at=time.time())
    gs.update_gap(gap_id, status="assigned")
    return {"ok": True, "gap_id": gap_id}


def decline_invitation(gap_id: str, user_id: str) -> dict:
    gs = get_gap_store()
    inv = gs.get_invitation(gap_id, user_id)
    if not inv:
        return {"ok": False, "reason": "invitation_not_found"}
    gs.update_invitation(gap_id, user_id, status="declined", acted_at=time.time())
    gap = gs.get_gap(gap_id)
    if gap:
        gs.update_gap(gap_id, status="open")
        invite_next(gap, force=True)
    return {"ok": True, "gap_id": gap_id}


def mark_produced(gap_id: str, user_id: str, card_id: str) -> None:
    try:
        gs = get_gap_store()
        if gs.get_invitation(gap_id, user_id):
            gs.update_invitation(gap_id, user_id, status="produced",
                                 produced_card_id=card_id, acted_at=time.time())
            gs.update_gap(gap_id, status="assigned")
    except Exception as exc:  # noqa: BLE001
        logger.debug("mark_produced failed: %s", exc)


# ============================================================= 闭合与回链
def close_gaps_for_card(card: Any) -> list[str]:
    """新卡发布后判定覆盖：命中则闭合缺口并回链所有提问者。返回闭合的 gap_id。"""
    if card is None:
        return []
    try:
        cfg = get_gap_config()
        if not cfg.gap_enable:
            return []
        gs = get_gap_store()
        card_id = getattr(card, "card_id", "")
        question = getattr(card, "question", "") or ""
        norm = normalize_query(question)
        if not card_id or not norm:
            return []
        contributor = getattr(card, "contributor_id", "") or ""
        now = time.time()
        closed: list[str] = []
        for gap in gs.list_gaps(ACTIVE_STATUSES, limit=200):
            samples = [s for s in (gap.get("sample_queries") or []) if s]
            if not samples:
                continue
            best = 0.0
            if any(normalize_query(s) == norm for s in samples):
                best = 1.0
            if best < cfg.gap_resolve_relevance:
                best = max(best, _relevance_to_card(samples, card_id))
            if best < cfg.gap_resolve_relevance:
                continue
            gs.update_gap(gap["gap_id"], status="resolved", resolved_card_id=card_id,
                          resolved_by=contributor, resolved_at=now)
            for inv in gs.list_invitations(gap["gap_id"]):
                if inv.get("invitee_id") == contributor and inv.get("status") in (
                        "pending", "accepted"):
                    gs.update_invitation(gap["gap_id"], contributor, status="produced",
                                         produced_card_id=card_id, acted_at=now)
            _notify_resolved(gap, card_id, contributor)
            closed.append(gap["gap_id"])
        return closed
    except Exception as exc:  # noqa: BLE001
        logger.warning("close_gaps_for_card failed: %s", exc)
        return []


def _relevance_to_card(samples: list[str], card_id: str) -> float:
    """判断新卡与缺口问法的最高语义相关度（bge 原始余弦，与阈值同域）。"""
    try:
        from storage import get_store

        store = get_store()
        card = store.get_card(card_id)
        if card is None:
            return 0.0
        card_vec = store.embedding_get(card_id)
        if not card_vec:
            from embedding import get_embedder

            emb = get_embedder()
            if not getattr(emb, "is_available", False):
                return 0.0
            card_vec = emb.embed_one((card.question or "") + "\n" + (card.solution or ""))
        if not card_vec:
            return 0.0
        best = 0.0
        for q in samples[:3]:
            vec = _query_vec(q)
            if vec:
                best = max(best, _cosine(vec, card_vec))
        return best
    except Exception:  # noqa: BLE001
        return 0.0


def _notify_resolved(gap: dict, card_id: str, contributor: str) -> None:
    topic = gap.get("topic") or "你问过的问题"
    try:
        from notification_store import notify
    except Exception:  # noqa: BLE001
        return
    for uid in gap.get("asker_ids") or []:
        uid = (uid or "").strip()
        if not uid or uid == contributor:
            continue
        try:
            notify(uid, "gap_resolved", f"你问过的「{topic}」现在有经验卡了",
                   "点击直达答案，无需再次追问。",
                   {"kind": "gap_resolved", "card_id": card_id,
                    "gap_id": gap.get("gap_id")})
        except Exception:  # noqa: BLE001
            continue


# ============================================================= 夜间清理
def cleanup() -> dict:
    """无活动缺口 dismiss；超时未响应邀请轮转下一位。"""
    gs = get_gap_store()
    cfg = get_gap_config()
    now = time.time()
    result = {"dismissed": 0, "expired": 0}
    if not cfg.gap_enable:
        return result
    cutoff = now - max(1, cfg.gap_no_activity_days) * 86400
    for gap in gs.list_gaps(ACTIVE_STATUSES, limit=1000):
        if float(gap.get("updated_at") or 0.0) < cutoff:
            gs.update_gap(gap["gap_id"], status="dismissed")
            result["dismissed"] += 1
    invite_cutoff = now - max(1, cfg.gap_invite_pending_days) * 86400
    for inv in gs.pending_invitations_older_than(invite_cutoff):
        gs.update_invitation(inv["gap_id"], inv["invitee_id"],
                             status="expired", acted_at=now)
        result["expired"] += 1
        gap = gs.get_gap(inv["gap_id"])
        if gap and gap.get("status") in ACTIVE_STATUSES:
            invite_next(gap, cfg, force=True)
    return result


# ============================================================= 查询（脱敏）
def gap_detail(gap_id: str, viewer: str = "") -> Optional[dict]:
    gs = get_gap_store()
    gap = gs.get_gap(gap_id)
    if not gap:
        return None
    viewer = (viewer or "").strip()
    askers = gap.get("asker_ids") or []
    inv = gs.get_invitation(gap_id, viewer) if viewer else None
    allowed = bool(inv) or (viewer and viewer in askers)
    if not allowed and gap.get("project_id") and viewer:
        try:
            from project_store import get_project_store
            allowed = get_project_store().is_member(gap["project_id"], viewer)
        except Exception:  # noqa: BLE001
            allowed = False
    if not allowed:
        return None
    return {
        "gap_id": gap.get("gap_id"),
        "topic": gap.get("topic") or "",
        "project_id": gap.get("project_id") or "",
        "sample_queries": (gap.get("sample_queries") or [])[:5],
        "status": gap.get("status"),
        "priority": gap.get("priority"),
        "occurrence_count": gap.get("occurrence_count"),
        "miss_count": gap.get("miss_count"),
        "distinct_users": gap.get("distinct_users"),
        "asker_count": len(askers),
        "resolved_card_id": gap.get("resolved_card_id") or "",
        "created_at": gap.get("created_at"),
        "updated_at": gap.get("updated_at"),
        "my_invitation": inv,
        "can_produce": bool(inv) or bool(viewer and viewer in askers),
    }


def gap_list(statuses: Optional[list[str]] = None, limit: int = 100) -> list[dict]:
    gs = get_gap_store()
    return [{
        "gap_id": g.get("gap_id"),
        "topic": g.get("topic") or "",
        "project_id": g.get("project_id") or "",
        "status": g.get("status"),
        "priority": g.get("priority"),
        "occurrence_count": g.get("occurrence_count"),
        "miss_count": g.get("miss_count"),
        "distinct_users": g.get("distinct_users"),
        "asker_count": len(g.get("asker_ids") or []),
        "sample_preview": (g.get("sample_queries") or [""])[0],
        "created_at": g.get("created_at"),
        "updated_at": g.get("updated_at"),
    } for g in gs.list_gaps(statuses or list(ACTIVE_STATUSES), limit=limit)]
