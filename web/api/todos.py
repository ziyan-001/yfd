# -*- coding: utf-8 -*-
"""待办中心 API：聚合日报待办，支持手动新增、勾选完成、截止日期与删除。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from web import deps

router = APIRouter()


def _uid(user_id: Optional[str] = None) -> str:
    uid = (user_id or deps.get_caller_id() or "").strip()
    if not uid:
        raise HTTPException(
            400, detail={"ok": False, "reason": "caller_not_configured",
                         "message": "未配置个人标识（工号），请先在设置中填写 caller_id"},
        )
    return uid


class TodoIn(BaseModel):
    text: str
    date: Optional[str] = None
    due_date: Optional[str] = None


class TodoPatch(BaseModel):
    text: Optional[str] = None
    done: Optional[bool] = None
    due_date: Optional[str] = None


@router.get("/api/todos/stats")
def api_todo_stats(user_id: Optional[str] = None):
    from todo_store import get_todo_store

    uid = _uid(user_id)
    store = get_todo_store()
    store.sync_from_reports(uid)
    return {"ok": True, "stats": store.stats(uid)}


@router.get("/api/todos")
def api_list_todos(
    user_id: Optional[str] = None,
    status: str = Query("all", description="all / open / done"),
    source: Optional[str] = Query(None, description="report / manual"),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sync: bool = True,
):
    from todo_store import get_todo_store

    if status not in ("all", "open", "done"):
        raise HTTPException(400, detail={"ok": False, "reason": "invalid_status"})
    uid = _uid(user_id)
    result = get_todo_store().list(
        uid, status=status, source=source,
        date_from=date_from, date_to=date_to, sync=sync,
    )
    return {"ok": True, **result}


def _touch_pack(item: Optional[dict]) -> None:
    """待办变化 → 若来自项目日报，则触发资产包章节刷新（去抖）。"""
    ref = (item or {}).get("source_ref") or ""
    if not ref:
        return
    try:
        from web.project_pack_service import mark_dirty_for_report

        mark_dirty_for_report(ref, "todo")
    except Exception:  # noqa: BLE001
        pass


@router.post("/api/todos")
def api_create_todo(body: TodoIn, user_id: Optional[str] = None):
    from todo_store import get_todo_store

    uid = _uid(user_id)
    try:
        item = get_todo_store().create(uid, body.text, body.date, body.due_date)
    except ValueError:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_text"})
    _touch_pack(item)
    return {"ok": True, "item": item}


@router.patch("/api/todos/{todo_id}")
def api_update_todo(todo_id: str, body: TodoPatch, user_id: Optional[str] = None):
    from todo_store import get_todo_store

    uid = _uid(user_id)
    patch = body.dict(exclude_unset=True)
    item = get_todo_store().update(todo_id, uid, patch)
    if not item:
        raise HTTPException(404, detail={"ok": False, "reason": "todo_not_found"})
    _touch_pack(item)
    return {"ok": True, "item": item}


@router.delete("/api/todos/{todo_id}")
def api_delete_todo(todo_id: str, user_id: Optional[str] = None):
    from todo_store import get_todo_store

    uid = _uid(user_id)
    store = get_todo_store()
    item = next((t for t in store.list(uid, status="all", sync=False).get("items", [])
                 if t.get("todo_id") == todo_id), None)
    if not store.delete(todo_id, uid):
        raise HTTPException(404, detail={"ok": False, "reason": "todo_not_found"})
    _touch_pack(item)
    return {"ok": True, "todo_id": todo_id}
