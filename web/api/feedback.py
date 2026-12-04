# -*- coding: utf-8 -*-
"""反馈端点（从 app.py 迁入）—— 行为与已验证的反馈切片完全一致。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

import feedback  # mcp_tools/feedback.py（sys.path 已由 app.py 注入）
from web import deps

router = APIRouter()


class FeedbackIn(BaseModel):
    feedback_type: str
    scene: str = "web"
    user_id: str = ""
    reason: str = ""   # 上报争议时填写，写入决策链供裁决参考


# feedback reason → HTTP status（清晰错误码，不抛 500）
_REASON_STATUS = {
    "not_found": 404,
    "duplicate": 409,
    "invalid_type": 400,
    "apply_failed": 500,
}


@router.get("/api/cards")
def list_cards(
    library: Optional[str] = Query(None, description="personal/shared/team；空=跨库合并"),
    limit: int = Query(50, ge=1, le=500),
):
    """列出卡片及其质量信号摘要（反馈板块选卡用）。"""
    return {"cards": feedback.list_card_quality(limit=limit, library=library)}


@router.post("/api/cards/{card_id}/feedback")
def post_feedback(card_id: str, body: FeedbackIn):
    """对卡片提交反馈（solved/unsolved/disputed），写库即重算置信度。"""
    res = feedback.submit_feedback(
        card_id, body.feedback_type, scene=body.scene,
        user_id=body.user_id, reason=body.reason,
    )
    if not res.get("ok"):
        status = _REASON_STATUS.get(res.get("reason"), 400)
        raise HTTPException(status, detail=res)
    # 反馈驱动的专家画像增量重算（只重建卡片贡献人，失败不影响反馈结果）
    try:
        card = deps.get_store_dep().get_card(card_id)
        if card and getattr(card, "contributor_id", ""):
            import expert_map

            expert_map.rebuild_user(card.contributor_id)
    except Exception:  # noqa: BLE001
        pass
    return res


@router.get("/api/feedback/stats")
def stats(
    card_id: Optional[str] = None,
    user_id: Optional[str] = None,
    scene: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
):
    """反馈事件统计：按类型聚合 + 最近事件列表。"""
    return feedback.feedback_stats(card_id=card_id, user_id=user_id, scene=scene, limit=limit)
