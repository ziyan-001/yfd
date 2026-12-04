# -*- coding: utf-8 -*-
"""日报关联文档：碎片库维护、日报生成读取。

文档按 caller 隔离，正文允许先占位、后续粘贴。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from doc_store import get_doc_store
from web import deps

router = APIRouter()


class DocumentIn(BaseModel):
    date: str = ""
    title: Optional[str] = ""
    url: Optional[str] = ""
    summary: Optional[str] = ""
    content: Optional[str] = ""
    project_id: Optional[str] = ""


class DocumentPatch(BaseModel):
    date: Optional[str] = None
    title: Optional[str] = None
    url: Optional[str] = None
    summary: Optional[str] = None
    content: Optional[str] = None
    project_id: Optional[str] = None


def _caller() -> str:
    uid = (deps.get_caller_id() or "").strip()
    if not uid:
        raise HTTPException(400, detail={"ok": False, "reason": "caller_not_configured"})
    return uid


def _owned(doc_id: str) -> dict:
    uid = _caller()
    doc = get_doc_store().get(doc_id)
    if not doc:
        raise HTTPException(404, detail={"ok": False, "reason": "document_not_found"})
    if doc.get("user_id") and doc["user_id"] != uid:
        raise HTTPException(403, detail={"ok": False, "reason": "forbidden_user"})
    return doc


@router.get("/api/documents")
def list_documents(date: Optional[str] = None, project_id: Optional[str] = None,
                   limit: int = 200):
    uid = (deps.get_caller_id() or "").strip()
    if not uid:
        return {"ok": True, "items": [], "count": 0}
    items = get_doc_store().list_documents(
        uid, date=(date or "").strip() or None,
        project_id=(project_id or "").strip() or None,
        limit=max(1, min(int(limit), 500)),
    )
    return {"ok": True, "items": items, "count": len(items)}


@router.post("/api/documents")
def create_document(body: DocumentIn):
    uid = _caller()
    title = (body.title or "").strip()
    url = (body.url or "").strip()
    if not title and not url:
        raise HTTPException(400, detail={"ok": False, "reason": "url_required"})
    if not title:
        title = "飞书文档"
    doc = get_doc_store().create(
        uid, body.date.strip(), title,
        url=url, summary=(body.summary or "").strip(),
        content=body.content or "", project_id=(body.project_id or "").strip(),
    )
    return {"ok": True, "document": doc}


@router.put("/api/documents/{doc_id}")
def update_document(doc_id: str, body: DocumentPatch):
    _owned(doc_id)
    doc = get_doc_store().update(doc_id, **body.dict(exclude_unset=True))
    return {"ok": True, "document": doc}


@router.delete("/api/documents/{doc_id}")
def delete_document(doc_id: str):
    _owned(doc_id)
    get_doc_store().delete(doc_id)
    return {"ok": True, "doc_id": doc_id}
