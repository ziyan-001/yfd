# -*- coding: utf-8 -*-
"""卡片详情 / 同题多解 / 审核溯源端点。

get_card_detail 未透出 assets / decision_chain / alpha / beta / propagate_zone，
这里从 store.get_card(CardRecord) 补齐，作为详情抽屉与溯源视图的单一数据源。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

import search as mcp_search
from web import deps

router = APIRouter()


class CardCreateIn(BaseModel):
    """主动分享 / 补卡请求。默认 personal，带项目则落团队库。"""

    question: str
    solution: str
    key_points: Optional[list[str]] = None
    tags: Optional[list[str]] = None
    project_id: str = ""
    visibility: str = "personal"   # personal / team / public
    gap_id: str = ""
    domain: str = "it"
    category: str = "其他"
    classification: str = "L1"


class CardPromoteIn(BaseModel):
    """项目经验卡转公开卡：确认后创建公开副本，项目内原卡保持不变。"""

    confirm: bool = False


class DisputeResolveIn(BaseModel):
    """争议处理：keep=核实有效并解除争议，withdraw=确认失效并移出知识库。"""

    action: str
    note: str = ""


class CardReviewIn(BaseModel):
    """经验复核：confirm=确认仍然有效，needs_update=标记待更新。"""

    action: str = "confirm"
    note: str = ""


def _content_fp(question: str, solution: str) -> str:
    """问题 + 方案归一化指纹，用于识别跨库同内容卡片。"""
    q = re.sub(r"\s+", " ", (question or "").strip().lower())
    s = re.sub(r"\s+", " ", (solution or "").strip().lower())
    return q + "\x1f" + s


def _parse_chain(raw: str) -> list:
    try:
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _not_found(card_id: str):
    raise HTTPException(404, detail={"ok": False, "reason": "not_found", "card_id": card_id})


def _project_allows(card) -> bool:
    """团队项目卡仅项目成员可见；无 project_id 的卡片不受此限。"""
    pid = getattr(card, "project_id", "") or ""
    if not pid:
        return True
    caller = (deps.get_caller_id() or "").strip()
    if not caller:
        return False
    try:
        from project_store import get_project_store

        return get_project_store().is_member(pid, caller)
    except Exception:  # noqa: BLE001
        return True


def _ensure_visible(card, library: str = "") -> None:
    """按当前用户密级上限 + 项目成员身份 + 个人库归属校验；不通过统一按 404 处理。"""
    max_rank = deps.class_rank(deps.get_user_max_classification())
    if deps.class_rank(getattr(card, "classification", None)) > max_rank:
        _not_found(card.card_id)
    if not _project_allows(card):
        _not_found(card.card_id)
    if library == "personal":
        caller = (deps.get_caller_id() or "").strip()
        owner = (getattr(card, "contributor_id", "") or "").strip()
        if caller and owner and owner != caller:
            _not_found(card.card_id)


def _can_resolve_dispute(card, library: str, caller: str) -> bool:
    """争议处理权限：个人卡本人；项目卡负责人或贡献人；共享卡贡献人。"""
    if not caller:
        return False
    contributor = (getattr(card, "contributor_id", "") or "").strip()
    if contributor == caller:
        return True
    if library == "personal":
        return False
    project_id = (getattr(card, "project_id", "") or "").strip()
    if not project_id:
        return False
    try:
        from project_store import get_project_store

        project = get_project_store().get(project_id) or {}
        return project.get("owner_id") == caller
    except Exception:  # noqa: BLE001
        return False


def _can_promote(card, library: str, caller: str) -> bool:
    """转公开权限：个人卡本人；项目卡贡献人或项目负责人。"""
    if not caller or bool(getattr(card, "disputed", False)):
        return False
    if getattr(card, "status", "published") != "published":
        return False
    contributor = (getattr(card, "contributor_id", "") or "").strip()
    if library == "personal":
        return contributor == caller
    if library != "team":
        return False
    if contributor == caller:
        return True
    project_id = (getattr(card, "project_id", "") or "").strip()
    if not project_id:
        return False
    try:
        from project_store import get_project_store

        return (get_project_store().get(project_id) or {}).get("owner_id") == caller
    except Exception:  # noqa: BLE001
        return False


def _public_copy_exists(store, card) -> bool:
    """公开库是否已有同内容卡片（用于详情页显示“已在公开库”）。"""
    fp = _content_fp(card.question, card.solution)
    try:
        for existing in store.list_cards(limit=50000, library="shared"):
            if getattr(existing, "status", "published") != "published":
                continue
            if getattr(existing, "visibility", "public") != "public":
                continue
            if _content_fp(existing.question, existing.solution) == fp:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


@router.get("/api/knowledge/todos")
def knowledge_todos(limit: int = Query(50, ge=1, le=200)):
    """概览页「待处理」：仅统计当前用户自己贡献的卡片待办（实时聚合，不落库）。

    公开/共享库的卡片属于全站知识资产，不记在个人头上；个人待办只跟
    personal 库中 contributor_id=当前 callers 的卡片有关。
    项目经验卡不是待办状态，单独返回 project 字段，供「今日事宜提醒」展示，
    不计入待处理 total，避免重复计数。
    """
    uid = (deps.get_caller_id() or "").strip()
    if not uid:
        return {"ok": True, "groups": [], "total": 0, "reason": "caller_not_configured"}
    store = deps.get_store_dep()
    max_rank = deps.class_rank(deps.get_user_max_classification())
    # 个人卡：本人贡献；团队项目卡：本人负责的项目
    personal = [
        c for c in store.list_cards(limit=20000, library="personal")
        if getattr(c, "contributor_id", "") == uid
        and deps.class_rank(getattr(c, "classification", None)) <= max_rank
    ]
    owned_ids: set[str] = set()
    try:
        from project_store import get_project_store

        owned_ids = {p["project_id"]
                     for p in get_project_store().list_owned_projects(uid)}
    except Exception:  # noqa: BLE001
        owned_ids = set()
    team = [
        c for c in store.list_cards(limit=20000, library="team")
        if (getattr(c, "project_id", "") in owned_ids)
        and deps.class_rank(getattr(c, "classification", None)) <= max_rank
    ]
    visible = personal + team

    def pack(c):
        return {
            "card_id": c.card_id,
            "question": c.question,
            "confidence": c.posterior_mean,
            "status": c.status,
            "disputed": bool(c.disputed),
            "verify_count": c.verify_count,
            "authority_level": c.authority_level,
            "domain": c.domain,
            "category": c.category,
            "created_at": c.created_at,
            "project_id": getattr(c, "project_id", "") or "",
            "scope": "project" if getattr(c, "project_id", "") else "personal",
        }

    def build(key, label, icon, predicate, sort_key):
        items = [c for c in visible if predicate(c)]
        items.sort(key=sort_key)
        return {
            "key": key,
            "label": label,
            "icon": icon,
            "count": len(items),
            "items": [pack(c) for c in items[:limit]],
        }

    groups = [
        build("pending", "待发布卡片", "🕓",
              lambda c: c.status in ("inbox", "pending"),
              lambda c: -(c.created_at or 0)),
        build("disputed", "争议待裁决", "⚠️",
              lambda c: c.status == "published" and bool(c.disputed),
              lambda c: (c.posterior_mean or 0)),
        build("missing_points", "待补要点", "📌",
              lambda c: c.status == "published" and not c.key_points,
              lambda c: -(c.created_at or 0)),
        build("low_conf", "低置信待确认", "📉",
              lambda c: c.status == "published" and (c.posterior_mean or 0) < 0.5,
              lambda c: (c.posterior_mean or 0)),
    ]
    project_items = [c for c in visible
                     if c.status == "published" and bool(getattr(c, "project_id", ""))]
    project_items.sort(key=lambda c: -(c.created_at or 0))
    project = {
        "key": "project",
        "label": "我的项目经验卡",
        "icon": "🏗️",
        "count": len(project_items),
        "items": [pack(c) for c in project_items[:limit]],
    }
    return {"ok": True, "groups": groups, "project": project,
            "total": sum(g["count"] for g in groups)}


@router.post("/api/cards")
def create_card(body: CardCreateIn):
    """主动分享经验卡（补卡闭环承载页）：发布即 published，并触发缺口覆盖判定。"""
    caller = (deps.get_caller_id() or "").strip()
    if not caller:
        raise HTTPException(401, detail={"ok": False, "reason": "not_logged_in",
                                         "message": "请先登录"})
    question = (body.question or "").strip()
    solution = (body.solution or "").strip()
    if not question or not solution:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_content",
                                         "message": "问题与方案不能为空"})

    project_id = (body.project_id or "").strip()
    visibility = (body.visibility or "personal").strip().lower()
    if visibility not in ("personal", "team", "public"):
        visibility = "personal"

    if project_id:
        try:
            from project_store import get_project_store

            if not get_project_store().is_member(project_id, caller):
                raise HTTPException(403, detail={"ok": False, "reason": "not_project_member",
                                                 "message": "仅项目成员可发布团队卡"})
        except HTTPException:
            raise
        except Exception:
            pass
        library = "shared" if visibility == "public" else "team"
        visibility = "public" if visibility == "public" else "team"
    elif visibility == "public":
        library = "shared"
    else:
        library = "personal"
        visibility = "personal"

    key_points = [str(k).strip() for k in (body.key_points or []) if str(k).strip()]
    tags = [str(t).strip() for t in (body.tags or []) if str(t).strip()]
    # 主动分享同样经过确定性护栏与脱敏，避免敏感信息直接进入个人 / 团队 / 公开库
    from mcp_tools.admission import admission_decide
    from mcp_tools.guardrail import guardrail_scan
    from mcp_tools.rule_mask import rule_mask

    scan_text = "\n".join([question, solution, *key_points])
    hits = guardrail_scan(scan_text)
    if getattr(admission_decide(hits), "value", "") == "isolate":
        raise HTTPException(400, detail={"ok": False, "reason": "high_risk",
                                         "message": "内容命中高危规则，已阻止发布"})
    if hits:
        question = rule_mask(question, hits).masked_text
        solution = rule_mask(solution, hits).masked_text
        key_points = [rule_mask(k, hits).masked_text for k in key_points]
    contains_sensitive = any(h.category.startswith("pii") for h in hits)
    classification = (body.classification or "L1").strip().upper()
    if contains_sensitive and deps.class_rank(classification) < deps.class_rank("L2"):
        classification = "L2"

    store = deps.get_store_dep()
    # 主动分享的卡片按 L3 个人贡献冷启动：先验均值 0.4，Beta 虚拟证据量 4
    prior_c = 0.4
    alpha0 = prior_c * 4
    beta0 = (1 - prior_c) * 4
    card_id = store.add_card(
        question=question,
        solution=solution,
        key_points=key_points,
        tags=tags,
        contributor_id=caller,
        contributed_date=datetime.now().strftime("%Y-%m-%d"),
        source_type="manual",
        status="published",
        library=library,
        project_id=project_id,
        domain=(body.domain or "it").strip() or "it",
        category=(body.category or "其他").strip() or "其他",
        classification=classification,
        authority_level="L3",
        visibility=visibility,
        confidence=prior_c,
        posterior_mean=prior_c,
        posterior_var=round(alpha0 * beta0 / (((alpha0 + beta0) ** 2) * (alpha0 + beta0 + 1)), 4),
        alpha=alpha0,
        beta=beta0,
    )
    # 新卡立即写入向量，保证可被检索、可参与缺口闭合判定
    try:
        from embedding import get_embedder

        emb = get_embedder()
        if getattr(emb, "is_available", False):
            vec = emb.embed_one(question + "\n" + solution)
            if vec:
                store.embedding_set(
                    card_id, vec, library=library,
                    domain=(body.domain or "it").strip() or "it",
                    category=(body.category or "其他").strip() or "其他",
                )
    except Exception:
        pass

    try:
        from mcp_tools.q_normalize import clean_question
        from question_norm_store import get_question_norm_store

        cleaned = clean_question(question)
        get_question_norm_store().upsert(
            card_id, question, cleaned, cleaned, [], 0.0, "fallback", "rule")
    except Exception:
        pass

    gap_id = (body.gap_id or "").strip()
    if gap_id:
        try:
            from gap_service import mark_produced

            mark_produced(gap_id, caller, card_id)
        except Exception:
            pass

    closed: list[str] = []
    try:
        from gap_service import close_gaps_for_card

        card = store.get_card(card_id)
        closed = close_gaps_for_card(card)
    except Exception:
        closed = []

    return {"ok": True, "card_id": card_id, "library": library,
            "visibility": visibility, "closed_gap_ids": closed}


@router.post("/api/cards/{card_id}/promote")
def promote_card(card_id: str, body: Optional[CardPromoteIn] = None):
    """个人或项目经验卡转公开卡：在公开库创建同内容副本，原卡保持不变。

    权限：个人卡本人；项目卡贡献人或项目负责人；条件：已发布、非争议、密级在当前用户可见范围内。
    公开库已有相同内容时不重复创建，直接复用；转换后的一致与冲突继续沿用
    检索去重、同题多解与争议降权机制，不新增自动仲裁。
    """
    caller = (deps.get_caller_id() or "").strip()
    if not caller:
        raise HTTPException(401, detail={"ok": False, "reason": "not_logged_in",
                                         "message": "请先登录"})
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    library = store.card_library(card_id)
    _ensure_visible(card, library)
    project_id = (getattr(card, "project_id", "") or "").strip()
    if library not in ("personal", "team") or (library == "team" and not project_id):
        raise HTTPException(400, detail={"ok": False, "reason": "not_shareable_card",
                                         "message": "仅个人或项目经验卡可转为公开卡"})
    project: dict = {}
    if project_id:
        try:
            from project_store import get_project_store

            project = get_project_store().get(project_id) or {}
        except Exception:  # noqa: BLE001
            project = {}
    if (getattr(card, "contributor_id", "") or "") != caller \
            and project.get("owner_id") != caller:
        raise HTTPException(403, detail={"ok": False, "reason": "no_permission",
                                         "message": "仅卡片贡献人或项目负责人可转为公开卡"})
    if getattr(card, "status", "published") != "published":
        raise HTTPException(400, detail={"ok": False, "reason": "not_published",
                                         "message": "卡片尚未发布，暂不能转为公开卡"})
    if bool(getattr(card, "disputed", False)):
        raise HTTPException(400, detail={"ok": False, "reason": "disputed",
                                         "message": "争议卡片需先完成裁决，再转为公开卡"})

    fp = _content_fp(card.question, card.solution)
    for existing in store.list_cards(limit=50000, library="shared"):
        if getattr(existing, "status", "published") != "published":
            continue
        if getattr(existing, "visibility", "public") != "public":
            continue
        if _content_fp(existing.question, existing.solution) == fp:
            return {"ok": True, "card_id": existing.card_id, "library": "shared",
                    "visibility": "public", "existing": True,
                    "message": "公开库已存在相同内容，无需重复发布"}

    prior = float(card.posterior_mean or card.confidence or 0.4)
    alpha0 = float(card.alpha or 0) or prior * 4
    beta0 = float(card.beta or 0) or (1 - prior) * 4
    source_name = (card.source_name or "").strip()
    if not source_name or source_name.startswith("mock"):
        source_name = project.get("name") or ("个人经验" if library == "personal" else "")
    new_id = store.add_card(
        question=card.question,
        solution=card.solution,
        key_points=list(card.key_points or []),
        source_url=card.source_url or "",
        source_name=source_name,
        source_type="promoted",
        contributor_id=card.contributor_id or caller,
        contributed_date=card.contributed_date or datetime.now().strftime("%Y-%m-%d"),
        origin_report_id=card.origin_report_id or "",
        assets=list(card.assets or []),
        tags=list(card.tags or []),
        problem_cluster_id=card.problem_cluster_id or "",
        solution_cluster_id=card.solution_cluster_id or "",
        status="published",
        library="shared",
        project_id="",
        domain=card.domain or "it",
        category=card.category or "其他",
        classification=card.classification or "L1",
        authority_level=card.authority_level or "L3",
        confidence=prior,
        posterior_mean=prior,
        posterior_var=float(card.posterior_var or 0),
        alpha=alpha0,
        beta=beta0,
        visibility="public",
        disputed=False,
        corroboration_factor=float(card.corroboration_factor or 1.0),
        propagate_zone=card.propagate_zone or "",
        decision_chain=card.decision_chain or "[]",
    )
    try:
        from embedding import get_embedder

        emb = get_embedder()
        if getattr(emb, "is_available", False):
            vec = emb.embed_one(card.question + "\n" + card.solution)
            if vec:
                store.embedding_set(
                    new_id, vec, library="shared",
                    domain=card.domain or "it", category=card.category or "其他",
                )
    except Exception:  # noqa: BLE001
        pass
    try:
        from mcp_tools.q_normalize import clean_question
        from question_norm_store import get_question_norm_store

        cleaned = clean_question(card.question)
        get_question_norm_store().upsert(
            new_id, card.question, cleaned, cleaned, [], 0.0, "fallback", "rule")
    except Exception:  # noqa: BLE001
        pass
    try:
        from gap_service import close_gaps_for_card

        close_gaps_for_card(store.get_card(new_id))
    except Exception:  # noqa: BLE001
        pass
    try:
        from web.project_pack_service import _audit

        _audit(project_id, "card_promote", caller,
               before={"card_id": card_id}, after={"card_id": new_id},
               detail="个人经验卡转为公开卡" if library == "personal"
               else "项目经验卡转为公开卡")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "card_id": new_id, "source_card_id": card_id,
            "library": "shared", "visibility": "public", "existing": False,
            "message": "已转为公开卡，公开知识库可检索"}


@router.post("/api/cards/{card_id}/dispute-resolution")
def resolve_dispute(card_id: str, body: DisputeResolveIn):
    """处理争议卡片：核实有效则解除争议，确认失效则移出知识库。

    权限：个人卡本人、项目卡负责人或贡献人、共享卡贡献人。
    两种处理都会写决策链与质量事件，项目卡同时写项目审计，便于回溯。
    """
    caller = (deps.get_caller_id() or "").strip()
    if not caller:
        raise HTTPException(401, detail={"ok": False, "reason": "not_logged_in",
                                         "message": "请先登录"})
    action = (body.action or "").strip().lower()
    if action not in ("keep", "withdraw"):
        raise HTTPException(400, detail={"ok": False, "reason": "invalid_action",
                                         "message": "处理方式仅支持 keep 或 withdraw"})
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    library = store.card_library(card_id)
    _ensure_visible(card, library)
    if not bool(getattr(card, "disputed", False)):
        raise HTTPException(400, detail={"ok": False, "reason": "not_disputed",
                                         "message": "该卡片当前没有争议标记"})
    if not _can_resolve_dispute(card, library, caller):
        raise HTTPException(403, detail={"ok": False, "reason": "no_permission",
                                         "message": "仅卡片贡献人或项目负责人可处理争议"})

    decision = "核实有效，解除争议" if action == "keep" else "确认失效，移出知识库"
    chain = _parse_chain(card.decision_chain)
    chain.append({
        "stage": "dispute_resolution",
        "decision": decision,
        "detail": (body.note or "").strip() or "由争议待裁决队列处理",
        "actor": caller,
        "at": datetime.now().isoformat(timespec="seconds"),
    })
    fields = {
        "disputed": 0,
        "decision_chain": json.dumps(chain, ensure_ascii=False),
        "updated_at": time.time(),
    }
    if action == "withdraw":
        fields["status"] = "withdrawn"
    store.update_card_fields(card_id, fields, library=library)
    store.record_feedback_event(
        card_id,
        "dispute_kept" if action == "keep" else "dispute_withdrawn",
        scene="dispute_resolution", user_id=caller,
    )
    project_id = (getattr(card, "project_id", "") or "").strip()
    if project_id:
        try:
            from web.project_pack_service import _audit

            _audit(project_id, "dispute_resolve", caller,
                   before={"card_id": card_id, "disputed": True},
                   after={"card_id": card_id, "action": action},
                   detail=decision)
        except Exception:  # noqa: BLE001
            pass
    updated = store.get_card(card_id)
    return {
        "ok": True,
        "card_id": card_id,
        "action": action,
        "status": getattr(updated, "status", ""),
        "disputed": bool(getattr(updated, "disputed", False)),
        "message": "已核实有效，解除争议" if action == "keep" else "已确认失效，卡片已移出知识库",
    }


@router.post("/api/cards/{card_id}/review")
def review_card(card_id: str, body: CardReviewIn):
    """时效治理：确认经验仍有效，或标记待更新。

    权限与争议处理一致：个人卡本人、项目卡负责人或贡献人、共享卡贡献人。
    复核通过会清除「待复核」标签并刷新复核时间，便于判断知识是否过时。
    """
    caller = (deps.get_caller_id() or "").strip()
    if not caller:
        raise HTTPException(401, detail={"ok": False, "reason": "not_logged_in",
                                         "message": "请先登录"})
    action = (body.action or "confirm").strip().lower()
    if action not in ("confirm", "needs_update"):
        raise HTTPException(400, detail={"ok": False, "reason": "invalid_action",
                                         "message": "复核方式仅支持 confirm 或 needs_update"})
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    library = store.card_library(card_id)
    _ensure_visible(card, library)
    if not _can_resolve_dispute(card, library, caller):
        raise HTTPException(403, detail={"ok": False, "reason": "no_permission",
                                         "message": "仅卡片贡献人或项目负责人可复核"})

    tags = [str(t) for t in (card.tags or []) if str(t) and str(t) != "待复核"]
    now = time.time()
    if action == "needs_update":
        tags.append("待复核")
    decision = "复核通过，确认仍然有效" if action == "confirm" else "标记待更新"
    chain = _parse_chain(card.decision_chain)
    chain.append({
        "stage": "card_review",
        "decision": decision,
        "detail": (body.note or "").strip() or "由卡片详情页发起复核",
        "actor": caller,
        "at": datetime.now().isoformat(timespec="seconds"),
    })
    fields = {
        "tags": json.dumps(tags, ensure_ascii=False),
        "decision_chain": json.dumps(chain, ensure_ascii=False),
        "updated_at": now,
    }
    if action == "confirm":
        fields["last_verified_at"] = now
    store.update_card_fields(card_id, fields, library=library)
    store.record_feedback_event(
        card_id, "review_confirmed" if action == "confirm" else "review_needs_update",
        scene="card_review", user_id=caller,
    )
    project_id = (getattr(card, "project_id", "") or "").strip()
    if project_id:
        try:
            from web.project_pack_service import _audit

            _audit(project_id, "card_review", caller,
                   before={"card_id": card_id, "tags": list(card.tags or [])},
                   after={"card_id": card_id, "action": action},
                   detail=decision)
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "card_id": card_id,
        "action": action,
        "needs_review": action != "confirm",
        "message": "已标记复核通过" if action == "confirm" else "已标记待更新",
    }


@router.get("/api/cards/{card_id}")
def card_detail(card_id: str):
    """卡片完整详情（不截断 solution，含 assets / decision_chain / 贝叶斯参数）。"""
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    library = store.card_library(card_id)
    _ensure_visible(card, library)
    base = dict(mcp_search.get_card_detail(card_id) or {})
    from mcp_tools.confidence import freshness_factor

    qn = {}
    try:
        from question_norm_store import get_question_norm_store
        qn = get_question_norm_store().get(card_id) or {}
    except Exception:
        qn = {}
    base.update(
        {
            "assets": list(card.assets or []),
            "decision_chain": _parse_chain(card.decision_chain),
            "alpha": card.alpha,
            "beta": card.beta,
            "propagate_zone": card.propagate_zone,
            "library": store.card_library(card_id),
            "freshness": freshness_factor(
                getattr(card, "contributed_date", None) or getattr(card, "created_at", None)),
            # 贡献关系：详情抽屉判断「这是你在某日报贡献的经验」
            "contributor_id": card.contributor_id,
            "origin_report_id": card.origin_report_id,
            "project_id": getattr(card, "project_id", "") or "",
            # 争议处理入口：仅贡献人 / 项目负责人可操作
            "can_resolve_dispute": _can_resolve_dispute(
                card, library, (deps.get_caller_id() or "").strip()),
            # 转公开入口：个人卡本人 / 项目卡贡献人或负责人；已在公开库时前端显示只读状态
            "can_promote": _can_promote(
                card, library, (deps.get_caller_id() or "").strip()),
            "public_copy_exists": (
                _public_copy_exists(store, card)
                if library in ("personal", "team") else False
            ),
            # 时效治理：待复核标记与复核入口
            "needs_review": "待复核" in list(card.tags or []),
            "can_review": _can_resolve_dispute(
                card, library, (deps.get_caller_id() or "").strip()),
            # Q 规范化三态：原始 / 规范 / 状态（前端优先展示 question_norm，可切原文对照）
            "question_raw": qn.get("question_raw") or card.question,
            "question_norm": qn.get("question_norm") or card.question,
            "qnorm_status": qn.get("status", ""),
        }
    )
    return base


@router.get("/api/cards/{card_id}/alternatives")
def alternatives(card_id: str):
    """同题多解：同一 problem_cluster_id 下的其它卡片。"""
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    _ensure_visible(card, store.card_library(card_id))
    cid = (card.problem_cluster_id or "").strip()
    if not cid:
        return {"cluster_id": "", "alternatives": []}
    max_rank = deps.class_rank(deps.get_user_max_classification())
    caller = (deps.get_caller_id() or "").strip()
    base_fp = _content_fp(card.question, card.solution)
    alts = []
    seen = {card_id}
    # 冲突对可能分布在个人库与共享库，逐库查询后合并去重
    for library in ("personal", "shared", "team"):
        for c in store.get_cluster_cards(cid, library=library):
            if c.card_id in seen:
                continue
            if _content_fp(c.question, c.solution) == base_fp:
                continue  # 同内容副本（如项目卡转公开卡）不作为“不同解法”展示
            if getattr(c, "status", "published") != "published":
                continue  # 已失效 / 撤回的卡片不再进入同题多解
            if deps.class_rank(getattr(c, "classification", None)) > max_rank:
                continue  # 同题多解也按密级裁剪
            if not _project_allows(c):
                continue  # 项目卡仅成员可见
            if store.card_library(c.card_id) == "personal":
                owner = (getattr(c, "contributor_id", "") or "").strip()
                if caller and owner and owner != caller:
                    continue  # 个人库同题卡仅本人可见
            seen.add(c.card_id)
            alts.append(
                {
                    "card_id": c.card_id,
                    "question": c.question,
                    "confidence": c.posterior_mean,
                    "disputed": bool(c.disputed),
                    "authority_level": c.authority_level,
                    "classification": c.classification,
                    "solution": (c.solution or "")[:240],
                }
            )
    alts.sort(key=lambda a: float(a.get("confidence") or 0), reverse=True)
    return {"cluster_id": cid, "alternatives": alts}


@router.get("/api/cards/{card_id}/trace")
def trace(card_id: str):
    """审核决策链溯源 + 质量信号下钻（“为什么是这个分数”）。"""
    store = deps.get_store_dep()
    card = store.get_card(card_id)
    if card is None:
        _not_found(card_id)
    _ensure_visible(card, store.card_library(card_id))
    return {
        "card_id": card_id,
        "decision_chain": _parse_chain(card.decision_chain),
        "quality": {
            "confidence": card.posterior_mean,
            "posterior_var": card.posterior_var,
            "alpha": card.alpha,
            "beta": card.beta,
            "corroboration_factor": card.corroboration_factor,
            "disputed": bool(card.disputed),
            "authority_level": card.authority_level,
            "propagate_zone": card.propagate_zone,
            "verify_count": card.verify_count,
            "solved": card.solved,
            "unsolved": card.unsolved,
            "last_verified_at": card.last_verified_at,
        },
    }
