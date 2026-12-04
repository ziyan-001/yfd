# -*- coding: utf-8 -*-
"""经历回顾 / 信任报告 REST 端点。

GET /api/experience/review   个人经历聚合（统计 / 项目 / 进展 / 决策 / 阻塞 / 贡献卡）
GET /api/experience/trust    经历信任报告（证据覆盖 / 敏感占比 / 卡片分层 / 反馈）

聚合逻辑全部复用 mcp_tools.experience_review，本层只做参数归一（period 英文键 →
中文时间词）与 caller 兜底，不重复实现业务规则。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from mcp_tools.experience_review import experience_review, resolve_period
from web import deps

router = APIRouter()


class MemberIn(BaseModel):
    user_id: str
    role: str = "member"


class ProjectCreateIn(BaseModel):
    name: str
    domain: str = "it"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    description: str = ""
    sensitivity_notes: str = ""


class AccessRequestIn(BaseModel):
    reason: str = ""


class AccessDecisionIn(BaseModel):
    action: str
    note: str = ""

# 前端 period 枚举 → resolve_period 可识别的中文时间词
_PERIOD_TEXT = {
    "today": "今天",
    "yesterday": "昨天",
    "week": "本周",
    "last_week": "上周",
    "month": "本月",
    "last_month": "上个月",
    "near7": "近7天",
    "quarter": "本季度",
    "last_quarter": "上季度",
}


def _resolve_uid(user_id: Optional[str]) -> str:
    raw = (user_id or "").strip()
    caller = (deps.get_caller_id() or "").strip()
    if raw and caller and raw != caller:
        raise HTTPException(
            403,
            detail={"ok": False, "reason": "forbidden_user",
                    "message": "仅可查看本人的经历记录"},
        )
    uid = raw or caller
    if not uid:
        raise HTTPException(
            400,
            detail={"ok": False, "reason": "caller_not_configured",
                    "message": "未配置个人标识（工号），请先在设置中填写 caller_id"},
        )
    return uid


@router.get("/api/projects")
def api_projects(
    scope: str = Query("me", description="me=我参与的 / owned=我负责的 / all=全部"),
    domain: Optional[str] = Query(None),
):
    """项目列表：对话页项目选择器 / 项目视图共用。"""
    from project_store import get_project_store

    from web.project_pack_service import _user_name

    ps = get_project_store()
    scope = (scope or "me").lower()
    caller = (deps.get_caller_id() or "").strip()
    uid = _resolve_uid(None) if scope in ("me", "owned") else caller
    if scope == "all":
        items = ps.list_projects(domain=domain, limit=200)
    elif scope == "owned":
        items = ps.list_owned_projects(uid)
    else:
        items = ps.list_projects_for_user(uid)
    out = []
    for p in items:
        pid = p.get("project_id")
        member = bool(caller and ps.is_member(pid, caller))
        out.append({
            "project_id": pid,
            "name": p.get("name"),
            "owner_id": p.get("owner_id"),
            "owner_name": _user_name(p.get("owner_id") or ""),
            "domain": p.get("domain"),
            "role": p.get("role"),
            "start_date": p.get("start_date"),
            "end_date": p.get("end_date"),
            "status": p.get("status"),
            "is_owner": bool(caller and p.get("owner_id") == caller),
            "is_member": member,
            "request_pending": bool(
                caller and not member
                and ps.has_pending_access_request(pid, caller)
            ),
        })
    return {"ok": True, "scope": scope, "items": out, "count": len(out)}


@router.post("/api/projects")
def api_create_project(body: ProjectCreateIn):
    """新建项目：登录用户成为负责人并自动登记为成员。"""
    from project_store import get_project_store

    uid = _resolve_uid(None)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, detail={"ok": False, "reason": "name_required",
                                         "message": "请填写项目名称"})
    if len(name) > 80:
        raise HTTPException(400, detail={"ok": False, "reason": "name_too_long",
                                         "message": "项目名称不能超过 80 个字符"})
    domain = (body.domain or "it").strip().lower()
    if domain not in ("it", "investment"):
        raise HTTPException(400, detail={"ok": False, "reason": "bad_domain",
                                         "message": "领域仅支持信息技术或投资研究"})
    start = (body.start_date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    end = (body.end_date or "").strip() or None
    for label, value in (("开始日期", start), ("结束日期", end)):
        if not value:
            continue
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, detail={"ok": False, "reason": "bad_date",
                                             "message": f"{label}格式应为 YYYY-MM-DD"})
    if end and end < start:
        raise HTTPException(400, detail={"ok": False, "reason": "bad_date_range",
                                         "message": "结束日期不能早于开始日期"})

    ps = get_project_store()
    existing = ps.get_by_name(name, domain)
    if existing:
        raise HTTPException(409, detail={"ok": False, "reason": "project_exists",
                                         "message": "同名项目已存在，请换一个名称",
                                         "project_id": existing.get("project_id")})
    project_id, created = ps.create(
        name=name, domain=domain, start_date=start, end_date=end,
        owner_id=uid, role="负责人", description=(body.description or "").strip(),
        sensitivity_notes=(body.sensitivity_notes or "").strip(), source="manual",
    )
    try:
        from project_pack_store import get_project_pack_store

        get_project_pack_store().add_review(
            project_id, "create", actor=uid, detail="创建项目")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "project_id": project_id, "created": created,
            "message": "项目已创建"}


@router.post("/api/projects/{project_id}/access-requests")
def api_request_project_access(project_id: str, body: AccessRequestIn):
    """非成员申请项目权限；负责人收到站内消息。"""
    from notification_store import notify
    from project_store import get_project_store
    from web.project_pack_service import _user_name

    uid = _resolve_uid(None)
    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found",
                                         "message": "项目不存在"})
    if ps.is_member(project_id, uid):
        raise HTTPException(400, detail={"ok": False, "reason": "already_member",
                                         "message": "你已经是项目成员"})
    req = ps.create_access_request(project_id, uid, reason=body.reason)
    if req.get("created"):
        owner = (project.get("owner_id") or "").strip()
        if owner:
            reason = (body.reason or "").strip() or "未填写申请理由"
            notify(owner, "project_access",
                   f"权限申请：{_user_name(uid)} 申请加入 {project.get('name') or project_id}",
                   reason,
                   {"kind": "project_access", "project_id": project_id,
                    "request_id": req.get("request_id"), "status": "pending"})
        try:
            from project_pack_store import get_project_pack_store

            get_project_pack_store().add_review(
                project_id, "access_request", actor=uid,
                after={"request_id": req.get("request_id")},
                detail="申请加入项目",
            )
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, **req,
            "message": "申请已提交，等待负责人审核" if req.get("created")
            else "已有待审核申请，请等待负责人处理"}


@router.get("/api/projects/{project_id}/access-requests")
def api_project_access_requests(project_id: str,
                                status: str = Query("pending")):
    """负责人查看项目权限申请。"""
    from project_store import get_project_store
    from web.project_pack_service import _user_name

    uid = _resolve_uid(None)
    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    if (project.get("owner_id") or "") != uid:
        raise HTTPException(403, detail={"ok": False, "reason": "owner_only",
                                         "message": "仅项目负责人可查看权限申请"})
    items = ps.list_access_requests(project_id, status=(status or "pending"))
    for it in items:
        it["user_name"] = _user_name(it.get("user_id") or "")
    return {"ok": True, "project_id": project_id, "items": items,
            "count": len(items)}


@router.post("/api/projects/{project_id}/access-requests/{request_id}")
def api_decide_project_access(project_id: str, request_id: str,
                              body: AccessDecisionIn):
    """负责人审批权限申请：通过后自动加入项目。"""
    from notification_store import notify
    from project_store import get_project_store
    from web.project_pack_service import _user_name, mark_dirty

    uid = _resolve_uid(None)
    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    if (project.get("owner_id") or "") != uid:
        raise HTTPException(403, detail={"ok": False, "reason": "owner_only",
                                         "message": "仅项目负责人可审批权限申请"})
    req = ps.get_access_request(request_id)
    if not req or req.get("project_id") != project_id:
        raise HTTPException(404, detail={"ok": False, "reason": "request_not_found",
                                         "message": "权限申请不存在"})
    action = (body.action or "").strip().lower()
    if action not in ("approve", "reject"):
        raise HTTPException(400, detail={"ok": False, "reason": "bad_action",
                                         "message": "审批动作仅支持 approve 或 reject"})
    status = "approved" if action == "approve" else "rejected"
    updated = ps.decide_access_request(request_id, status, actor=uid,
                                       note=body.note)
    if not updated:
        raise HTTPException(409, detail={"ok": False, "reason": "already_decided",
                                         "message": "该申请已处理，请刷新"})
    name = project.get("name") or project_id
    if status == "approved":
        notify(req.get("user_id") or "", "project_access",
               f"项目权限已通过：{name}",
               "你已加入项目，可以查看项目经验卡与知识资产包。",
               {"kind": "project_access", "project_id": project_id,
                "status": "approved"})
        try:
            from project_pack_store import get_project_pack_store

            get_project_pack_store().add_review(
                project_id, "member_add", actor=uid,
                after={"user_id": req.get("user_id")},
                detail=f"通过权限申请，加入项目（申请人 {_user_name(req.get('user_id') or '')}）",
            )
            mark_dirty(project_id, "member", req.get("user_id") or "")
        except Exception:  # noqa: BLE001
            pass
    else:
        notify(req.get("user_id") or "", "project_access",
               f"项目权限未通过：{name}",
               (body.note or "").strip() or "负责人暂未通过你的加入申请。",
               {"kind": "project_access", "project_id": project_id,
                "status": "rejected"})
        try:
            from project_pack_store import get_project_pack_store

            get_project_pack_store().add_review(
                project_id, "access_reject", actor=uid,
                after={"user_id": req.get("user_id")},
                detail="拒绝项目权限申请",
            )
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "request_id": request_id, "status": status,
            "user_id": req.get("user_id"),
            "project_id": project_id,
            "message": "已通过权限申请" if status == "approved" else "已拒绝权限申请"}


@router.get("/api/project-access-requests")
def api_my_project_access_requests(status: str = Query("pending")):
    """负责人视角的全局权限申请列表（概览待处理用）。"""
    from project_store import get_project_store
    from web.project_pack_service import _user_name

    uid = _resolve_uid(None)
    ps = get_project_store()
    items = ps.list_owned_pending_access(uid, status=(status or "pending"))
    for it in items:
        it["user_name"] = _user_name(it.get("user_id") or "")
    return {"ok": True, "items": items, "count": len(items)}


@router.get("/api/projects/{project_id}/members")
def api_project_members(project_id: str):
    """项目成员列表。"""
    from project_store import get_project_store

    ps = get_project_store()
    if not ps.get(project_id):
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    return {"ok": True, "project_id": project_id,
            "members": ps.list_members(project_id)}


@router.post("/api/projects/{project_id}/members")
def api_add_project_member(project_id: str, body: MemberIn):
    """添加项目成员（仅负责人）。"""
    from project_store import get_project_store

    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    uid = _resolve_uid(None)
    if not ps.is_member(project_id, uid):
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    if project.get("owner_id") != uid:
        raise HTTPException(403, detail={"ok": False, "reason": "owner_only"})
    user_id = (body.user_id or "").strip()
    if not user_id:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_user_id"})
    created = ps.add_member(project_id, user_id, role=body.role or "member")
    try:
        from project_pack_store import get_project_pack_store
        from web.project_pack_service import mark_dirty

        get_project_pack_store().add_review(
            project_id, "member_add", actor=uid,
            after={"user_id": user_id, "role": body.role or "member"},
            detail="添加项目成员",
        )
        mark_dirty(project_id, "member", user_id)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "project_id": project_id, "user_id": user_id,
            "created": created, "members": ps.list_members(project_id)}


@router.delete("/api/projects/{project_id}/members/{user_id}")
def api_remove_project_member(project_id: str, user_id: str):
    """移除项目成员（仅负责人；负责人不可移除）。"""
    from project_store import get_project_store

    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    uid = _resolve_uid(None)
    if not ps.is_member(project_id, uid):
        raise HTTPException(404, detail={"ok": False, "reason": "project_not_found"})
    if project.get("owner_id") != uid:
        raise HTTPException(403, detail={"ok": False, "reason": "owner_only"})
    if user_id == project.get("owner_id"):
        raise HTTPException(400, detail={"ok": False, "reason": "cannot_remove_owner"})
    removed = ps.remove_member(project_id, user_id)
    try:
        from project_pack_store import get_project_pack_store
        from web.project_pack_service import mark_dirty

        get_project_pack_store().add_review(
            project_id, "member_remove", actor=uid, before={"user_id": user_id},
            detail="移除项目成员，访问权立即失效",
        )
        mark_dirty(project_id, "member", user_id)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "project_id": project_id, "user_id": user_id,
            "removed": removed, "members": ps.list_members(project_id)}


@router.get("/api/experience/review")
def api_experience_review(
    user_id: Optional[str] = Query(None, description="用户标识；缺省取设置中的 caller_id"),
    period: Optional[str] = Query(None, description="today/week/last_week/month/last_month/near7/quarter"),
    date_from: Optional[str] = Query(None, description="起始日期 YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="结束日期 YYYY-MM-DD"),
    project_id: Optional[str] = Query(None),
    query: str = Query("", description="窗口内 BM25 收窄"),
    include_cards: bool = Query(True),
    card_limit: int = Query(10, ge=0, le=100),
):
    uid = _resolve_uid(user_id)
    label = None
    if period:
        text = _PERIOD_TEXT.get(period, period)
        info = resolve_period(text) or {}
        date_from = info.get("date_from") or date_from
        date_to = info.get("date_to") or date_to
        label = info.get("label")
    review = experience_review(
        uid,
        date_from=date_from,
        date_to=date_to,
        project_id=project_id,
        query=query,
        include_cards=include_cards,
        card_limit=card_limit,
        period_label=label,
    )
    return {"ok": True, **review}


@router.get("/api/experience/trust")
def api_experience_trust(
    user_id: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    from mcp_tools.experience_summary import experience_trust_report

    uid = _resolve_uid(user_id)
    report = experience_trust_report(user_id=uid, limit=limit)
    return {"ok": True, "user_id": uid, **report}
