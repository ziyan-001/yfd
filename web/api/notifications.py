# -*- coding: utf-8 -*-
"""消息中心 REST：列表 / 未读数 / 标记已读。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from web import deps

router = APIRouter()


def _uid(explicit: Optional[str]) -> str:
    return (explicit or deps.get_caller_id() or "").strip()


@router.get("/api/notifications")
def api_list_notifications(
    user_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    unread_only: bool = Query(False),
):
    from notification_store import get_notification_store

    uid = _uid(user_id)
    store = get_notification_store()
    return {
        "ok": True,
        "items": store.list(uid, limit=limit, unread_only=unread_only),
        "unread": store.unread_count(uid),
    }


@router.get("/api/notifications/count")
def api_unread_count(user_id: Optional[str] = Query(None)):
    from notification_store import get_notification_store

    return {"ok": True, "unread": get_notification_store().unread_count(_uid(user_id))}


@router.post("/api/notifications/{notify_id}/read")
def api_mark_read(notify_id: int, user_id: Optional[str] = Query(None)):
    from notification_store import get_notification_store

    ok = get_notification_store().mark_read(_uid(user_id), notify_id)
    if not ok:
        raise HTTPException(404, detail={"ok": False, "reason": "notification_not_found"})
    return {"ok": True}


@router.post("/api/notifications/read-all")
def api_mark_all_read(user_id: Optional[str] = Query(None)):
    from notification_store import get_notification_store

    n = get_notification_store().mark_all_read(_uid(user_id))
    return {"ok": True, "updated": n}


@router.delete("/api/notifications/{notify_id}")
def api_delete(notify_id: int, user_id: Optional[str] = Query(None)):
    from notification_store import get_notification_store

    ok = get_notification_store().delete(_uid(user_id), notify_id)
    if not ok:
        raise HTTPException(404, detail={"ok": False, "reason": "notification_not_found"})
    return {"ok": True}
