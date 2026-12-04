# -*- coding: utf-8 -*-
"""normalize_content：把 RawItem 归一化为 NormalizedDoc 有序块。

对齐《审核Agent方案》§四：
  - 文本 → TextBlock
  - 图片 → 调 ocr_service.recognize → ImageBlock（装饰图已在解析阶段过滤，此处不重复）
  - 低置信图片 ocr_text 留空，投影时标注「含图示，见原图」，不臆测图意（§4.3）
  - anchor_block_id：图片锚定到其前最近的文本块，保住图文邻接（§4.1）
"""
from __future__ import annotations

import uuid
from pathlib import Path

from models import Block, ImageBlock, NormalizedDoc, RawItem, TextBlock

# 允许 ocr_service 延迟导入（RapidOCR 模型加载较慢，首次调用才触发）
_OCR = None


def _get_ocr():
    global _OCR
    if _OCR is None:
        import ocr_service

        _OCR = ocr_service
    return _OCR


def _new_block_id() -> str:
    return uuid.uuid4().hex[:12]


def normalize_content(raw_item: RawItem, base_dir: Path) -> NormalizedDoc:
    """将 RawItem 归一化为有序块 NormalizedDoc。

    base_dir：assets 相对路径的根目录（knowledge 根），用于定位本地图片。
    """
    base_dir = Path(base_dir)
    blocks: list[Block] = []
    last_text_id = ""

    if raw_item.raw_text and raw_item.raw_text.strip():
        tb = TextBlock(block_id=_new_block_id(), text=raw_item.raw_text.strip())
        blocks.append(tb)
        last_text_id = tb.block_id

    for rel in raw_item.image_assets:
        img_path = base_dir / rel
        if not img_path.exists():
            continue
        res = _get_ocr().recognize(str(img_path))
        ib = ImageBlock(
            block_id=_new_block_id(),
            asset_id=img_path.stem,
            ocr_text=res.ocr_text,
            ocr_conf=res.avg_confidence,
            img_kind=res.kind,
            phash="",  # phash 由去重工具补，本期 normalize 不计算
            anchor_block_id=last_text_id,
        )
        blocks.append(ib)

    return NormalizedDoc(
        doc_id=raw_item.raw_id,
        source_type=raw_item.entry_type.value,
        contributor=raw_item.contributor,
        timestamp=raw_item.timestamp,
        blocks=blocks,
    )
