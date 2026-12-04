# -*- coding: utf-8 -*-
"""检索融合重排：把语义召回与 BM25 召回合成统一 0~1 relevance，再做三路融合 + 可解释 breakdown。

对齐经验：
  - 统一 score 量纲：relevance 始终归一化到 0~1，与 min_score 阈值同域。
  - 重排输出依据：每条结果附 score_breakdown（各因子 + 来源秩），排序可解释。
  - 召回优先：min_score 默认 0（不过滤）；>0 时按 relevance 过滤，BM25 强命中但语义低分
    的卡片仍可通过（relevance = max(语义, BM25_norm)）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from mcp_tools.confidence import final_score, freshness_factor
from mcp_tools.search_config import SearchConfig

if TYPE_CHECKING:
    from models import CardRecord


def _min_max_norm(hits: list[tuple[str, float]]) -> dict[str, float]:
    """把一列分数线性归一化到 0~1；空/全零返回空 dict。"""
    if not hits:
        return {}
    vals = [s for _, s in hits]
    lo, hi = min(vals), max(vals)
    if hi <= lo:
        # 全部相等 → 命中即 1.0，未命中 0
        return {cid: 1.0 for cid, _ in hits}
    return {cid: (s - lo) / (hi - lo) for cid, s in hits}


def _rrf(rank_lists: list[list[str]], k: int) -> dict[str, float]:
    """互反秩融合：score = Σ 1/(k + rank)。rank 从 0 计。"""
    scores: dict[str, float] = {}
    for rl in rank_lists:
        for rank, cid in enumerate(rl):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return scores


def fuse_and_score(
    semantic_hits: list[tuple[str, float]],
    bm25_hits: list[tuple[str, float]],
    cards: dict[str, "CardRecord"],
    config: SearchConfig,
) -> list[dict]:
    """融合两路召回 → 过滤 → 三路融合打分，返回按 final_score 降序的候选结果。

    Params:
      semantic_hits: [(card_id, sim)] sim 已在 0~1，降序。
      bm25_hits: [(card_id, raw_score)] 原始 BM25 分（非负），降序；可为空。
      cards: card_id → CardRecord（仅 published 应在其中，状态过滤也在此再保险）。
      config: SearchConfig。
    Returns:
      list[dict]：每项含 card_id + score_breakdown + relevance + final_score，未截断。
    """
    sim_map = {cid: float(s) for cid, s in semantic_hits}
    bm25_norm = _min_max_norm(bm25_hits)

    sem_rank = [cid for cid, _ in semantic_hits]
    bm25_rank = [cid for cid, _ in bm25_hits]
    rrf = _rrf([sem_rank, bm25_rank], config.rrf_k) if config.fusion_method == "rrf" else {}

    union = set(sim_map) | set(bm25_norm)

    results: list[dict] = []
    for cid in union:
        card = cards.get(cid)
        if not card:
            continue
        # 状态再保险：仅 published 进主检索
        if card.status not in {"published"}:
            continue
        sem = sim_map.get(cid, 0.0)
        bm = bm25_norm.get(cid, 0.0)

        # relevance 统一 0~1
        bm25_eff = 0.0
        if config.fusion_method == "weighted":
            wsum = (config.semantic_weight + config.bm25_weight) or 1.0
            relevance = (config.semantic_weight * sem + config.bm25_weight * bm) / wsum
            bm25_eff = bm
        else:
            # rrf：语义为主信号；BM25 仅作召回补充，其 relevance 贡献封顶，避免弱关键词命中主导排序
            bm25_eff = min(bm, config.bm25_relevance_cap) if bm > 0 else 0.0
            relevance = max(sem, bm25_eff)
        relevance = max(0.0, min(1.0, relevance))

        # min_score 同域过滤（0=不过滤）
        if config.min_score > 0 and relevance < config.min_score:
            continue

        corroboration = card.corroboration_factor or 1.0
        disputed = bool(card.disputed)
        fresh = freshness_factor(
            getattr(card, "contributed_date", None) or getattr(card, "created_at", None))
        fs = final_score(relevance, card.posterior_mean, corroboration,
                         disputed=disputed, freshness=fresh)

        results.append({
            "card_id": cid,
            "relevance": round(relevance, 4),
            "final_score": fs,
            "score_breakdown": {
                "relevance": round(relevance, 4),
                "semantic_sim": round(sem, 4),
                "bm25_norm": round(bm, 4),
                "bm25_eff": round(bm25_eff, 4),
                "confidence": card.posterior_mean,
                "corroboration": corroboration,
                "freshness": fresh,
                "quality_score": getattr(card, "quality_score", None),
                "disputed": disputed,
                "dispute_factor": 0.75 if disputed else 1.0,
                "final_score": fs,
                "fusion": config.fusion_method,
                "rrf_score": round(rrf.get(cid, 0.0), 6),
                "ranks": {
                    "semantic": sem_rank.index(cid) if cid in sem_rank else None,
                    "bm25": bm25_rank.index(cid) if cid in bm25_rank else None,
                },
                "hit_by": [s for s, present in (
                    ("semantic", sem > 0), ("bm25", bm > 0)) if present],
            },
            "_card": card,
            "_rrf": rrf.get(cid, 0.0),
            "_sem": sem,
        })

    # 排序：final_score 降序 → RRF/融合分 → 语义相似度
    results.sort(
        key=lambda x: (x["final_score"], x["_rrf"], x["_sem"]),
        reverse=True,
    )
    return results
