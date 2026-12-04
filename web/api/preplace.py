# -*- coding: utf-8 -*-
"""智能增强三件套 REST 端点：前置推荐 / 曝光反馈 / 前置配置。

诊断与适配不单独开接口：诊断走 POST /api/chat（自动识别报错），
适配结果随对话 references 返回，避免重复链路。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web import deps

router = APIRouter()


class ExposureIn(BaseModel):
    card_id: str
    trigger_type: str = ""


class ConfigIn(BaseModel):
    updates: dict = {}


def _uid() -> str:
    uid = (deps.get_caller_id() or "").strip()
    if not uid:
        raise HTTPException(401, detail={"ok": False, "reason": "not_logged_in"})
    return uid


@router.get("/api/preplace/recommendations")
def api_preplace_recommendations(limit: Optional[int] = None):
    """概览「为你推荐」：基于近期主题 + 参与项目，自动做曝光去重与日配额。"""
    uid = _uid()
    from mcp_tools.preplace import ensure_recent_project_joins, recommend_for_user

    max_cls = deps.get_user_max_classification()
    joins = 0
    try:
        joins = ensure_recent_project_joins(uid, deps.get_store_dep(), max_cls)
    except Exception:  # noqa: BLE001 补发提醒失败不影响推荐
        joins = 0
    res = recommend_for_user(uid, deps.get_store_dep(), max_cls)
    if limit is not None and int(limit) > 0:
        res["items"] = (res.get("items") or [])[: int(limit)]
    res["project_join_notified"] = joins
    return res


@router.post("/api/preplace/click")
def api_preplace_click(body: ExposureIn):
    """卡片详情被打开：置 clicked=1（同一用户所有触发器记录）。"""
    uid = _uid()
    try:
        from exposure_store import get_exposure_store

        n = get_exposure_store().mark_clicked(uid, body.card_id, body.trigger_type)
    except Exception:  # noqa: BLE001
        n = 0
    return {"ok": True, "updated": n}


@router.post("/api/preplace/dismiss")
def api_preplace_dismiss(body: ExposureIn):
    """标记不感兴趣：该卡后续不再主动推给该用户。"""
    uid = _uid()
    try:
        from exposure_store import get_exposure_store

        get_exposure_store().mark_dismissed(
            uid, body.card_id, body.trigger_type or "preplace")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@router.post("/api/preplace/digest")
def api_preplace_digest():
    """手动触发一次本周摘要（演示 / 测试用）。"""
    uid = _uid()
    from mcp_tools.preplace import weekly_digest

    items = weekly_digest(uid, deps.get_store_dep(), deps.get_user_max_classification())
    if items:
        try:
            from notification_store import notify

            notify(uid, "preplace_weekly", "本周经验摘要",
                   f"为你汇总了 {len(items)} 条相关经验",
                   {"kind": "card", "card_id": items[0].get("card_id")})
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "items": items, "count": len(items)}


@router.get("/api/preplace/config")
def api_preplace_config_get():
    from preplace_store import get_preplace_config

    return get_preplace_config().to_dict()


@router.put("/api/preplace/config")
def api_preplace_config_put(body: ConfigIn):
    """部分更新前置配置；支持 {"updates": {"_profile": "test"}} 一键切演示预设。"""
    from preplace_store import set_preplace_config

    cfg = set_preplace_config(body.updates or {})
    return {"ok": True, "config": cfg.to_dict()}
