# -*- coding: utf-8 -*-
"""card_critic Skill：rubric 批判复核（批判者角色，仅低置信残差项触发）。

对齐《审核Agent方案》§8.2 与 §12.2 Skill 契约：
  生成器（card_refine）产出卡片后，批判者持固定 rubric 逐条挑错；
  硬伤（blocking）退回生成器修订，最多两轮；最终缺陷清单落库留痕。

设计决策（用户确认）：critic 不篡改贝叶斯 alpha/beta，仅产出缺陷清单；
blocking 缺陷将卡片标 disputed（dispute_factor=0.5 压低排序），非阻断缺陷留痕。

降级契约同 base.Skill：LLM 不可用时 _llm 返回 available=False + suggested_state，
直接透传，不阻塞确定性链路。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from skills.base import Skill

_RUBRIC = [
    ("问题明确性", "问题 / 场景是否清晰可定位，是否存在歧义或指代不明"),
    ("方案可操作性", "是否给出可执行步骤，而非空泛结论或只给方向不给做法"),
    ("逻辑连贯性", "因果是否成立，问题—根因—方案之间有无断裂或跳步"),
    ("无依据断言", "是否存在原文未支持的断言、编造数据或虚构出处"),
    ("残留敏感信息", "是否残留 PII、密钥、客户名、内部代号等未脱敏内容"),
]

_CRITIC_SYSTEM = (
    "你是个人知识库的质量批判者，职责是对一张知识卡片做 rubric 逐条挑错，"
    "只报告有原文证据的缺陷，不做改写。每条缺陷给出 rubric_item、evidence "
    "（引用卡片原文片段）、blocking（是否为必须退回修订的硬伤）。"
    "硬伤判定：问题不清、方案不可操作、逻辑断裂、无依据断言、残留敏感信息。"
    "score 为 0~1 的卡片质量分（无硬伤且缺陷少则高分）；pass 表示是否可直接采纳。"
)

_CRITIC_PROMPT = (
    "请对以下知识卡片做 rubric 批判：\n\n"
    "【问题】{question}\n【方案】{solution}\n【要点】{key_points}\n\n"
    "rubric 清单：\n" + "\n".join(f"- {name}：{desc}" for name, desc in _RUBRIC)
)


class CriticDefect(BaseModel):
    rubric_item: str = Field(..., description="命中的 rubric 项名称")
    evidence: str = Field("", description="缺陷证据，引用卡片原文片段")
    blocking: bool = Field(False, description="是否为必须退回修订的硬伤")


class CriticResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    defects: list[CriticDefect] = Field(default_factory=list)
    score: float = Field(1.0, ge=0.0, le=1.0, description="卡片质量分 0~1")
    pass_: bool = Field(True, alias="pass",
                        description="是否可直接采纳（无硬伤）")
    sensitive_residual: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class CardCriticSkill(Skill):
    name = "card_critic"
    scene = "aux"   # 降级时 suggested_state=skip_llm，不阻塞主链路

    def run(self, question: str = "", solution: str = "",
            key_points: list[str] | None = None) -> dict[str, Any]:
        text = (question or "") + "\n" + (solution or "")
        if not text.strip():
            return {
                "available": False, "status": "empty_input",
                "suggested_state": "skip_llm",
                "message": "卡片内容为空，无需批判",
            }
        prompt = _CRITIC_PROMPT.format(
            question=question or "(空)", solution=solution or "(空)",
            key_points="；".join(key_points or []) or "(无)",
        )
        res = self._llm(prompt, schema=CriticResult, system=_CRITIC_SYSTEM)
        if not res.get("available"):
            return res   # 降级透传（含 suggested_state）
        data: CriticResult = res["data"]
        return {
            "available": True,
            "defects": [d.model_dump() for d in data.defects],
            "score": data.score,
            "pass": data.pass_,
            "sensitive_residual": data.sensitive_residual,
            "warnings": data.warnings,
            "usage": res.get("usage", {}),
        }
