# -*- coding: utf-8 -*-
"""extractable_judge：B→A 可提炼判定（L4 门控前置）。

契约锚定《审核Agent方案》§8.3 与工具清单（line 492）：
  日报与临时库碎片进入审核时，先判定 should_extract 布尔值与理由——
  内容含可复用的「问题—方案」结构时才继续提炼并写入日报 derived_experiences；
  纯过程记录、无经验价值者不产卡片，仅在日报内标注。
  该判定为轻量单轮调用，可与提炼合并为一次请求的两个输出段。

实现：调 llm_client.call_llm（scene=aux）以 ExtractableResult 为 schema 做轻量单轮判定，
  含置信门控（confidence < 0.5 保守不提炼）。LLM 不可用 / 内容为空 / 低置信均降级为
  should_extract=False，daily-report-agent 据此跳过提炼、仅在日报内标注 reason，安全不崩。

进程内调用：from mcp_tools.extractable import extractable_judge, ExtractableResult
（暂未注册为 MCP 工具；待 daily-report-agent 接入时由 mcp_server.py 统一注册。）
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class ExtractableResult(BaseModel):
    should_extract: bool = Field(description="是否可提炼为 A 类经验候选")
    reason: str = Field(description="判定理由，供日报内标注与用户解释")
    confidence: float = Field(0.0, ge=0.0, le=1.0, description="判定置信度 0~1，供门控使用")


def extractable_judge(text: str, context: Optional[dict] = None) -> ExtractableResult:
    """判定一段碎片/日报内容是否可提炼为 A 类经验。

    Args:
        text: 待判定的碎片正文或日报 summary（已脱敏）。
        context: 可选上下文（如来源类型、已有同类经验数等），供真实判定参考。

    Returns:
        ExtractableResult。LLM 不可用或真实逻辑未就绪时降级返回
        should_extract=False，调用方据此跳过提炼、仅在日报标注 reason。
    """
    from llm_client import call_llm, is_configured

    if not text or not text.strip():
        return ExtractableResult(
            should_extract=False, reason="empty_content: 内容为空，无可提炼对象",
            confidence=0.0,
        )

    if not is_configured():
        return ExtractableResult(
            should_extract=False,
            reason="llm_unavailable: LLM 未配置，extractable_judge 降级，暂不提炼",
            confidence=0.0,
        )

    # 真实判定（审核方案 §8.3 轻量单轮调用 + 置信门控）
    ctx = context or {}
    prompt = (
        "你是个人知识库的提炼判定员。判断以下内容是否可提炼为一条可复用的"
        "A 类经验（含清晰的「问题—方案」结构，对未来同类问题有参考价值）。"
        "纯过程记录、流水账、无经验价值的内容应判定为不可提炼。\n\n"
        f"【内容】\n{text}\n"
        + (f"\n【上下文】来源类型={ctx.get('source_type')}，bucket={ctx.get('bucket')}"
           if ctx else "")
    )
    res = call_llm(prompt, response_schema=ExtractableResult, scene="aux")
    if not res.get("available"):
        return ExtractableResult(
            should_extract=False,
            reason=f"llm_degraded: {res.get('message', 'LLM 调用降级，暂不提炼')}",
            confidence=0.0,
        )
    data: ExtractableResult = res["data"]
    if data.confidence < 0.5:   # 置信门控：低置信保守不提炼，避免误发布 A 类候选
        return ExtractableResult(
            should_extract=False,
            reason=f"low_confidence: 判定置信 {data.confidence:.2f} < 0.5，保守不提炼（{data.reason}）",
            confidence=data.confidence,
        )
    return data
