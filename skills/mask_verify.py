# -*- coding: utf-8 -*-
"""mask_verify Skill：脱敏质量双向校验（脱敏分支触发）。

对齐《审核Agent方案》（line 231）与 §12.2 Skill 契约：
  - 对脱敏前后文本分别计算 embedding 余弦相似度：相似度过低 → 脱敏过度（语义受损）；
    仍有敏感命中 → 脱敏不足。输出脱敏质量分 + 过度/不足判定。
  - 确定性部分（cosine）零成本可独立运行；LLM 部分做语义级残留敏感校验。
  - 降级：embedder 与 LLM 均不可用时退化为字符比例启发式，suggested_state=pending_llm_mask，
    不阻塞脱敏分支主链路（rule_mask 的确定性结果仍生效）。
"""
from __future__ import annotations

import difflib
from typing import Any, Optional

from pydantic import BaseModel, Field

from skills.base import Skill

_OVER_THRESHOLD = 0.6   # cosine 低于此 → 判定脱敏过度（知识语义受损）
_CHAR_RATIO_FLOOR = 0.5  # embedder 不可用时，字符比例低于此 → 疑似过度

_MASK_VERIFY_SYSTEM = (
    "你是个人知识库的脱敏校验员。给定脱敏前原文与脱敏后文本，判断："
    "1) 是否存在残留的敏感信息（PII、密钥、客户名、内部代号、手机号、邮箱等未脱敏内容）；"
    "2) 脱敏是否过度（关键知识语义被破坏，导致方案不可读）。"
    "只报告有证据的问题，给出 0~1 的脱敏质量分（1=完好）。"
)

_MASK_VERIFY_PROMPT = (
    "请校验以下脱敏质量：\n\n【脱敏前】\n{original}\n\n【脱敏后】\n{masked}\n"
)


class MaskVerifyResult(BaseModel):
    quality_score: float = Field(1.0, ge=0.0, le=1.0, description="脱敏质量分 0~1")
    over_masked: bool = Field(False, description="是否脱敏过度（语义受损）")
    under_masked: bool = Field(False, description="是否脱敏不足（残留敏感）")
    residual_hits: list[str] = Field(default_factory=list, description="残留敏感片段")
    detail: str = Field("", description="判定说明")
    pass_: bool = Field(True, alias="pass", description="是否通过（无过度/不足）")


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


class MaskVerifySkill(Skill):
    name = "mask_verify"
    scene = "mask"   # 降级时 suggested_state=pending_llm_mask

    def run(self, original_text: str, masked_text: str,
            risk_categories: Optional[list[str]] = None) -> dict[str, Any]:
        if not (original_text or "").strip() or not (masked_text or "").strip():
            return {
                "available": False, "status": "empty_input",
                "suggested_state": "skip_llm",
                "message": "脱敏前后文本为空，无需校验",
            }

        # ---- 确定性：embedding 余弦判过度（embedder 不可用则字符比例降级）----
        cos = None
        try:
            from embedding import get_embedder
            emb = get_embedder()
            if emb.is_available():
                vo = emb.embed_one(original_text)
                vm = emb.embed_one(masked_text)
                if vo is not None and vm is not None:
                    cos = _cosine(vo, vm)
        except Exception:   # noqa: BLE001 — embedder 故障不阻塞
            cos = None
        char_ratio = (len(masked_text) / len(original_text)) if original_text else 1.0
        over_by_cosine = cos is not None and cos < _OVER_THRESHOLD
        over_by_char = cos is None and char_ratio < _CHAR_RATIO_FLOOR
        over_deterministic = over_by_cosine or over_by_char

        # ---- LLM 语义级校验（残留敏感 + 质量分）----
        prompt = _MASK_VERIFY_PROMPT.format(
            original=original_text, masked=masked_text)
        res = self._llm(prompt, schema=MaskVerifyResult, system=_MASK_VERIFY_SYSTEM)

        if not res.get("available"):
            # LLM 降级：仅用确定性过度信号，不足无法判定（保守标 pending）
            quality = cos if cos is not None else (0.5 if over_by_char else 0.8)
            return {
                "available": False,
                "status": res.get("status", "llm_unavailable"),
                "suggested_state": res.get("suggested_state", "pending_llm_mask"),
                "message": res.get("message", ""),
                "quality_score": round(quality, 3),
                "over_masked": over_deterministic,
                "under_masked": False,
                "residual_hits": [],
                "cosine": round(cos, 3) if cos is not None else None,
                "char_ratio": round(char_ratio, 3),
            }

        data: MaskVerifyResult = res["data"]
        over_masked = bool(data.over_masked) or over_deterministic
        under_masked = bool(data.under_masked) or bool(data.residual_hits)
        return {
            "available": True,
            "quality_score": data.quality_score,
            "over_masked": over_masked,
            "under_masked": under_masked,
            "residual_hits": data.residual_hits,
            "detail": data.detail,
            "pass": data.pass_ and not over_masked and not under_masked,
            "cosine": round(cos, 3) if cos is not None else None,
            "char_ratio": round(char_ratio, 3),
            "usage": res.get("usage", {}),
        }
