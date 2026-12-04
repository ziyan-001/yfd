# -*- coding: utf-8 -*-
"""card_refine Skill：把 NormalizedDoc 纯文本投影精炼为结构化知识卡片（生成器角色）。

对齐《审核Agent方案》§8.2（生成器/批判者）与 §8.4 LLM 输出契约：
  prompt 模板 + CardDraft pydantic 输出契约 + 调 call_llm（结构化输出）。
  输出字段覆盖 question/solution/key_points/applicable_scene/topic/tags/
  authority_initial/confidence/confidence_breakdown/sensitive_residual/warnings。

注意（设计决策）：card_refine 产出的 confidence 是 LLM 自评，仅作参考；
主链路的审核初始置信 c 由确定性三因子（confidence.compute_prior_c）计算，
不采用 LLM 自评，避免生成器自评与贝叶斯先验冲突（§8.2：最终置信不由生成器自评）。

LLM 不可用时返回降级（suggested_state=pending_llm_clean），不阻塞主链路。
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from models import NormalizedDoc
from skills.base import Skill

_REFINE_SYSTEM = (
    "你是个人知识库的审核助手（生成器角色）。任务：把用户提供的原始素材"
    "（可能含 OCR 文字）精炼为一张结构化知识卡片，只做摘要与结构化，"
    "不编造原文没有的信息。若素材不足以形成卡片，confidence 置 0、"
    "在 warnings 中说明。输出须严格符合给定 JSON schema。"
)

_REFINE_PROMPT = "请将以下内容精炼为知识卡片：\n\n{text}"


class ConfidenceBreakdown(BaseModel):
    """§8.4：置信三因子拆解（LLM 自评参考，非主置信来源）。"""
    text_completeness: float = Field(0.0, ge=0.0, le=1.0)
    source_authority: float = Field(0.0, ge=0.0, le=1.0)
    structure_match: float = Field(0.0, ge=0.0, le=1.0)


class CardDraft(BaseModel):
    """§8.4 卡片输出契约。problem/keywords 保留以兼容 orchestrator 回填逻辑。"""
    title: str = Field("", description="一句话概括的卡片标题")
    question: str = Field("", description="问题或由内容反推的经验主题")
    problem: str = Field("", description="解决的问题 / 场景（兼容回填，同 question）")
    cause: str = Field("", description="根因分析（无则留空）")
    solution: str = Field("", description="方案正文（markdown）")
    key_points: list[str] = Field(default_factory=list, description="要点 3~8 条")
    keywords: list[str] = Field(default_factory=list, description="检索关键词（兼容回填）")
    applicable_scene: str = Field("", description="适用场景")
    topic: str = Field("", description="主题归类")
    tags: list[str] = Field(default_factory=list, description="归一化标签")
    authority_initial: str = Field("L3", description="权威初判建议 L0~L4")
    confidence: float = Field(0.0, ge=0.0, le=1.0, description="LLM 自评可用置信度（仅参考）")
    confidence_breakdown: ConfidenceBreakdown = Field(default_factory=ConfidenceBreakdown)
    sensitive_residual: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class CardRefineSkill(Skill):
    name = "card_refine"
    scene = "clean"   # 降级时 suggested_state=pending_llm_clean

    def run(self, doc: NormalizedDoc) -> dict:
        text = doc.plain_text()
        if not text.strip():
            return {
                "available": False,
                "status": "empty_input",
                "suggested_state": "skip_llm",
                "message": "纯文本投影为空，无需精炼",
            }
        prompt = _REFINE_PROMPT.format(text=text)
        res = self._llm(prompt, schema=CardDraft, system=_REFINE_SYSTEM)
        if not res.get("available"):
            return res  # 降级契约透传（含 suggested_state=pending_llm_clean）
        draft = res["data"]
        return {
            "available": True,
            "card": draft.model_dump(),
            "usage": res.get("usage", {}),
        }
