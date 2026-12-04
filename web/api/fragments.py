# -*- coding: utf-8 -*-
"""碎片管理：手动备注与删除（按当前登录工号隔离）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from web import deps

router = APIRouter()


class NoteIn(BaseModel):
    note: str = ""


def _owned(frag: dict) -> bool:
    uid = (deps.get_caller_id() or "").strip()
    if not uid:
        return False
    return (frag.get("user_id") or "") in (uid, "self")


@router.patch("/api/fragments/{frag_id}")
def api_update_fragment(frag_id: str, body: NoteIn):
    from fragment_store import get_fragment_store

    store = get_fragment_store()
    frag = store.get(frag_id)
    if not frag or not _owned(frag):
        raise HTTPException(404, detail={"ok": False, "reason": "fragment_not_found"})
    store.update_note(frag_id, body.note)
    return {"ok": True, "fragment_id": frag_id, "note": (body.note or "").strip()}


@router.delete("/api/fragments/{frag_id}")
def api_delete_fragment(frag_id: str):
    from fragment_store import get_fragment_store

    store = get_fragment_store()
    frag = store.get(frag_id)
    if not frag or not _owned(frag):
        raise HTTPException(404, detail={"ok": False, "reason": "fragment_not_found"})
    store.delete(frag_id)
    return {"ok": True, "fragment_id": frag_id}


@router.get("/api/fragments/{frag_id}/image")
def api_fragment_image(frag_id: str):
    from pathlib import Path

    from fragment_store import get_fragment_store

    store = get_fragment_store()
    frag = store.get(frag_id)
    if not frag or not _owned(frag):
        raise HTTPException(404, detail={"ok": False, "reason": "fragment_not_found"})
    path = Path(frag.get("image_path") or "")
    if not path.is_file():
        raise HTTPException(404, detail={"ok": False, "reason": "image_not_found"})
    return FileResponse(str(path))
