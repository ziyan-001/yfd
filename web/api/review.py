# -*- coding: utf-8 -*-
"""提交审核端点：文本 → 跑完整审核 DAG → 返回决策链 / 批判结果 / 落库卡 id。

注意：orchestrator.review() 默认自动落库（无 dry-run），故"确认后入库"在此退化为
"展示审核过程 + 明确提示已入库"（见实现计划风险项）。
"""
from __future__ import annotations

import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from models import EntryType, RawItem
from orchestrator import review as run_review
from web import deps

router = APIRouter()
_KNOW = Path(__file__).resolve().parent.parent.parent  # knowledge/


class ReviewIn(BaseModel):
    text: str
    source: str = "web"


def _ser(obj):
    """把可能含 Pydantic/枚举的对象转成可 JSON 化的结构。"""
    if isinstance(obj, dict):
        return {k: _ser(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ser(x) for x in obj]
    if hasattr(obj, "model_dump"):
        return _ser(obj.model_dump())
    if hasattr(obj, "dict"):
        try:
            return _ser(obj.dict())
        except Exception:
            return str(obj)
    return obj


@router.post("/api/review")
def api_review(body: ReviewIn):
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_text"})
    if len(text) > 20000:
        raise HTTPException(400, detail={"ok": False, "reason": "too_long"})

    raw = RawItem(
        raw_id="web_" + uuid.uuid4().hex[:10],
        entry_type=EntryType.QUICK_INPUT,
        raw_text=text,
        source=body.source or "web",
        contributor=deps.get_caller_id(),
        timestamp=time.time(),
    )
    state = run_review(raw, _KNOW)
    summary = state.get("summary") or {}
    summary = _ser(summary) if not isinstance(summary, (dict, list, str, int, float, bool, type(None))) else summary
    trace = _ser(state.get("trace") or [])
    critic = _ser(state.get("critic_result") or {})

    persisted = bool(isinstance(summary, dict) and summary.get("persisted"))
    card_id = summary.get("card_id") if isinstance(summary, dict) else None
    reused = summary.get("reused_card_id") if isinstance(summary, dict) else None

    # 项目资产包自动触发：新卡入库且有 project_id 时入队（去抖由调度器处理）
    try:
        from web.project_pack_service import mark_dirty_for_card

        if card_id:
            mark_dirty_for_card(card_id)
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "persisted": persisted,
        "persisted_card_id": card_id,
        "reused_card_id": reused,
        "summary": summary,
        "trace": trace,
        "critic_result": critic,
    }
