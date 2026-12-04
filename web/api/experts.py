# -*- coding: utf-8 -*-
"""专家地图 REST 端点（薄层）。

复用 mcp_tools.expert_map 的纯函数；本层只做调用方身份注入、参数校验与
求助收件箱的姓名补全。隐私过滤（可见范围 / 匿名 / 字段开关）全部在后端生效。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from mcp_tools import expert_map
from web import deps

router = APIRouter()


# ------------------------------------------------------------- 请求模型
class ExpertUpdateIn(BaseModel):
    headline: Optional[str] = None
    narrative: Optional[str] = None
    tools: Optional[list[str]] = None
    scenarios: Optional[list[str]] = None
    help_types: Optional[list[str]] = None
    representative_cases: Optional[list[dict]] = None
    project_experiences: Optional[list[dict]] = None
    display: Optional[dict] = None
    topics: Optional[list[dict]] = None
    topic_visibility: Optional[dict] = None
    visibility: Optional[str] = None
    anonymous: Optional[bool] = None
    accept_requests: Optional[bool] = None
    contact_preference: Optional[str] = None
    profile_status: Optional[str] = None


class RequestIn(BaseModel):
    to_user: str
    question: str
    anonymous: bool = False


class RespondIn(BaseModel):
    action: str  # accept / reject / done


def _caller() -> str:
    return (deps.get_caller_id() or "").strip()


def _require_caller() -> str:
    uid = _caller()
    if not uid:
        raise HTTPException(401, detail={"ok": False, "error": "not_logged_in",
                                         "message": "请先登录"})
    return uid


def _with_names(req: dict, direction: str) -> dict:
    """求助记录补全姓名：匿名求助对专家隐藏求助人身份。"""
    from user_profile_store import get_user_profile_store

    store = get_user_profile_store()
    d = dict(req)
    if direction == "inbox":
        uid = d.get("from_user") or ""
        if d.get("anonymous"):
            d["from_name"] = "匿名同事"
        else:
            prof = store.get(uid) or {}
            d["from_name"] = prof.get("name") or uid
    else:
        uid = d.get("to_user") or ""
        prof = store.get(uid) or {}
        d["to_name"] = prof.get("name") or uid
    d["anonymous"] = bool(d.get("anonymous"))
    return d


# ------------------------------------------------------------- 检索
@router.get("/api/experts")
def api_expert_search(
    q: str = Query("", description="自然语言问题或主题"),
    topic: Optional[str] = Query(None, description="指定主题"),
    domain: Optional[str] = Query(None, description="域过滤"),
    accepting: bool = Query(False, description="只看接受求助的专家"),
    limit: int = Query(6, ge=1, le=20),
    all: bool = Query(False, description="未命中主题时是否返回全部可见专家"),
):
    res = expert_map.expert_search(
        query=q or None, topic=topic, domain=domain,
        limit=(limit * 2 if accepting else limit),
        viewer_id=_caller(), fallback_all=all,
    )
    if accepting:
        experts = [e for e in (res.get("experts") or []) if e.get("request_mode") != "none"]
        res["experts"] = experts[:limit]
        res["count"] = len(res["experts"])
    return res


@router.get("/api/experts/suggest")
def api_expert_suggest(
    q: str = Query("", description="检索无结果时的专家推荐"),
    limit: int = Query(3, ge=1, le=5),
):
    res = expert_map.expert_search(query=q or None, limit=limit, viewer_id=_caller())
    return {"ok": True, "experts": res.get("experts") or [], "query": q}


# ------------------------------------------------------------- 本人画像
@router.get("/api/experts/me")
def api_expert_me():
    uid = _require_caller()
    prof = expert_map.expert_profile(uid, viewer_id=uid)
    if not prof.get("ok"):
        # 尚未生成画像：先按现有数据构建一份私密草稿
        expert_map.rebuild_user(uid)
        prof = expert_map.expert_profile(uid, viewer_id=uid)
    return prof


@router.post("/api/experts/me")
def api_expert_update(body: ExpertUpdateIn):
    uid = _require_caller()
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    return expert_map.update_expert_profile(uid, patch)


@router.post("/api/experts/rebuild")
def api_expert_rebuild(user_id: Optional[str] = None):
    """离线构建：指定 user_id 单人生成；为空则全量重建（本地管理操作）。"""
    if user_id:
        res = expert_map.rebuild_user(user_id)
        if not res:
            raise HTTPException(404, detail={"ok": False, "error": "user_not_found"})
        return {"ok": True, "user": res}
    return expert_map.rebuild_all()


# ------------------------------------------------------------- 求助
@router.post("/api/experts/requests")
def api_create_request(body: RequestIn):
    uid = _require_caller()
    res = expert_map.request_expert(
        to_user=body.to_user, question=body.question,
        anonymous=body.anonymous, from_user=uid,
    )
    if not res.get("ok"):
        code = 404 if res.get("error") in ("not_visible", "inactive") else 400
        if res.get("error") == "not_accepting":
            code = 409
        raise HTTPException(code, detail=res)
    return res


@router.get("/api/experts/requests")
def api_list_requests(
    direction: str = Query("inbox", pattern="^(inbox|outbox)$"),
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    uid = _require_caller()
    rows = expert_map.get_expert_store().list_requests(uid, direction=direction,
                                                       status=status, limit=limit)
    items = [_with_names(r, direction) for r in rows]
    return {"ok": True, "direction": direction, "items": items,
            "pending": sum(1 for r in items if r.get("status") == "pending")}


@router.post("/api/experts/requests/{request_id}/respond")
def api_respond_request(request_id: str, body: RespondIn):
    uid = _require_caller()
    res = expert_map.respond_request(request_id, uid, body.action)
    if not res.get("ok"):
        raise HTTPException(400, detail=res)
    return res


# ------------------------------------------------------------- 专家主页（放最后，避免吞掉 /me）
@router.get("/api/experts/{user_id}")
def api_expert_profile(user_id: str):
    res = expert_map.expert_profile(user_id, viewer_id=_caller())
    if not res.get("ok"):
        raise HTTPException(404, detail=res)
    return res
