# -*- coding: utf-8 -*-
"""自动归类：入库时一次产出 domain / category / 密级 / 权威初判。

分层优先级链（对齐《整体骨架脉络》附录 E.2，经验 100025816 分层原则）：
  L0  来源硬标识（不调 LLM）：source_name / 部门 → domain、密级、权威初判
  L1  关键词规则（不调 LLM）：tags+question+solution → category（互斥仲裁）
  L2  LLM 精判兜底（仅 L1 并列模糊时调一次）：从锁定枚举选 category
      交叉校验：LLM 选的 category 其关键词必须在文本里出现，否则不信，回退 L1 兜底
  L3  LLM 不可用 / 无信号：category=其他，照常入库可检索（排序靠后），不阻塞

category_method 记录分类来源（source_rule/keyword/llm/default），**不是置信度**；
置信度（回答可信度）是独立的质量维度，由 quality 节点 + 反馈驱动，见附录 D.3。
"""
from __future__ import annotations

import logging
from typing import Optional

from pydantic import BaseModel, Field

from models import QualityFeatures, TemplateCardDraft
from taxonomy import (
    ALL_CATEGORIES, CATEGORY_KEYWORDS, CATEGORY_OTHER, Classification,
    category_candidates, classify_by_keywords, classify_by_keywords_best,
    resolve_authority, resolve_classification, resolve_domain,
)

logger = logging.getLogger(__name__)


class _LlmClassifyOut(BaseModel):
    """L2 LLM 输出 schema：category 必须从锁定枚举里选，禁止自造。"""
    category: str = Field(..., description="一级分类，必须从候选列表中选一个")
    reason: str = Field("", description="选这个分类的简短理由")


def _card_text(draft: TemplateCardDraft) -> str:
    return f"{draft.question} {draft.solution} {' '.join(draft.tags or [])}"


def classify_card(
    draft: TemplateCardDraft,
    quality: Optional[QualityFeatures] = None,
    source_kind: str = "crawl",
    department: str = "",
) -> Classification:
    """L0 + L1 确定性归类（不调 LLM）。返回 Classification，llm_needed 标记是否需 L2 精判。"""
    domain, _ = resolve_domain(draft.source_name, department)
    authority = resolve_authority(draft.source_name)
    classification_lvl = resolve_classification(source_kind)
    text = _card_text(draft)

    res = classify_by_keywords(text, domain)
    if res:
        category, _ = res
        return Classification(
            domain=domain, category=category, category_method="keyword",
            authority_level=authority, classification=classification_lvl,
            llm_needed=False,
        )
    # L1 未命中（并列模糊 或 完全无信号）：用 best 兜底给个候选，标记需 LLM
    best = classify_by_keywords_best(text, domain)
    category = best[0] if best else CATEGORY_OTHER
    return Classification(
        domain=domain, category=category, category_method="default",
        authority_level=authority, classification=classification_lvl,
        llm_needed=best is not None,   # 有候选（并列）才值得调 LLM；完全无信号不浪费配额
        llm_category_candidates=category_candidates(domain),
    )


def _cross_check(category: str, text: str, domain: str) -> bool:
    """交叉校验：LLM 选的 category，其关键词表中至少一个在文本里出现。"""
    if category == CATEGORY_OTHER:
        return True  # 「其他」无需证据
    kws = CATEGORY_KEYWORDS.get(domain, {}).get(category, [])
    hay = text.lower()
    return any(kw.lower() in hay for kw in kws)


def refine_with_llm(cls: Classification, draft: TemplateCardDraft) -> Classification:
    """L2 LLM 精判（仅当 cls.llm_needed 且 LLM 可用时）。失败/校验不过则保持兜底。"""
    if not cls.llm_needed:
        return cls
    try:
        import llm_client
    except Exception:  # noqa: BLE001
        return cls
    if not llm_client.is_configured():
        return cls  # 无 key → 保持 L1 兜底，不阻塞

    text = _card_text(draft)
    candidates = cls.llm_category_candidates or category_candidates(cls.domain)
    # 只把合法候选给 LLM（防御性：即便上游传了脏值也过滤）
    valid = [c for c in candidates if c in ALL_CATEGORIES]
    system = (
        "你是企业知识库的分类器。必须从【候选分类】中为知识选一个最合适的一级分类，"
        "禁止自造候选之外的分类。"
    )
    prompt = (
        f"【候选分类】{valid}\n"
        f"【问题】{draft.question}\n"
        f"【答案】{(draft.solution or '')[:1500]}\n"
        f"【标签】{draft.tags}\n"
        "请输出 JSON：category(候选之一)、reason。"
    )
    out = llm_client.call_structured(prompt, _LlmClassifyOut, system=system, scene="classify")
    if out is None or out.category not in valid:
        return cls  # LLM 失败或自造分类 → 不信，保持兜底
    if not _cross_check(out.category, text, cls.domain):
        # LLM 选了文本里毫无证据的类 → 不信，保持 L1 兜底
        logger.info("classify LLM cross-check failed: chose %r without evidence, keep fallback %r",
                    out.category, cls.category)
        return cls
    return Classification(
        domain=cls.domain, category=out.category, category_method="llm",
        authority_level=cls.authority_level, classification=cls.classification,
        llm_needed=False,
    )
