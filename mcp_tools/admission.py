# -*- coding: utf-8 -*-
"""admission_decide：硬门裁决（纯规则，无 LLM 参与）。

对齐《审核Agent方案》§五 / §十：
  高危 → 隔离区（isolate，终止，不调 LLM）
  中危 → 强制脱敏分支（mask_required）
  无命中 → 正常放行（admit）
"""
from __future__ import annotations

from models import Admission, RiskHit, RiskLevel


def admission_decide(hits: list[RiskHit]) -> Admission:
    if any(h.level == RiskLevel.HIGH for h in hits):
        return Admission.ISOLATE
    if any(h.level == RiskLevel.MEDIUM for h in hits):
        return Admission.MASK_REQUIRED
    return Admission.ADMIT
