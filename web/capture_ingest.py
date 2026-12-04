# -*- coding: utf-8 -*-
"""Web 侧采集入库：把 capture 队列里的原始采集落成生产碎片（L1 规则链路）。

复用 capture-ingest skill 的 L1 规则（guardrail → admission → rule_mask → 去重），
但保留 user_id 参数与 Web 直接触发语义：截图确认窗即用户确认，不再依赖意向浮窗。
"""
from __future__ import annotations

import time

from capture.models import CaptureStatus
from fragment_store import content_hash, get_fragment_store
from mcp_tools.admission import admission_decide
from mcp_tools.guardrail import guardrail_scan
from mcp_tools.rule_mask import rule_mask


def _type_source(source_type: str) -> tuple[str, str]:
    if source_type in ("clipboard_image", "screenshot"):
        return "screenshot", "截图粘贴"
    if source_type == "file_import":
        return "file", "文件上传"
    return "text", "手动输入"


def ingest_capture(cap: dict, user_id: str) -> dict:
    """把一条 capture dict 落成碎片。返回 {status, fragment_id, reason}。"""
    if not cap:
        return {"ok": False, "status": "empty", "reason": "no_capture"}
    cap_id = cap.get("capture_id")
    from capture.store import get_store as get_capture_store

    text = (cap.get("raw_content") or cap.get("ocr_text") or "").strip()
    image_path = cap.get("image_path") or ""
    if not text and not image_path:
        return {"ok": False, "status": "skipped_quality",
                "reason": "no text and no image", "capture_id": cap_id}

    if text:
        hits = guardrail_scan(text)
        admission = admission_decide(hits)
        risk_categories = sorted({h.category for h in hits})
        # 高危内容按确定性裁决隔离：不入库、不调 LLM，避免敏感原文进入生产碎片
        if getattr(admission, "value", admission) == "isolate":
            try:
                get_capture_store().update_fields(
                    cap_id, status=CaptureStatus.DISCARDED, error="guardrail_isolate")
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "status": "isolated", "reason": "high_risk",
                    "risk_categories": risk_categories, "capture_id": cap_id}
        contains_sensitive = any(h.category.startswith("pii") for h in hits)
        masked = rule_mask(text, hits).masked_text
        summary = masked
        clean_status = "pending_llm_clean" if len(masked) > 500 else "clean"
        original = text
    else:
        # 截图/图片：采集阶段不做 OCR，先只保存图片；提取日报时后台识别
        summary = "截图（待提取日报时识别）"
        original = ""
        contains_sensitive = False
        risk_categories = []
        clean_status = "clean"
        admission = "admit"

    type_, source = _type_source(cap.get("source_type") or "")
    epoch = float(cap.get("captured_epoch") or time.time())
    captured_at = cap.get("captured_at") or time.strftime("%Y-%m-%dT%H:%M:%S")
    frag_store = get_fragment_store()

    frag_id, inserted = frag_store.add_fragment(
        capture_id=cap_id,
        user_id=user_id or "self",
        captured_at=captured_at,
        captured_epoch=epoch,
        type=type_,
        source=source,
        source_type=cap.get("source_type") or "",
        source_ref=cap.get("source_ref") or "",
        source_app=cap.get("source_app") or "",
        topic=cap.get("topic") or "",
        experience_type=cap.get("experience_type") or "",
        summary=summary,
        raw_content=original,
        ocr_text=cap.get("ocr_text") or "",
        image_path=image_path,
        asset_refs=[image_path] if image_path else [],
        content_hash=content_hash(original or image_path or cap_id or summary),
        status="inbox",
        clean_status=clean_status,
        authority_level="L3",
        visibility="personal",
        project_id=cap.get("project_id") or "",
        contains_sensitive=contains_sensitive,
        risk_categories=risk_categories,
        meta={
            "admission": getattr(admission, "value", admission),
            "source_intent": "add_kb",
            "capture_source": "web",
            "pending_ocr": bool(image_path and not text),
        },
    )
    try:
        get_capture_store().mark_processed(cap_id)
    except Exception:
        pass
    # 项目碎片入库 → 资产包刷新入队（去抖后只生成草稿）
    if cap.get("project_id"):
        try:
            from web.project_pack_service import mark_dirty

            mark_dirty(cap["project_id"], "fragment", frag_id)
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "status": "inserted" if inserted else "dedup_skipped",
        "fragment_id": frag_id,
        "capture_id": cap_id,
    }
