# -*- coding: utf-8 -*-
"""quality_features：对 NormalizedDoc 计算纯统计质量特征向量（无模型调用）。

对齐《审核Agent方案》§7.1 一级「统计质量分」与 §7.2 权威初判。
仅用确定性统计：长度、信息密度、代码/列表/表格占比、OCR 置信、来源权威信号。
quality_score 为各特征加权汇总，供后续路由与排序使用。
"""
from __future__ import annotations

import math
import re

from models import ImageBlock, NormalizedDoc, QualityFeatures, TextBlock

_CODE_FENCE = re.compile(r"```")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$", re.M)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$", re.M)
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[\.、])\s+\S", re.M)


def quality_features(doc: NormalizedDoc, meta: dict | None = None) -> QualityFeatures:
    """meta 可携带 accepted / answer_score 等来源权威信号（来自 frontmatter）。"""
    meta = meta or {}
    text = doc.plain_text()
    f = QualityFeatures()
    f.char_count = len(text)

    # 代码块统计
    fences = _CODE_FENCE.findall(text)
    f.code_block_count = len(fences) // 2
    code_chars = sum(len(blk) for blk in _CODE_FENCE.split(text)[1::2]) if f.code_block_count else 0
    f.code_ratio = round(code_chars / f.char_count, 3) if f.char_count else 0.0

    # 列表 / 表格
    f.list_item_count = len(_LIST_ITEM.findall(text))
    f.table_count = len(_TABLE_SEP.findall(text))

    # 图片块统计
    imgs = [b for b in doc.blocks if isinstance(b, ImageBlock)]
    f.image_count = len(imgs)
    if imgs:
        confs = [b.ocr_conf for b in imgs if b.ocr_conf > 0]
        f.avg_ocr_conf = round(sum(confs) / len(confs), 3) if confs else 0.0

    # 字段完整度：文本块有内容 / 图片有 OCR
    total_blocks = len(doc.blocks)
    if total_blocks:
        filled = 0
        for b in doc.blocks:
            if isinstance(b, TextBlock) and b.text.strip():
                filled += 1
            elif isinstance(b, ImageBlock) and b.ocr_text.strip():
                filled += 1
        f.field_completeness = round(filled / total_blocks, 3)

    # 信息密度：非空白字符占比
    non_ws = len(re.sub(r"\s+", "", text))
    f.info_density = round(non_ws / f.char_count, 3) if f.char_count else 0.0

    # 来源权威信号
    accepted = meta.get("accepted")
    if isinstance(accepted, str):
        f.has_accepted = accepted.strip().lower() in ("true", "1", "yes", "y")
    else:
        f.has_accepted = bool(accepted)
    score = meta.get("answer_score")
    f.answer_score = float(score) if isinstance(score, (int, float)) else 0.0

    # ---- 汇总质量分 0~1：对数饱和 + 递减收益 + 低质惩罚 ----
    # 旧公式 6 项中 5 项对典型技术长答案恒满分（400 字封顶 / 代码 2 块封顶 / 列表 3 项封顶 /
    # 字段完整=1），导致 p50≈0.974、区分度丧失。此处用饱和更慢的非线性映射 + 更严的
    # 密度/权威基线 + 结构缺失惩罚，把典型卡摊到 0.45~0.80，短/差卡压到 0.3~0.45。
    len_score = min(1.0, math.log1p(f.char_count) / math.log1p(5000.0))
    code_score = 1.0 - math.exp(-f.code_block_count / 3.0)
    list_score = 1.0 - math.exp(-f.list_item_count / 4.0)
    table_score = 1.0 - math.exp(-f.table_count / 2.0)
    struct_score = 0.5 * code_score + 0.3 * list_score + 0.2 * table_score
    density_score = max(0.0, min(1.0, (f.info_density - 0.7) / 0.3))
    auth_score = 0.7 if f.has_accepted else min(0.6, f.answer_score / 15.0)

    base = (0.35 * len_score + 0.25 * struct_score + 0.15 * density_score
            + 0.05 * f.field_completeness + 0.20 * auth_score)

    # 低质惩罚：过短 / 纯链接 / 重复行 / 无任何结构
    penalty = 0.0
    if f.char_count < 80:
        penalty += 0.15
    elif f.char_count < 300:
        penalty += 0.05
    no_url = re.sub(r"https?://\S+", "", text)
    if f.char_count and len(re.sub(r"\s+", "", no_url)) / f.char_count < 0.5:
        penalty += 0.20
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 8]
    if lines:
        from collections import Counter
        if Counter(lines).most_common(1)[0][1] >= 3:
            penalty += 0.10
    if f.code_block_count == 0 and f.list_item_count == 0 and f.table_count == 0:
        penalty += 0.05

    f.quality_score = round(max(0.0, min(1.0, base - penalty)), 3)
    return f
