# -*- coding: utf-8 -*-
"""碎片提炼与采集落库服务（Web 与本地 capture 共用，零 HTTP 依赖）。

- process_capture：采集记录 → 碎片（进入碎片库）；destination=extract 时继续提炼成经验卡。
- extract_fragment：碎片 → 经验卡（extractable_judge → orchestrator.review）。
"""
from __future__ import annotations

import time
from pathlib import Path

_KNOW = Path(__file__).resolve().parent.parent


def _frag_title(f: dict) -> str:
    return (f.get("topic") or f.get("summary") or f.get("raw_content")
            or f.get("source") or "碎片")


def _notify(user_id: str, type_: str, title: str, body: str = "", payload=None) -> None:
    """站内消息写入（失败不阻断主流程）。"""
    try:
        from notification_store import notify
        notify(user_id, type_, title, body, payload)
    except Exception:
        pass


def _default_user(user_id: str = "") -> str:
    uid = (user_id or "").strip()
    if uid:
        return uid
    try:
        from web.deps import get_caller_id
        uid = (get_caller_id() or "").strip()
    except Exception:
        uid = ""
    return uid or "self"


def extract_fragment(frag_id: str, user_id: str = "") -> dict:
    """把碎片提炼成经验卡。返回 {ok, status, extractable, reason, card ids...}。"""
    from fragment_store import get_fragment_store
    from mcp_tools.extractable import extractable_judge
    from models import EntryType, RawItem
    from orchestrator import review as run_review

    frags = get_fragment_store().list_by_ids([frag_id])
    if not frags:
        return {"ok": False, "status": "not_found", "reason": "fragment_not_found"}
    f = frags[0]
    text = (f.get("summary") or f.get("raw_content") or "").strip()
    # 截图碎片延迟 OCR：用户主动提炼时才补识别（采集阶段不识别）
    if not text and f.get("image_path"):
        try:
            from web.ocr_backfill import ensure_fragment_ocr

            ensure_fragment_ocr([f])
            text = (f.get("ocr_text") or f.get("raw_content") or "").strip()
        except Exception:  # noqa: BLE001 OCR 失败按空内容处理
            text = ""
    if not text:
        return {"ok": False, "status": "empty", "reason": "empty_fragment"}

    uid = _default_user(user_id)
    judge = extractable_judge(text, context={
        "source_type": f.get("source_type"), "bucket": f.get("bucket"),
    })
    if not judge.should_extract:
        _notify(uid, "extract", "碎片暂不可提炼",
                f"{_frag_title(f)[:60]}：{judge.reason or '内容不足'}",
                {"kind": "fragment", "fragment_id": frag_id})
        return {"ok": True, "status": "not_extractable", "extractable": False,
                "reason": judge.reason, "confidence": judge.confidence}

    raw = RawItem(
        raw_id=f.get("fragment_id") or ("web_" + frag_id),
        entry_type=EntryType.QUICK_INPUT,
        raw_text=text,
        source="fragment",
        contributor=uid,
        timestamp=time.time(),
    )
    state = run_review(raw, _KNOW)
    summary = state.get("summary") or {}
    card_id = summary.get("card_id") if isinstance(summary, dict) else None
    reused_id = summary.get("reused_card_id") if isinstance(summary, dict) else None
    if card_id:
        _notify(uid, "extract", "碎片已提炼成经验卡",
                f"{_frag_title(f)[:60]} → {card_id}",
                {"kind": "card", "card_id": card_id, "fragment_id": frag_id})
    elif reused_id:
        _notify(uid, "extract", "碎片命中已有经验卡",
                f"{_frag_title(f)[:60]} → 复用 {reused_id}",
                {"kind": "card", "card_id": reused_id, "fragment_id": frag_id})
    else:
        _notify(uid, "extract", "碎片提炼未入库",
                _frag_title(f)[:80], {"kind": "fragment", "fragment_id": frag_id})
    return {
        "ok": True,
        "status": "extracted",
        "extractable": True,
        "reason": judge.reason,
        "persisted": bool(isinstance(summary, dict) and summary.get("persisted")),
        "persisted_card_id": card_id,
        "reused_card_id": reused_id,
    }


def process_capture(cap: dict, user_id: str = "", destination: str = "fragment") -> dict:
    """采集记录入库：进入碎片库；destination=extract 时再提炼成经验卡。"""
    from web.capture_ingest import ingest_capture

    dest = destination if destination in ("fragment", "extract") else "fragment"
    ingest = ingest_capture(cap or {}, _default_user(user_id))
    out = {"ok": bool(ingest.get("ok")), "destination": dest,
           "ingest": ingest, "extract": None}
    if ingest.get("ok") and dest == "extract" and ingest.get("fragment_id"):
        out["extract"] = extract_fragment(ingest["fragment_id"], user_id)
    return out
