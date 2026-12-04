# -*- coding: utf-8 -*-
"""贝叶斯 Beta 置信度 + 三路排序融合（审核 Agent 核心质量链路）。

口径完全对齐：
  - 《整体骨架脉络》附录 D.3（先验均值 c / Beta 参数 / 排序分）
  - 《质量溯源与状态机方案》§3.2~§3.4（后验更新 / 证据充分度 / 权威升降）

全部确定性计算，不调 LLM。反馈入口 apply_feedback 写库即重算，保证排序实时。
"""
from __future__ import annotations

import math
import time
from datetime import datetime
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from models import Classification, QualityFeatures, TemplateCardDraft
    from storage import KnowledgeStore

# ---- 先验均值 c 的四因子权重（source 权重最高；quality 提供连续方差）----
_W1 = 0.20   # text_completeness
_W2 = 0.40   # source_authority
_W3 = 0.15   # structure_match
_W4 = 0.25   # quality_score（统计质量分，连续、有区分度）
_KAPPA = 4   # Beta 先验虚拟证据量

# ---- c 的下限：保证官方 / 高等级不被文本特征拉低（与冷启动基线对齐）----
BASE_CONF = {
    "L0": 1.0,   # 官方锁定
    "L1": 0.7,
    "L2": 0.5,
    "L3": 0.4,   # 个人贡献冷启动基线
    "L4": 0.25,  # AI 生成未验证
}

# ---- source_authority 按来源类型映射（覆盖全部入口，先验不依赖反馈）----
# 公开爬取 QA 再按 accepted / answer_score 细分（见 _qa_authority）
_SOURCE_AUTHORITY = {
    "official": 1.0,    # 官方文档 / 规范 / SOP / 合规
    "qa_accepted": 0.8,  # 公开爬取 QA（采纳或高赞）
    "qa_unaccepted": 0.4,
    "daily_b": 0.4,      # 日报 / B 类个人经历
    "review_c": 0.4,     # C 类业务回顾
    "ai_gen": 0.25,      # AI 提炼 / 生成未确认
}

# 哪些 source_name 前缀属于官方文档来源（对齐 taxonomy.AUTHORITY_EXACT/PREFIX）
_OFFICIAL_PREFIXES = ("aliyun_", "huawei_", "official_")


def _source_kind(draft: "TemplateCardDraft") -> str:
    """判定来源类型，用于 source_authority 映射。"""
    name = (draft.source_name or "").lower()
    if name.startswith(_OFFICIAL_PREFIXES):
        return "official"
    # 公开爬取 QA 类（cnblogs_qa / aliyun_ask / stackexchange 等）
    if "qa" in name or "ask" in name or "stack" in name or name == "":
        return _qa_authority(draft)
    if "daily" in name or "日报" in name:
        return "daily_b"
    if "review" in name or "回顾" in name:
        return "review_c"
    if "ai" in name or "提炼" in name:
        return "ai_gen"
    return "qa_unaccepted"


def _qa_authority(draft: "TemplateCardDraft") -> str:
    """公开爬取 QA：accepted=true 或高赞 → 0.8，否则 0.4。"""
    if draft.accepted is True:
        return "qa_accepted"
    score = draft.answer_score or 0.0
    if score >= 3.0:   # 高赞阈值（frontmatter answer_score）
        return "qa_accepted"
    return "qa_unaccepted"


def _source_authority_value(draft: "TemplateCardDraft") -> float:
    """来源权威连续值（0~1），比三档 kind 更能拉开差异。

    设计：先按来源给基线（StackExchange 问答质量高于论坛），再按采纳 + 赞数加成。
    旧实现只有 official / qa_accepted(0.8) / qa_unaccepted(0.4) 三档，
    叠加 text_completeness≈1、structure_match≈0.95，先验 c 只能产出 0.67/0.73 两个值。
    """
    name = (draft.source_name or "").lower()
    score = float(getattr(draft, "answer_score", 0) or 0)
    accepted = getattr(draft, "accepted", None)
    is_accepted = (accepted is True) or score >= 3.0

    if name.startswith(_OFFICIAL_PREFIXES):
        return 1.0
    if "daily" in name or "日报" in name:
        return 0.4
    if "review" in name or "回顾" in name:
        return 0.4
    if "ai" in name or "提炼" in name:
        return 0.25

    # 公开 QA 来源基线（按社区质量差异分层）
    if "stack" in name:
        base = 0.55
    elif "aliyun" in name:
        base = 0.60
    elif "cnblogs" in name:
        base = 0.55
    elif "gitlab" in name or "grafana" in name or "forum" in name:
        base = 0.50
    else:
        base = 0.50

    if is_accepted:
        base += 0.25
    base += min(0.15, score / 20.0)   # 赞数微调（0~0.15）
    return round(min(1.0, base), 3)


def compute_prior_c(qf: Optional["QualityFeatures"],
                    draft: "TemplateCardDraft",
                    cls: "Classification") -> float:
    """审核阶段先验均值 c（确定性，不调 LLM）。

    c = w1·text_completeness + w2·source_authority + w3·structure_match + w4·quality_score
    再与 base_conf(authority_level) 平滑融合（0.7c + 0.3base），既保证高等级不被
    文本特征过度拉低，又不至于把所有卡的差异抹平（旧实现 max() 会把差异抹平）。
    引入 quality_score 是因为 structure_confidence 往往只有 0.9/0.95 两档、
    text_completeness 对长答案恒 1，仅靠前三项会让先验 c 退化为两三个离散值。
    """
    chars = getattr(qf, "char_count", 0) or 0
    # 用实际长度而非「字段完整度」——后者对纯文本 QA 恒为 1，是离散化的元凶之一
    text_comp = min(1.0, chars / 600.0) if chars else getattr(qf, "field_completeness", 0.0)
    struct_match = getattr(draft, "structure_confidence", 0.0) or 0.0
    src_auth = _source_authority_value(draft)
    quality = float(getattr(qf, "quality_score", 0.0) or 0.0)
    c = _W1 * text_comp + _W2 * src_auth + _W3 * struct_match + _W4 * quality
    base = BASE_CONF.get(cls.authority_level, 0.4)
    return round(0.7 * c + 0.3 * base, 4)


def backfill_c_from_quality(quality_score: float, authority_level: str,
                            accepted: Optional[bool]) -> float:
    """存量卡回填 c：三因子原始输入已不可得，用 quality_score 近似 + 权威下限兜底。"""
    c = quality_score or 0.4
    if accepted is True:
        c = max(c, 0.7)
    base = BASE_CONF.get(authority_level, 0.4)
    return round(max(c, base), 4)


def beta_posterior(c: float, solved: int = 0, unsolved: int = 0,
                   kappa: int = _KAPPA) -> tuple[float, float, float, float]:
    """Beta 先验→后验，返回 (alpha, beta, posterior_mean, posterior_variance)。

    先验参数取 α₀=κ·c、β₀=κ·(1−c)（文档 §3.2 的 +1 会使均值偏离 c，
    与「无反馈不惩罚、退化为先验 c」的硬约束矛盾，故不采用 +1）。
    无反馈（solved=unsolved=0）时后验均值精确等于先验 c，含边界 c∈{0,1}：
    beta=0 时均值=α/α=1=c、方差=0（官方卡「完全确定」），有负反馈后 beta 被
    unsolved 修正为正，仍可正常更新。
    """
    alpha0 = kappa * c
    beta0 = kappa * (1.0 - c)
    alpha = alpha0 + solved
    beta = beta0 + unsolved
    total = alpha + beta
    mean = alpha / total if total > 0 else c
    var = (alpha * beta) / (total * total * (total + 1)) if total > 0 else 0.0
    return round(alpha, 4), round(beta, 4), round(mean, 4), round(var, 6)


def freshness_factor(contributed_at, half_life_days: float = 365.0) -> float:
    """时效乘子：exp(-age_days / half_life)，未来/缺失时间按 1.0。"""
    if not contributed_at:
        return 1.0
    try:
        if isinstance(contributed_at, (int, float)):
            ts = float(contributed_at)
        else:
            s = str(contributed_at).strip().replace("Z", "+00:00")
            ts = datetime.fromisoformat(s).timestamp()
    except Exception:
        return 1.0
    age_days = (time.time() - ts) / 86400.0
    if age_days <= 0:
        return 1.0
    return round(math.exp(-age_days / half_life_days), 4)


def final_score(relevance: float, confidence: float,
                corroboration: float = 1.0, disputed: bool = False,
                freshness: float = 1.0) -> float:
    """排序融合：relevance × confidence × corroboration × freshness × dispute。

    disputed → dispute_factor=0.75（降权但保留可召回，避免争议经验被完全埋没）。
    检索侧调用：relevance 为查询相似度，其余取卡片字段。
    freshness 默认 1.0（向后兼容），由调用方按卡片时间传入。
    """
    dispute = 0.75 if disputed else 1.0
    return round(relevance * confidence * corroboration * freshness * dispute, 6)


# ---- 权威等级 L0-L4 升降（质量溯源 §3.4 规则表，简化实现）----
def authority_from_posterior(current_level: str, mean: float,
                             verify_count: int) -> str:
    """根据后验均值 + 验证次数判定权威等级升降。L0 锁定。"""
    if current_level == "L0":
        return "L0"   # 官方锁定，不参与自动升降
    solved_rate_threshold_up = 0.70
    solved_rate_threshold_down1 = 0.50
    solved_rate_threshold_down2 = 0.40
    if current_level == "L3" and verify_count >= 3:
        return "L2"
    if current_level == "L2":
        if mean >= solved_rate_threshold_up and verify_count >= 5:
            return "L1"
        if mean < solved_rate_threshold_down2:
            return "L3"
    if current_level == "L1" and mean < solved_rate_threshold_down1:
        return "L2"
    if current_level == "L4" and verify_count >= 3 and mean >= 0.5:
        return "L3"   # AI 生成经人工确认/验证后上调
    return current_level


def apply_feedback(store: "KnowledgeStore", card_id: str, solved: bool,
                   scene: str = "", user_id: str = "") -> Optional[dict]:
    """反馈事件入口：更新 solved/unsolved → 重算 Beta 后验 → 重算权威等级 → 写库。

    写入即重算（质量溯源 §3.5 回填闭环），保证排序实时反映最新验证。
    防刷：同一 (user, card, scene, type) 24h 内去重（窗口内已记录则跳过）。
    返回更新后的质量摘要 dict，或 None（卡片不存在 / 防刷跳过）。
    """
    card = store.get_card(card_id)
    if card is None:
        return None
    ftype = "solved" if solved else "unsolved"
    # 防刷：24h 窗口去重
    if store.is_feedback_duplicate(card_id, ftype, scene, user_id):
        return None
    store.record_feedback_event(card_id, ftype, scene, user_id)

    new_solved = card.solved + (1 if solved else 0)
    new_unsolved = card.unsolved + (0 if solved else 1)
    c = card.confidence or backfill_c_from_quality(
        card.quality_score, card.authority_level, card.accepted)
    alpha, beta, mean, var = beta_posterior(c, new_solved, new_unsolved)
    verify_count = card.verify_count + 1
    new_level = authority_from_posterior(card.authority_level, mean, verify_count)
    now = time.time()
    store.update_card_quality(card_id, {
        "solved": new_solved,
        "unsolved": new_unsolved,
        "alpha": alpha,
        "beta": beta,
        "posterior_mean": mean,
        "posterior_var": var,
        "verify_count": verify_count,
        "last_verified_at": now,
        "authority_level": new_level,
        "updated_at": now,
    })
    return {
        "card_id": card_id, "solved": new_solved, "unsolved": new_unsolved,
        "posterior_mean": mean, "posterior_var": var,
        "authority_level": new_level, "verify_count": verify_count,
    }
