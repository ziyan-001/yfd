# -*- coding: utf-8 -*-
"""截图碎片的延迟 OCR：提取日报时在后台补齐图片文本。

采集阶段只保存图片（pending_ocr=True），不做识别；生成日报前统一扫描当天的
截图碎片，调用 ocr_service 识别并回写碎片（ocr_text / raw_content / summary），
再进入日报渲染。识别失败不影响日报生成。
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def _needs_ocr(frag: dict) -> bool:
    if (frag.get("ocr_text") or "").strip():
        return False
    path = (frag.get("image_path") or "").strip()
    if not path:
        return False
    return os.path.exists(path)


def ensure_fragment_ocr(frags: list[dict], limit: int = 50) -> dict:
    """对传入碎片做延迟 OCR（原地更新 dict），返回统计。

    Params:
      frags: 当天碎片 dict 列表（会被原地补上 ocr_text/raw_content/summary）。
      limit: 单次最多识别张数，避免超大批量拖慢日报生成。
    Returns:
      {"pending": 待识别数, "recognized": 成功数, "failed": 失败数, "skipped": 超限跳过数}
    """
    candidates = [f for f in (frags or []) if _needs_ocr(f)]
    stats = {"pending": len(candidates), "recognized": 0, "failed": 0, "skipped": 0}
    if not candidates:
        return stats
    try:
        import ocr_service
        from fragment_store import get_fragment_store

        store = get_fragment_store()
    except Exception as exc:  # noqa: BLE001 环境缺 OCR 依赖时直接跳过
        logger.warning("OCR 模块不可用，跳过截图识别: %s", exc)
        stats["skipped"] = len(candidates)
        return stats

    for frag in candidates[:max(1, int(limit))]:
        path = frag["image_path"]
        try:
            res = ocr_service.recognize(path)
            text = (res.ocr_text or "").strip()
            if not text:
                stats["failed"] += 1
                store.update_ocr(frag.get("fragment_id") or "", "",
                                 meta_patch={"ocr_conf": 0.0, "ocr_kind": res.kind or ""})
                continue
            store.update_ocr(
                frag.get("fragment_id") or "", text,
                meta_patch={
                    "ocr_conf": float(res.avg_confidence or 0.0),
                    "ocr_kind": res.kind or "",
                },
            )
            frag["ocr_text"] = text
            frag["raw_content"] = text
            if not (frag.get("summary") or "").strip() or str(frag.get("summary")).startswith("截图（"):
                frag["summary"] = text[:200]
            stats["recognized"] += 1
        except Exception as exc:  # noqa: BLE001 单张失败不影响整体
            logger.warning("截图 OCR 失败 %s: %s", path, exc)
            stats["failed"] += 1
    stats["skipped"] = max(0, len(candidates) - int(limit))
    return stats
