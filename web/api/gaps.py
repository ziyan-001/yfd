# -*- coding: utf-8 -*-
"""缺口（knowledge_gaps）REST 端点：补卡页上下文、接受/婉拒、手动聚类与统计。

权限：详情只对被邀请人 / 提问人 / 项目成员开放；其余一律 404，不泄露存在性。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from web import deps

router = APIRouter()


def _caller() -> str:
    return (deps.get_caller_id() or "").strip()


def _require_login() -> str:
    uid = _caller()
    if not uid:
        raise HTTPException(401, detail={"ok": False, "error": "not_logged_in",
                                         "message": "请先登录"})
    return uid


def _not_found(gap_id: str):
    raise HTTPException(404, detail={"ok": False, "error": "gap_not_found",
                                     "gap_id": gap_id})


@router.get("/api/gaps")
def api_gaps(
    status: str = Query("open,inviting,assigned", description="逗号分隔状态"),
    limit: int = Query(100, ge=1, le=500),
):
    """缺口列表（脱敏，不暴露提问者身份）。"""
    _require_login()
    from gap_service import gap_list

    statuses = [s.strip() for s in (status or "").split(",") if s.strip()]
    items = gap_list(statuses, limit=limit)
    return {"ok": True, "items": items, "count": len(items)}


@router.get("/api/gaps/stats")
def api_gap_stats():
    """缺口状态计数（概览 / 调试用）。"""
    _require_login()
    from gap_store import get_gap_store

    return {"ok": True, **(get_gap_store().stats())}


@router.post("/api/gaps/run")
def api_gap_run():
    """手动触发一次聚类 + 邀请（演示 / 测试用）。"""
    _require_login()
    from gap_service import cluster_and_promote

    return {"ok": True, **cluster_and_promote()}


@router.get("/api/gaps/{gap_id}")
def api_gap_detail(gap_id: str):
    """缺口详情：补卡页读取主题、原始问法、项目上下文与我的邀请状态。"""
    uid = _require_login()
    from gap_service import gap_detail

    data = gap_detail(gap_id, uid)
    if not data:
        _not_found(gap_id)
    return {"ok": True, **data}


@router.post("/api/gaps/{gap_id}/accept")
def api_gap_accept(gap_id: str):
    """接受邀请（进入补卡）。"""
    uid = _require_login()
    from gap_service import accept_invitation

    res = accept_invitation(gap_id, uid)
    if not res.get("ok"):
        _not_found(gap_id)
    return res


@router.post("/api/gaps/{gap_id}/decline")
def api_gap_decline(gap_id: str):
    """婉拒邀请，系统自动尝试下一位候选人。"""
    uid = _require_login()
    from gap_service import decline_invitation

    res = decline_invitation(gap_id, uid)
    if not res.get("ok"):
        _not_found(gap_id)
    return res
