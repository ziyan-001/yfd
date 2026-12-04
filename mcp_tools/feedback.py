# -*- coding: utf-8 -*-
"""反馈板块 —— 把已有闭环（confidence.apply_feedback + storage.quality_events）暴露为可用工具，
并让经历总结 Agent 能消费反馈信号。

闭环（已存在，本模块仅接线）：
  submit_feedback → confidence.apply_feedback
    → 防刷去重（24h 窗口）→ 记 quality_events → 重算 Beta 后验(confidence)
    → 重算权威等级升降 → 写回 cards 表（solved/unsolved/verify_count/authority_level/...）

反馈类型枚举（统一驱动，避免字符串散落）：
  solved    已验证有用 / 解决了问题  → confidence 上升
  unsolved  没用 / 误导 / 未解决     → confidence 下降
  disputed  有争议 / 有缺陷          → 独立标记 disputed=true，检索降权 0.75
                                      （争议原因写入决策链，不计入 solved 计数）

纯函数层，由 mcp_server.py 注册为 MCP 工具，也可被 Agent 编排直接调用。
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
sys.path.insert(0, str(_KNOWLEDGE_DIR / "mcp_tools"))

import confidence  # noqa: E402
from storage import get_store  # noqa: E402

# 反馈类型枚举（单一事实来源）
FEEDBACK_TYPES = ("solved", "unsolved", "disputed")
# 参与 Beta 后验更新的类型（disputed 是独立标记，不进 solved/unsolved 计数）
_BETA_TYPES = ("solved", "unsolved")


def _card_quality_dict(card) -> dict:
    """从 CardRecord 摘出对外质量信号摘要（不暴露内部 alpha/beta 等治理字段）。"""
    return {
        "card_id": card.card_id,
        "confidence": round(float(card.posterior_mean or card.confidence or 0.0), 4),
        "posterior_mean": round(float(card.posterior_mean or 0.0), 4),
        "solved": int(card.solved or 0),
        "unsolved": int(card.unsolved or 0),
        "verify_count": int(card.verify_count or 0),
        "authority_level": card.authority_level,
        "disputed": bool(card.disputed),
        "last_verified_at": card.last_verified_at,
        "status": card.status,
    }


# ============================================================= 写反馈
def submit_feedback(
    card_id: str,
    feedback_type: str,
    scene: str = "",
    user_id: str = "",
    reason: str = "",
) -> dict:
    """对 A 类卡提交反馈，写入即重算（置信度 / 权威等级实时反映）。

    Params:
      card_id: A 类卡 id。
      feedback_type: solved / unsolved / disputed（见模块文档）。
      scene: 反馈场景标记（如 search / summary / review），用于分场景去重与统计；可空。
      user_id: 反馈人 id；可空（匿名）。
      reason: 上报争议时填写的原因，写入决策链供裁决参考；其它类型忽略。
    Returns:
      {ok, feedback_type, card_id, detail, card_quality}。
      卡片不存在 → ok=False, reason="not_found"。
      防刷命中（同 card+type+scene+user 24h 内）→ ok=False, reason="duplicate"。
    """
    ftype = (feedback_type or "").strip().lower()
    if ftype not in FEEDBACK_TYPES:
        return {"ok": False, "reason": "invalid_type",
                "allowed": list(FEEDBACK_TYPES)}
    store = get_store()
    card = store.get_card(card_id)
    if card is None:
        return {"ok": False, "reason": "not_found", "card_id": card_id}

    # 防刷：统一走 quality_events 去重
    if store.is_feedback_duplicate(card_id, ftype, scene, user_id):
        return {"ok": False, "reason": "duplicate", "card_id": card_id,
                "feedback_type": ftype, "window_sec": 86400}

    if ftype in _BETA_TYPES:
        detail = confidence.apply_feedback(
            store, card_id, solved=(ftype == "solved"),
            scene=scene, user_id=user_id,
        )
        # apply_feedback 已记事件 + 写库；返回 None 只可能卡不存在（已前置拦截），此处兜底
        if detail is None:
            return {"ok": False, "reason": "apply_failed", "card_id": card_id}
    else:  # disputed：独立标记，不计入 solved/unsolved
        store.record_feedback_event(card_id, ftype, scene, user_id)
        chain = []
        try:
            chain = json.loads(card.decision_chain or "[]")
            if not isinstance(chain, list):
                chain = []
        except Exception:  # noqa: BLE001
            chain = []
        reason_text = (reason or "").strip()
        chain.append({
            "stage": "dispute_report",
            "decision": "上报争议",
            "detail": reason_text or "未填写争议原因",
            "actor": user_id,
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        store.update_card_quality(card_id, {
            "disputed": True,
            "decision_chain": json.dumps(chain, ensure_ascii=False),
            "updated_at": time.time(),
        })
        detail = {"card_id": card_id, "disputed": True, "reason": reason_text}

    updated = store.get_card(card_id)
    return {
        "ok": True, "feedback_type": ftype, "card_id": card_id,
        "scene": scene, "user_id": user_id,
        "detail": detail,
        "card_quality": _card_quality_dict(updated) if updated else None,
    }


# ============================================================= 读反馈
def get_card_quality(card_id: str) -> Optional[dict]:
    """取单张 A 类卡的质量信号摘要（供经历总结分层 / 前端展示）。卡不存在返回 None。"""
    store = get_store()
    card = store.get_card(card_id)
    return _card_quality_dict(card) if card else None


def list_card_quality(limit: int = 50, library: Optional[str] = None) -> list[dict]:
    """列出卡片及其质量信号摘要（供反馈板块选卡 / 前端展示）。

    library=None 跨三库合并；可指定 "personal" / "shared" / "team"。
    """
    store = get_store()
    out = []
    for c in store.list_cards(limit=limit, library=library):
        d = _card_quality_dict(c)
        d["title"] = (c.question or "").strip() or c.card_id
        out.append(d)
    return out


def feedback_stats(
    card_id: Optional[str] = None,
    user_id: Optional[str] = None,
    scene: Optional[str] = None,
    limit: int = 50,
) -> dict:
    """反馈事件统计：按类型聚合计数 + 最近事件列表。

    全部参数可空（空=不过滤）。quality_events 存于 knowledge_meta.db（全局）。
    """
    store = get_store()
    where, params = [], []
    if card_id:
        where.append("card_id=?"); params.append(card_id)
    if user_id:
        where.append("user_id=?"); params.append(user_id)
    if scene:
        where.append("scene=?"); params.append(scene)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    row = store.meta.execute(
        f"SELECT COUNT(*) FROM quality_events{clause}", params
    ).fetchone()
    total = row[0] if row else 0

    type_counts = {}
    for r in store.meta.execute(
        f"SELECT ftype, COUNT(*) FROM quality_events{clause} GROUP BY ftype", params
    ):
        type_counts[r[0]] = r[1]

    recent = []
    for r in store.meta.execute(
        f"SELECT card_id, ftype, scene, user_id, created_at"
        f" FROM quality_events{clause} ORDER BY created_at DESC LIMIT ?",
        (*params, limit),
    ):
        recent.append({
            "card_id": r[0], "ftype": r[1], "scene": r[2],
            "user_id": r[3], "created_at": r[4],
        })

    return {"total": total, "by_type": type_counts, "recent": recent}
