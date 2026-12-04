# -*- coding: utf-8 -*-
"""登录鉴权：工号 + 姓名 + 密码。

本地单用户工具，账号来自 mock_data/employees.yaml（8 名员工）。
密码默认统一为 123456，可用环境变量 KB_DEFAULT_PASSWORD 覆盖。
登录成功后把 caller_id 写入设置，后续所有 personal 隔离仍走 deps.get_caller_id()。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web import config_store, deps

router = APIRouter()
_KNOW = Path(__file__).resolve().parent.parent.parent
_EMPLOYEES = _KNOW / "mock_data" / "employees.yaml"


class LoginIn(BaseModel):
    user_id: str
    name: str
    password: str


def _employees() -> dict[str, dict]:
    try:
        data = yaml.safe_load(_EMPLOYEES.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    out = {}
    for e in data.get("employees") or []:
        uid = str(e.get("user_id") or "").strip()
        if uid:
            out[uid] = e
    return out


def _default_password() -> str:
    return os.environ.get("KB_DEFAULT_PASSWORD", "123456")


def _profile(uid: str) -> Optional[dict]:
    if not uid:
        return None
    e = _employees().get(uid)
    if not e:
        return {"user_id": uid, "name": uid, "department": "", "domain": ""}
    return {
        "user_id": uid,
        "name": e.get("name") or uid,
        "department": e.get("department") or "",
        "domain": e.get("domain") or "",
    }


@router.post("/api/auth/login")
def login(body: LoginIn):
    uid = (body.user_id or "").strip()
    name = (body.name or "").strip()
    password = body.password or ""
    emp = _employees().get(uid)
    if emp is None:
        raise HTTPException(401, detail={"ok": False, "reason": "user_not_found",
                                         "message": "工号不存在"})
    if (emp.get("name") or "").strip() != name:
        raise HTTPException(401, detail={"ok": False, "reason": "name_mismatch",
                                         "message": "姓名与工号不匹配"})
    if password != _default_password():
        raise HTTPException(401, detail={"ok": False, "reason": "bad_password",
                                         "message": "密码不正确"})
    config_store.save_settings({"caller_id": uid})
    return {
        "ok": True,
        "token": uuid.uuid4().hex,
        "user": _profile(uid),
    }


@router.get("/api/auth/me")
def me():
    uid = (deps.get_caller_id() or "").strip()
    prof = _profile(uid)
    if not prof:
        return {"ok": True, "logged_in": False, "user": None}
    return {"ok": True, "logged_in": True, "user": prof}


@router.post("/api/auth/logout")
def logout():
    config_store.save_settings({"caller_id": ""})
    return {"ok": True}
