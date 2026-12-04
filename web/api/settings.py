# -*- coding: utf-8 -*-
"""设置端点：API Key 加密存储（不回传明文）+ 保存后即时注入环境生效。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from web import config_store

router = APIRouter()


class SettingsIn(BaseModel):
    caller_id: Optional[str] = None
    max_classification: Optional[str] = None
    api_key: Optional[str] = None
    feishu_auto_send: Optional[bool] = None
    feishu_send_time: Optional[str] = None
    feishu_include_docs: Optional[bool] = None
    feishu_docs: Optional[str] = None
    feishu_doc_search: Optional[bool] = None
    report_auto_push: Optional[bool] = None
    weekly_report_enabled: Optional[bool] = None
    weekly_report_time: Optional[str] = None
    monthly_report_enabled: Optional[bool] = None
    monthly_report_time: Optional[str] = None
    project_pack_auto_enabled: Optional[bool] = None
    project_pack_debounce_minutes: Optional[int] = None
    project_pack_notify_owner: Optional[bool] = None


@router.get("/api/settings")
def get_settings():
    """返回设置（api_key 仅给是否已配置 + 末 4 位掩码，不返明文）。"""
    return config_store.load_settings()


@router.put("/api/settings")
def put_settings(body: SettingsIn):
    patch = {k: v for k, v in body.dict(exclude_unset=True).items() if v is not None}
    result = config_store.save_settings(patch)
    config_store.apply_to_env()  # 注入 env + 重置 llm 单例，立即生效
    return {"ok": True, "settings": result}
