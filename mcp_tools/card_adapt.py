# -*- coding: utf-8 -*-
"""场景化答案适配：判断检索到的卡片是否适用于当前项目 / 技术栈 / 用户场景。

设计（《智能增强三件套方案》§2.2 / §四）：
  - 独立公共函数 adapt_cards_to_context，chat 链路与报错诊断共用；
  - 每次对话最多一次 LLM 结构化调用，temperature=0.1；
  - LLM 不可用时原样返回卡片（adaptation 留空），不阻塞主流程；
  - 只判断适用性，不改写卡片原文，避免污染知识资产。
"""
from __future__ import annotations

import json
from typing import Literal, Optional

from pydantic import BaseModel, Field

import llm_client

_MAX_SOLUTION_CHARS = 800


class CardAdaptation(BaseModel):
    """单张卡的适用性判定。"""
    card_id: str = Field(description="卡片 id，必须与输入一一对应")
    applies: Literal["yes", "no", "partial"] = Field(description="是否适用于当前场景")
    confidence: float = Field(default=0.5, ge=0.0, le=1.0, description="判定置信度")
    reason: str = Field(default="", description="适用/不适用的原因")
    mismatch_notes: list[str] = Field(default_factory=list, description="具体不匹配点")
    adapted_hint: str = Field(default="", description="适用的话需要如何调整")


class AdaptationResult(BaseModel):
    items: list[CardAdaptation] = Field(default_factory=list)


DEFAULT_ADAPTATION = {
    "applies": "yes",
    "confidence": 0.4,
    "reason": "上下文不足，判定仅供参考",
    "mismatch_notes": [],
    "adapted_hint": "",
}


def _card_brief(card: dict) -> dict:
    return {
        "card_id": card.get("card_id") or "",
        "question": (card.get("question") or "")[:200],
        "solution": (card.get("solution") or "")[:_MAX_SOLUTION_CHARS],
        "tags": list(card.get("tags") or [])[:10],
    }


def _build_prompt(cards: list[dict], context: dict) -> str:
    payload = {
        "context": context or {},
        "cards": [_card_brief(c) for c in cards],
    }
    return (
        "你是企业知识库的场景适配助手。判断下列经验卡片是否适用于给定上下文"
        "（项目、技术栈、用户域与近期主题）。\n"
        "严格按输入卡片逐条输出，card_id 不得编造或遗漏。判断标准：\n"
        "- yes：场景与卡片前提基本一致，可直接参考；\n"
        "- partial：部分适用，需要调整后才能用；\n"
        "- no：关键前提冲突（如技术栈、版本、业务域不同）；\n"
        "上下文不足时 applies 给 yes 且 confidence 不超过 0.5，并在 reason 注明上下文不足。\n"
        "只做判定，不要改写卡片原文。\n\n"
        f"输入：\n{json.dumps(payload, ensure_ascii=False)}"
    )


def adapt_cards_to_context(
    cards: list[dict],
    context: dict,
    enabled: bool = True,
    max_cards: int = 5,
) -> list[dict]:
    """给卡片附加 adaptation 字段；LLM 不可用/关闭时原样返回。

    Params:
      cards: 检索返回的卡片 dict 列表（含 card_id / question / solution / tags）。
      context: build_adapt_context 产出的上下文。
      enabled: chat_enable_adapt 开关。
      max_cards: 参与判定的卡片上限（超出部分不判定、不注入额外 token）。
    Returns:
      list[dict]：原地补充 adaptation 的卡片列表（仅浅拷贝外层，不改共享对象字段）。
    """
    if not cards or not enabled:
        return cards
    picked = [c for c in cards[: max(1, int(max_cards))] if c.get("card_id")]
    if not picked:
        return cards
    if not llm_client.is_configured():
        return cards
    try:
        res = llm_client.call_llm(
            _build_prompt(picked, context),
            response_schema=AdaptationResult,
            system="你是严格保守的知识适配判定器，只输出结构化 JSON 结果。",
            temperature=0.1,
            scene="aux",
        )
    except Exception:
        return cards
    if not res.get("available"):
        return cards
    data = res.get("data")
    items = getattr(data, "items", None)
    if not items:
        return cards
    by_id = {i.card_id: i for i in items if getattr(i, "card_id", "")}
    out: list[dict] = []
    for c in cards:
        item = by_id.get(c.get("card_id") or "")
        if item is None:
            out.append(c)
            continue
        nc = dict(c)
        nc["adaptation"] = {
            "applies": item.applies,
            "confidence": round(float(item.confidence or 0.0), 3),
            "reason": item.reason or "",
            "mismatch_notes": list(item.mismatch_notes or []),
            "adapted_hint": item.adapted_hint or "",
        }
        out.append(nc)
    return out


def adaptation_hint(card: dict) -> str:
    """把 adaptation 渲染成一行提示（注入 prompt / 前端展示兜底）。"""
    a = card.get("adaptation") or {}
    if not a:
        return ""
    applies = a.get("applies") or "yes"
    if applies == "yes":
        return ""
    label = "不适用" if applies == "no" else "部分适用"
    notes = "；".join(a.get("mismatch_notes") or [])
    hint = a.get("adapted_hint") or ""
    text = f"注意：可能{label}"
    if notes:
        text += f"（{notes}）"
    if hint:
        text += f"；建议：{hint}"
    return text


def load_adaptation(raw: Optional[dict]) -> dict:
    """从持久化 / 引用快照里还原 adaptation（缺省返回空 dict）。"""
    if not isinstance(raw, dict):
        return {}
    if raw.get("applies") not in ("yes", "no", "partial"):
        return {}
    return raw
