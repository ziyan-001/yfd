# -*- coding: utf-8 -*-
"""项目详情与知识资产包 REST 端点。

权限口径：成员校验全部在 web.project_pack_service 内完成，非成员统一 404，
不通过前端隐藏实现。资产包接口与项目详情共用同一套 require_member。
"""
from __future__ import annotations

import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from web import deps
from web import project_pack_service as svc

router = APIRouter()

_NOT_FOUND = {"project_not_found", "pack_not_found", "section_not_found", "item_not_found"}
_FORBIDDEN = {"owner_only"}


class GenerateIn(BaseModel):
    sections: Optional[list[str]] = None
    use_llm: bool = False


class SectionIn(BaseModel):
    body: Optional[str] = None
    items: Optional[list[dict]] = None
    title: Optional[str] = None


class VisibilityIn(BaseModel):
    visibility: str = "project"
    confirm: bool = False


def _caller() -> str:
    return (deps.get_caller_id() or "").strip()


def _require_login() -> str:
    uid = _caller()
    if not uid:
        raise HTTPException(401, detail={"ok": False, "error": "not_logged_in",
                                         "message": "请先登录"})
    return uid


def _raise(e: svc.PackError):
    if e.code in _NOT_FOUND:
        code = 404
    elif e.code in _FORBIDDEN:
        code = 403
    else:
        code = 400
    raise HTTPException(code, detail={"ok": False, "error": e.code,
                                      "message": e.message, **(e.detail or {})})


def _ts(v) -> str:
    """epoch → 本地 ISO 日期时间；已是字符串则原样返回。"""
    if v is None or v == "":
        return ""
    if isinstance(v, (int, float)):
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(v)))
        except Exception:
            return ""
    return str(v)


# ------------------------------------------------------------- 项目详情
@router.get("/api/projects/{project_id}")
def api_project_detail(project_id: str):
    """项目详情：基本信息、成员、经验卡数量、资产包状态。"""
    uid = _require_login()
    try:
        project = svc.require_member(project_id, uid)
        members = svc.collect_sources(project_id)["members"]
        from storage import get_store

        cards = get_store().list_cards_by_project(project_id, library="team", limit=500)
        visible = [c for c in cards
                   if svc._rank(getattr(c, "classification", None)) <= svc._max_rank()]
        latest_ts = max([getattr(c, "updated_at", 0) or 0 for c in visible] or [0])
        pack = svc.pack_status(project_id, uid)
        pending_access = 0
        if (project.get("owner_id") or "") == uid:
            from project_store import get_project_store

            pending_access = len(
                get_project_store().list_access_requests(project_id, "pending"))
    except svc.PackError as e:
        _raise(e)
    return {
        "ok": True,
        "project": {
            "project_id": project.get("project_id"),
            "name": project.get("name"),
            "domain": project.get("domain"),
            "role": project.get("role"),
            "status": project.get("status"),
            "start_date": project.get("start_date"),
            "end_date": project.get("end_date"),
            "owner_id": project.get("owner_id"),
            "owner_name": svc._user_name(project.get("owner_id") or ""),
            "description": project.get("description") or "",
            "sensitivity_notes": project.get("sensitivity_notes") or "",
            "viewer_role": project.get("viewer_role"),
        },
        "members": members,
        "card_count": len(visible),
        "last_card_update": _ts(latest_ts) if latest_ts else "",
        "pending_access_count": pending_access,
        "pack": pack,
    }


@router.get("/api/projects/{project_id}/cards")
def api_project_cards(
    project_id: str,
    q: str = Query("", description="标题/正文关键词"),
    topic: Optional[str] = Query(None, description="话题/标签过滤"),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    min_confidence: Optional[float] = Query(None, ge=0, le=1),
    library: str = Query("team", pattern="^(team|shared|all)$"),
):
    """项目经验卡列表：复用团队卡数据，按主题 / 时间 / 置信度筛选。"""
    uid = _require_login()
    try:
        svc.require_member(project_id, uid)
    except svc.PackError as e:
        _raise(e)
    from storage import get_store

    store = get_store()
    cards = store.list_cards_by_project(
        project_id, library=None if library == "all" else library, limit=500
    )
    kw = (q or "").strip().lower()
    out = []
    for c in cards:
        if getattr(c, "status", "published") != "published":
            continue
        if svc._rank(getattr(c, "classification", None)) > svc._max_rank():
            continue
        if min_confidence is not None and float(getattr(c, "posterior_mean", 0) or 0) < min_confidence:
            continue
        tags = list(getattr(c, "tags", None) or [])
        if topic and not any(topic.lower() == str(t).lower() for t in tags):
            continue
        blob = " ".join([getattr(c, "question", "") or "", getattr(c, "solution", "") or "",
                         " ".join(tags)]).lower()
        if kw and kw not in blob:
            continue
        d = getattr(c, "contributed_date", "") or _ts(getattr(c, "created_at", 0))
        if date_from and d[:10] < date_from:
            continue
        if date_to and d[:10] > date_to:
            continue
        out.append({
            "card_id": c.card_id,
            "question": c.question,
            "solution": (c.solution or "")[:400],
            "key_points": list(c.key_points or []),
            "tags": tags,
            "confidence": c.posterior_mean,
            "classification": c.classification,
            "authority_level": c.authority_level,
            "status": c.status,
            "disputed": bool(c.disputed),
            "verify_count": c.verify_count,
            "contributor_id": c.contributor_id,
            "contributor_name": svc._user_name(c.contributor_id or ""),
            "contributed_date": d,
            "source_name": c.source_name or "",
            "source_url": c.source_url or "",
            "origin_report_id": c.origin_report_id or "",
        })
    out.sort(key=lambda x: (x.get("contributed_date") or "", x.get("confidence") or 0),
             reverse=True)
    topics = sorted({t for c in out for t in (c.get("tags") or [])})
    return {"ok": True, "project_id": project_id, "items": out,
            "count": len(out), "topics": topics}


# ------------------------------------------------------------- 资产包
@router.get("/api/projects/{project_id}/pack")
def api_pack_get(
    project_id: str,
    pack_id: Optional[str] = Query(None),
    version: Optional[int] = Query(None),
):
    uid = _require_login()
    try:
        return svc.get_pack(project_id, uid, pack_id=pack_id, version=version)
    except svc.PackError as e:
        _raise(e)


@router.get("/api/projects/{project_id}/pack/status")
def api_pack_status(project_id: str):
    uid = _require_login()
    try:
        return svc.pack_status(project_id, uid)
    except svc.PackError as e:
        _raise(e)


@router.get("/api/projects/{project_id}/pack/versions")
def api_pack_versions(project_id: str):
    uid = _require_login()
    try:
        return svc.list_versions(project_id, uid)
    except svc.PackError as e:
        _raise(e)


@router.post("/api/projects/{project_id}/pack/generate")
def api_pack_generate(project_id: str, body: Optional[GenerateIn] = None):
    uid = _require_login()
    try:
        return svc.generate_pack(
            project_id, uid,
            section_types=(body.sections if body else None),
            use_llm=bool(body and body.use_llm),
            reason="manual",
        )
    except svc.PackError as e:
        _raise(e)


@router.post("/api/projects/{project_id}/pack/refresh")
def api_pack_refresh(project_id: str, pack_id: Optional[str] = Query(None),
                     use_llm: bool = Query(False)):
    uid = _require_login()
    try:
        return svc.refresh_pack(project_id, uid, pack_id=pack_id, use_llm=use_llm)
    except svc.PackError as e:
        _raise(e)


@router.put("/api/projects/{project_id}/pack/{pack_id}/sections/{section_type}")
def api_pack_edit_section(project_id: str, pack_id: str, section_type: str, body: SectionIn):
    uid = _require_login()
    try:
        return svc.update_section(
            project_id, pack_id, section_type, uid,
            body=body.body, items=body.items, title=body.title,
        )
    except svc.PackError as e:
        _raise(e)


@router.delete("/api/projects/{project_id}/pack/{pack_id}/sections/{section_type}/items/{item_id}")
def api_pack_delete_item(project_id: str, pack_id: str, section_type: str, item_id: str):
    uid = _require_login()
    try:
        return svc.delete_item(project_id, pack_id, section_type, item_id, uid)
    except svc.PackError as e:
        _raise(e)


@router.post("/api/projects/{project_id}/pack/{pack_id}/publish")
def api_pack_publish(project_id: str, pack_id: str):
    uid = _require_login()
    try:
        return svc.publish_pack(project_id, pack_id, uid)
    except svc.PackError as e:
        _raise(e)


@router.post("/api/projects/{project_id}/pack/{pack_id}/withdraw")
def api_pack_withdraw(project_id: str, pack_id: str):
    uid = _require_login()
    try:
        return svc.withdraw_pack(project_id, pack_id, uid)
    except svc.PackError as e:
        _raise(e)


@router.put("/api/projects/{project_id}/pack/visibility")
def api_pack_visibility(project_id: str, body: VisibilityIn):
    uid = _require_login()
    try:
        return svc.update_visibility(project_id, uid, body.visibility, body.confirm)
    except svc.PackError as e:
        _raise(e)


@router.get("/api/projects/{project_id}/pack/diff")
def api_pack_diff(
    project_id: str,
    from_version: Optional[int] = Query(None),
    to_version: Optional[int] = Query(None),
):
    uid = _require_login()
    try:
        return svc.diff_packs(project_id, uid, from_version=from_version, to_version=to_version)
    except svc.PackError as e:
        _raise(e)


@router.get("/api/projects/{project_id}/pack/export")
def api_pack_export(
    project_id: str,
    pack_id: str = Query(...),
    format: str = Query("markdown"),
):
    uid = _require_login()
    try:
        return svc.export_markdown(project_id, pack_id, uid, fmt=format)
    except svc.PackError as e:
        _raise(e)


@router.get("/api/project-pack/auto-status")
def api_pack_auto_status():
    """资产包自动生成状态（设置页 / 项目页展示）。"""
    from web import project_pack_scheduler

    return project_pack_scheduler.status()


@router.get("/api/projects/{project_id}/pack/audit")
def api_pack_audit(project_id: str, limit: int = Query(100, ge=1, le=500)):
    uid = _require_login()
    try:
        return svc.list_audit(project_id, uid, limit=limit)
    except svc.PackError as e:
        _raise(e)
