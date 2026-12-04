# -*- coding: utf-8 -*-
"""rule_mask：对 guardrail 命中项执行确定性脱敏替换。

对齐《审核Agent方案》§5.2：替换动作可复现、可审计，输出脱敏文本 + 替换记录。
掩码规则按 category 分派：
  - PII：保留首尾若干位，中间打码（手机 138****5678、身份证 1101**********1234）
  - 密钥 / 高熵：一律 [REDACTED]
  - 注入：替换为 [STRIPPED]（剥离可疑指令片段）
  - 未知 category：保守打码 [MASKED]
"""
from __future__ import annotations

from models import MaskReplacement, MaskResult, RiskHit


def _mask_phone(s: str) -> str:
    return s[:3] + "****" + s[-4:] if len(s) >= 7 else "***"


def _mask_id_card(s: str) -> str:
    return s[:4] + "**********" + s[-4:] if len(s) >= 8 else "***"


def _mask_email(s: str) -> str:
    if "@" not in s:
        return "***@***"
    name, dom = s.split("@", 1)
    if len(name) <= 1:
        return name + "***@" + dom
    return name[0] + "***" + name[-1] + "@" + dom


def _mask_bank_card(s: str) -> str:
    return "****" + s[-4:] if len(s) >= 4 else "***"


_MASKERS = {
    "pii_phone": _mask_phone,
    "pii_id_card": _mask_id_card,
    "pii_email": _mask_email,
    "pii_bank_card": _mask_bank_card,
}


def _mask_for(hit: RiskHit) -> str:
    cat = hit.category
    if cat in _MASKERS:
        return _MASKERS[cat](hit.matched)
    if cat.startswith("secret"):
        return "[REDACTED]"
    if cat.startswith("inj"):
        return "[STRIPPED]"
    return "[MASKED]"


def rule_mask(text: str, hits: list[RiskHit]) -> MaskResult:
    """按命中 span 从后往前替换，避免位置偏移错乱。无命中返回原文。"""
    if not text or not hits:
        return MaskResult(masked_text=text, replacements=[])

    # 仅取有合法 span 的命中，按 start 降序替换
    valid = [h for h in hits if len(h.span) == 2 and h.span[1] > h.span[0]]
    valid.sort(key=lambda h: h.span[0], reverse=True)

    masked = text
    replacements: list[MaskReplacement] = []
    for h in valid:
        start, end = h.span
        if start < 0 or end > len(masked):
            continue
        original = masked[start:end]
        masked_str = _mask_for(h)
        masked = masked[:start] + masked_str + masked[end:]
        replacements.append(MaskReplacement(
            category=h.category, original=original, masked=masked_str, span=[start, end],
        ))
    # replacements 记录顺序为正向（start 升序），便于审计阅读
    replacements.reverse()
    return MaskResult(masked_text=masked, replacements=replacements)
