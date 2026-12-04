# -*- coding: utf-8 -*-
"""审核编排 Agent：无状态、按固定 DAG 调度，自身不做合规裁决。

对齐《审核Agent方案》§三：合规与确定性逻辑全部下沉到 mcp_tools（不可被提示词绕过），
编排器只负责按主链路 ①~⑩ 顺序调度与结果聚合，每一级均有权终止，且每一级都留痕可回放。

本期已接通全链路（不再是桩）：
  ① normalize   → NormalizedDoc
  ② guardrail   → risk_hits
  ③ admission   → isolate / mask_required / admit
  ④ mask        → 中危脱敏（rule_mask，可复现可审计）
  ⑤ extract     → template_extract（QA 模板直抽，零 LLM）
  ⑥ quality     → quality_features（纯统计质量分）
  ⑦ dedup       → dedup_resolve（比对存储历史，跨批次）
  ⑧ cache       → cache_lookup（hash 精确命中即合并，权威重复信号）
  ⑨ persist     → 落库（合并 / 并列 / 新建）+ 打质量种子
  ⑩ trace       → 决策链全程留痕

LLM 接入点：结构抽取失败（pending 滞留）与图传播模糊区（MID）下沉 LLM，
由 card_refine 等 Skill 补全；未配置 key 时零丢失滞留，不阻塞确定性链路。
"""
from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from models import (
    Admission, CacheResult, DedupDecision, DedupResult, MaskResult,
    NormalizedDoc, PropagateResult, PropagateZone, QualityFeatures, RawItem,
    RiskHit, TemplateCardDraft, TextBlock, TextItem, TraceStep,
)
from mcp_tools import admission, guardrail, normalize
from mcp_tools.cache_lookup import cache_lookup as _cache_lookup
from mcp_tools.classify import classify_card, refine_with_llm
from mcp_tools.dedup import (
    dedup_resolve as _dedup_resolve, semantic_match as _semantic_match, _exact_hash,
)
from mcp_tools.quality_features import quality_features as _quality_features
from mcp_tools.rule_mask import rule_mask as _rule_mask
from mcp_tools.template_extract import template_extract as _template_extract
from mcp_tools.confidence import beta_posterior, compute_prior_c, final_score
from mcp_tools.graph_propagate import graph_propagate
from mcp_tools.cost_calibration import resolve_thresholds
from storage import KnowledgeStore, LIBRARY_SHARED, get_store
from taxonomy import Classification
from embedding import get_embedder
from skills.card_refine import CardRefineSkill
from skills.card_critic import CardCriticSkill
from skills.mask_verify import MaskVerifySkill

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


class ReviewState(TypedDict, total=False):
    raw_item: RawItem
    base_dir: str
    store: KnowledgeStore
    normalized_doc: NormalizedDoc
    risk_hits: list[RiskHit]
    admission: Admission
    mask_result: Optional[MaskResult]
    work_text: str
    draft: TemplateCardDraft
    qnorm: dict                        # Q 规范化结果（raw/clean/norm/status，落库后写旁表）
    quality: QualityFeatures
    classification: Classification
    dedup_result: DedupResult
    cache_result: CacheResult
    cluster_text: str
    query_vec: Optional[list[float]]   # 本条问题的语义向量（dedup L3 / cache / persist 复用）
    propagate_result: Optional[PropagateResult]   # graph_propagate 三区路由结果（必须声明，否则 langgraph 丢弃）
    refined: Optional[dict]            # card_refine 回填结果留痕（必须声明）
    pre_mask_text: Optional[str]       # 脱敏前原文（mask_verify 比对用，必须声明）
    mask_verify_result: Optional[dict] # mask_verify 校验结果留痕（必须声明）
    critic_result: Optional[dict]      # card_critic 批判结果留痕（必须声明）
    summary: dict
    trace: list[TraceStep]
    next_stage: str  # 路由信号：缓存命中→merged，否则 persist（必须声明，否则 langgraph 会丢弃）


# ---- 种子标签规则（供 graph_propagate 传播，对齐 ingest）----
def _seed_label(accepted: Optional[bool], quality_score: float) -> float:
    if accepted is True:
        return 0.85
    if quality_score >= 0.6:
        return 0.6
    if quality_score < 0.3:
        return 0.1
    return 0.4


def _trace(state: ReviewState, stage: str, decision: str, detail: dict | None = None) -> list[TraceStep]:
    step = TraceStep(stage=stage, decision=decision, detail=detail or {})
    return list(state.get("trace", [])) + [step]


def _store(state: ReviewState) -> KnowledgeStore:
    return state.get("store") or get_store()


# ---- 节点：对齐主链路 ①~⑩ ----
def n_normalize(state: ReviewState) -> dict:
    """① normalize_content → NormalizedDoc（含图片 OCR 纯文本投影）"""
    doc = normalize.normalize_content(state["raw_item"], Path(state["base_dir"]))
    text = doc.plain_text()
    summary = {"raw_id": state["raw_item"].raw_id, "persisted": False, "chars": len(text)}
    return {
        "normalized_doc": doc,
        "work_text": text,
        "summary": summary,
        "trace": _trace(state, "normalize", "normalized",
                        {"blocks": len(doc.blocks), "chars": len(text)}),
    }


def n_guardrail(state: ReviewState) -> dict:
    """② guardrail_scan：纯文本投影扫描，命中高危即隔离（不调 LLM）"""
    text = state["work_text"]
    hits = guardrail.guardrail_scan(text)
    summary = state["summary"]
    summary["risk_hits"] = len(hits)
    if hits:
        summary["risk_categories"] = sorted({h.category for h in hits})
    return {
        "risk_hits": hits,
        "summary": summary,
        "trace": _trace(state, "guardrail", "scanned",
                        {"hits": len(hits),
                         "high": sum(1 for h in hits if h.level.value == "high"),
                         "medium": sum(1 for h in hits if h.level.value == "medium")}),
    }


def n_admission(state: ReviewState) -> dict:
    """③ 硬门裁决（纯规则，LLM 无权覆盖）。空/无有效文本 → REJECT 防垃圾卡落库。"""
    text = state.get("work_text") or ""
    if not text.strip():
        adm = Admission.REJECT
    else:
        adm = admission.admission_decide(state["risk_hits"])
    summary = state["summary"]
    summary["admission"] = adm.value
    if adm == Admission.REJECT:
        summary["decision"] = "rejected"
        summary["persisted"] = False
    return {
        "admission": adm,
        "summary": summary,
        "trace": _trace(state, "admission", adm.value,
                        {"risk_count": len(state["risk_hits"]),
                         "chars": len(text.strip())}),
    }


def n_mask(state: ReviewState) -> dict:
    """④ 中危 → rule_mask 确定性脱敏（保留首尾打码 / [REDACTED] / [STRIPPED]）"""
    text = state["work_text"]
    masked = _rule_mask(text, state["risk_hits"])
    summary = state["summary"]
    summary["masked"] = len(masked.replacements)
    return {
        "mask_result": masked,
        "pre_mask_text": text,
        "work_text": masked.masked_text,
        "summary": summary,
        "trace": _trace(state, "mask", "masked",
                        {"replacements": len(masked.replacements),
                         "categories": sorted({r.category for r in masked.replacements})}),
    }


def n_mask_verify(state: ReviewState) -> dict:
    """④.5 脱敏质量双向校验：cosine 判过度 + LLM 语义判残留不足，降级不阻塞。

    对齐设计（line 231）：脱敏前后 cosine 过低 → 过度（语义受损）；
    仍有敏感命中 → 不足。确定性 cosine 零成本可独立运行，LLM 部分做语义残留校验。
    LLM / embedder 均不可用时退化为字符比例启发式，不阻塞脱敏分支主链路。
    """
    mr = state.get("mask_result")
    if mr is None:
        return {"trace": _trace(state, "mask_verify", "skip", {"reason": "no_mask_result"})}
    original = state.get("pre_mask_text") or state["normalized_doc"].plain_text()
    risk_cats = sorted({r.category for r in state.get("risk_hits", [])})
    try:
        res = MaskVerifySkill().run(original, mr.masked_text, risk_cats)
    except Exception as e:
        logger.warning("mask_verify failed: %s", e)
        res = {"available": False, "status": "error", "message": str(e),
               "quality_score": 0.0, "over_masked": False, "under_masked": False}
    summary = state["summary"]
    if res.get("available"):
        decision = ("over" if res.get("over_masked") else
                    "under" if res.get("under_masked") else "pass")
    else:
        decision = res.get("status", "deferred")
    summary["mask_verify"] = decision
    return {
        "mask_verify_result": res,
        "summary": summary,
        "trace": _trace(state, "mask_verify",
                        "verified" if res.get("available") else "deferred",
                        {"quality": res.get("quality_score"),
                         "over": res.get("over_masked"), "under": res.get("under_masked"),
                         "cosine": res.get("cosine")}),
    }


def n_extract(state: ReviewState) -> dict:
    """⑤ template_extract：QA 模板直抽（frontmatter + 问题/答案段），零 LLM。

    优先使用脱敏后的 work_text，修复「模板抽取读未脱敏原文」的旁路（Q 规范化方案 §十五）；
    未走 mask 分支时回退 raw_text。
    """
    raw_text = state.get("work_text") or state["raw_item"].raw_text or ""
    draft = _template_extract(raw_text)
    summary = state["summary"]
    summary["structure_confidence"] = draft.structure_confidence
    summary["extracted"] = draft.extracted
    return {
        "draft": draft,
        "summary": summary,
        "trace": _trace(state, "extract", "extracted" if draft.extracted else "pending",
                        {"structure_confidence": draft.structure_confidence,
                         "accepted": draft.accepted}),
    }


def n_qnorm(state: ReviewState) -> dict:
    """⑤.5 Q 规范化：规则清洗 + LLM 改写 + 确定性校验。

    通过校验时用 question_norm 覆盖 draft.question，使后续去重聚类、向量编码、
    落库字段统一使用规范 Q；失败不阻塞，回退规则清洗结果。
    """
    from mcp_tools.q_normalize import prepare_question

    draft = state["draft"]
    raw_q = (draft.question or "").strip()
    summary = state["summary"]
    if not raw_q:
        return {"trace": _trace(state, "qnorm", "skip", {"reason": "empty_question"})}

    res = prepare_question(raw_q, draft.solution or "", draft.source_name or "")
    if res.get("status") == "normalized" and res.get("question_norm"):
        draft.question = res["question_norm"]
    summary["question_norm"] = res.get("question_norm", "")
    summary["qnorm_status"] = res.get("status", "")
    summary["qnorm_reasons"] = res.get("reasons", [])
    return {
        "draft": draft,
        "qnorm": res,
        "summary": summary,
        "trace": _trace(state, "qnorm", res.get("status", "fallback"),
                        {"norm": (res.get("question_norm") or "")[:60],
                         "confidence": res.get("confidence"),
                         "reasons": res.get("reasons", [])}),
    }


def n_quality(state: ReviewState) -> dict:
    """⑥ quality_features：纯统计质量分（长度/密度/代码/列表/完整度/权威）"""
    doc = state["normalized_doc"]
    draft = state["draft"]
    meta = {"accepted": draft.accepted, "answer_score": draft.answer_score}
    qf = _quality_features(doc, meta)
    summary = state["summary"]
    summary["quality_score"] = qf.quality_score
    return {
        "quality": qf,
        "summary": summary,
        "trace": _trace(state, "quality", "scored",
                        {"quality_score": qf.quality_score,
                         "char_count": qf.char_count,
                         "code_ratio": qf.code_ratio}),
    }


def n_classify(state: ReviewState) -> dict:
    """⑥.5 自动归类：L0 来源→domain/密级/权威 + L1 关键词→category；L1 并列模糊时 L2 LLM 精判（无 key 则兜底）。"""
    draft = state["draft"]
    qf = state.get("quality")
    cls = classify_card(draft, qf, source_kind="crawl")
    method_before = cls.category_method
    cls = refine_with_llm(cls, draft)   # 无 key / 失败 / 交叉校验不过 → 保持兜底，不阻塞
    summary = state["summary"]
    summary["domain"] = cls.domain
    summary["category"] = cls.category
    summary["category_method"] = cls.category_method
    summary["authority_level"] = cls.authority_level
    return {
        "classification": cls,
        "summary": summary,
        "trace": _trace(state, "classify", cls.category_method,
                        {"domain": cls.domain, "category": cls.category,
                         "authority": cls.authority_level,
                         "llm_used": cls.category_method == "llm" and method_before != "llm"}),
    }


def n_dedup(state: ReviewState) -> dict:
    """⑦ dedup_resolve：以问题文本为聚类键，比对存储历史（跨批次）"""
    store = _store(state)
    draft = state["draft"]
    cluster_text = draft.question or state["work_text"]
    item = TextItem(
        item_id=state["raw_item"].raw_id, text=cluster_text,
        source_url=draft.source_url or state["raw_item"].source,
    )
    corpus = store.dedup_corpus()
    dr = _dedup_resolve(item, corpus)

    # Level-3：L1/L2 判 NEW 时，用语义近邻兜底抓同题异述（模型不可用则跳过，不阻塞）
    query_vec: Optional[list[float]] = None
    emb_used = False
    try:
        emb = get_embedder()
        if emb.is_available:
            query_vec = emb.embed_one(cluster_text)   # 对称场景：不加检索前缀
    except Exception:
        query_vec = None
    if dr.decision == DedupDecision.NEW and query_vec:
        try:
            knn = store.embedding_knn(query_vec, k=5)
        except Exception:
            knn = []
        match = _semantic_match(knn) if knn else None
        if match:
            best_id, best_sim, decision = match
            matched = store.get_card(best_id)
            base_cluster = (matched.problem_cluster_id if matched
                            else _exact_hash(cluster_text)[:8])
            dr.similarity = round(best_sim, 3)
            dr.level = "embedding"
            if decision == DedupDecision.NEAR_DUP:
                dr.decision = DedupDecision.NEAR_DUP
                dr.duplicate_of = best_id
                dr.problem_cluster_id = base_cluster
                dr.solution_cluster_id = base_cluster
            else:  # SAME_PROBLEM_DIFF_SOL：问题簇归并，解簇独立
                dr.decision = DedupDecision.SAME_PROBLEM_DIFF_SOL
                dr.problem_cluster_id = base_cluster
                dr.solution_cluster_id = _exact_hash(cluster_text)[:8]
            emb_used = True

    summary = state["summary"]
    summary["dedup_decision"] = dr.decision.value
    summary["dedup_similarity"] = dr.similarity
    summary["problem_cluster_id"] = dr.problem_cluster_id
    return {
        "cluster_text": cluster_text,
        "query_vec": query_vec,
        "dedup_result": dr,
        "summary": summary,
        "trace": _trace(state, "dedup", dr.decision.value,
                        {"similarity": dr.similarity, "level": dr.level,
                         "problem_cluster": dr.problem_cluster_id,
                         "corpus_size": len(corpus), "embedding_used": emb_used}),
    }


def n_cache(state: ReviewState) -> dict:
    """⑧ cache_lookup：hash 精确命中 = 同一问题 = 权威重复信号，直接合并不新建卡"""
    store = _store(state)
    # 复用 n_dedup 已算好的 query_vec（同一条问题文本，对称编码），无则传 None → 只走 hash
    cache_hit = _cache_lookup(state["cluster_text"],
                              embedding=state.get("query_vec"), store=store)
    summary = state["summary"]
    if cache_hit.hit:
        summary["decision"] = "merged"
        summary["reused_card_id"] = cache_hit.reused_card_id
        summary["persisted"] = False
        # 登记去重索引备查（不新建卡）
        item = TextItem(
            item_id=state["raw_item"].raw_id, text=state["cluster_text"],
            source_url=state["raw_item"].source,
        )
        store.record_item(item, state["dedup_result"])
        trace = _trace(state, "cache", "merged",
                       {"reused_card_id": cache_hit.reused_card_id,
                        "cache_type": cache_hit.cache_type})
        return {"cache_result": cache_hit, "summary": summary, "trace": trace,
                "next_stage": "merged"}
    return {
        "cache_result": cache_hit,
        "summary": summary,
        "trace": _trace(state, "cache", "miss", {"cache_type": cache_hit.cache_type}),
        "next_stage": "propagate",
    }


def n_propagate(state: ReviewState) -> dict:
    """⑦.5 graph_propagate：全库相似图标签传播 → 三区路由（§7.3）。

    cache miss 后执行。HIGH→采纳直 persist；MID→下沉 LLM + 主动学习选种；
    LOW→疑似垃圾，直接丢弃（不入库、不登记去重索引），仅决策链留痕。
    传播失败不阻塞：降级 MID 走正常链路。
    """
    store = _store(state)
    raw_id = state["raw_item"].raw_id
    cluster_text = state["cluster_text"]
    current = TextItem(
        item_id=raw_id, text=cluster_text,
        source_url=state["raw_item"].source, label=None,
    )
    corpus = store.items_with_labels() + [current]
    high, low = resolve_thresholds()   # §7.4 期望成本校准；无校准文件则回退 0.8/0.3
    try:
        results = graph_propagate(corpus, high=high, low=low)
    except Exception as e:  # 传播失败不阻塞主链路
        logger.warning("graph_propagate failed: %s", e)
        results = []
    pr = next((r for r in results if r.item_id == raw_id), None)
    if pr is None:
        pr = PropagateResult(item_id=raw_id, method="fallback", zone=PropagateZone.MID)
    zone = pr.zone
    summary = state["summary"]
    summary["propagate_zone"] = zone.value

    if zone == PropagateZone.LOW:
        summary["decision"] = "rejected"
        summary["persisted"] = False
        return {
            "propagate_result": pr,
            "summary": summary,
            "trace": _trace(state, "propagate", "reject_low",
                            {"zone": zone.value, "confidence": pr.confidence,
                             "tau_high": high, "tau_low": low,
                             "neighbors": pr.neighbor_labels[:3]}),
            "next_stage": "reject",
        }
    # MID：主动学习选种（半置信标签），供后续传播收敛；HIGH 不选种
    if zone == PropagateZone.MID:
        store.seed_set(raw_id, 0.5, source="active_learning")
    return {
        "propagate_result": pr,
        "summary": summary,
        "trace": _trace(state, "propagate", zone.value,
                        {"zone": zone.value, "confidence": pr.confidence,
                         "tau_high": high, "tau_low": low,
                         "neighbors": pr.neighbor_labels[:3],
                         "corpus_size": len(corpus)}),
        "next_stage": "llm_residual",
    }


def n_llm_residual(state: ReviewState) -> dict:
    """⑧.5 LLM 残差队列：抽取失败(pending) 或 传播 MID → 簇级单次 card_refine 回填。

    同问题簇只调一次 LLM（refined_clusters 标记防重复）；LLM 不可用 / 失败则
    零丢失滞留 pending，不阻塞确定性链路。回填只补空白字段，不覆盖已抽取结果。
    """
    store = _store(state)
    draft = state["draft"]
    dr = state["dedup_result"]
    pr = state.get("propagate_result")
    zone = pr.zone if pr else None
    cluster_id = dr.problem_cluster_id
    summary = state["summary"]

    need_refine = (not draft.extracted) or (zone == PropagateZone.MID)
    if not need_refine:
        return {"summary": summary,
                "trace": _trace(state, "llm_residual", "skip",
                                {"reason": "extracted_and_high_zone"}),
                "next_stage": "persist"}
    if store.is_cluster_refined(cluster_id):
        summary["llm_residual"] = "cluster_already_refined"
        return {"summary": summary,
                "trace": _trace(state, "llm_residual", "skip",
                                {"reason": "cluster_already_refined",
                                 "cluster": cluster_id}),
                "next_stage": "persist"}

    try:
        res = CardRefineSkill().run(state["normalized_doc"])
    except Exception as e:
        logger.warning("card_refine failed: %s", e)
        res = {"available": False, "status": "error", "message": str(e)}

    new_draft = draft
    if res.get("available") and res.get("card"):
        card = res["card"]
        updates: dict = {}
        if not new_draft.question and card.get("problem"):
            updates["question"] = card["problem"]
        if not new_draft.solution and card.get("solution"):
            updates["solution"] = card["solution"]
        kws = card.get("keywords") or []
        if kws:
            updates["key_points"] = list(dict.fromkeys((new_draft.key_points or []) + kws))
            updates["tags"] = list(dict.fromkeys((new_draft.tags or []) + kws))
        if updates:
            updates["extracted"] = True
            new_draft = draft.model_copy(update=updates)
        store.mark_cluster_refined(cluster_id, "done", "")
        summary["llm_residual"] = "refined"
        summary["refined_fields"] = list(updates.keys())
    else:
        store.mark_cluster_refined(cluster_id, "skipped", "")
        summary["llm_residual"] = res.get("suggested_state", "pending_llm_clean")

    return {
        "draft": new_draft,
        "refined": res,
        "summary": summary,
        "trace": _trace(state, "llm_residual",
                        "refined" if res.get("available") else "deferred",
                        {"cluster": cluster_id,
                         "available": res.get("available", False),
                         "suggested_state": res.get("suggested_state", "")}),
        "next_stage": "persist",
    }


def n_card_critic(state: ReviewState) -> dict:
    """⑧.6 rubric 批判：仅低置信残差触发；blocking 缺陷标 disputed，不动贝叶斯 alpha/beta。

    触发条件（对齐设计 §8.2）：未抽取 / 传播 MID 模糊区 / 置信 c < 0.5。
    高置信卡片 skip（不耗 LLM 配额）。LLM 降级时零丢失透传，不阻塞 persist。
    critic 不调用 apply_feedback（避免污染用户反馈的信念信道），仅靠 disputed →
    现有 dispute_factor=0.5 压低排序。
    """
    draft = state["draft"]
    pr = state.get("propagate_result")
    qf = state["quality"]
    cls = state.get("classification") or Classification()
    zone = pr.zone if pr else None
    c = compute_prior_c(qf, draft, cls)
    need_critic = (not draft.extracted) or (zone == PropagateZone.MID) or (c < 0.5)
    summary = state["summary"]
    if not need_critic:
        summary["critic"] = "skip"
        return {"summary": summary,
                "trace": _trace(state, "card_critic", "skip",
                                {"reason": "high_confidence", "c": round(c, 3),
                                 "zone": zone.value if zone else ""})}
    if not (draft.question or draft.solution):
        summary["critic"] = "empty"
        return {"summary": summary,
                "trace": _trace(state, "card_critic", "skip", {"reason": "empty_draft"})}
    try:
        res = CardCriticSkill().run(question=draft.question, solution=draft.solution,
                                    key_points=draft.key_points)
    except Exception as e:
        logger.warning("card_critic failed: %s", e)
        res = {"available": False, "status": "error", "message": str(e)}
    defects = (res.get("defects") or []) if res.get("available") else []
    blocking = any(d.get("blocking") for d in defects)
    summary["critic"] = ("blocking" if blocking else
                         "defects" if defects else
                         "pass" if res.get("available") else
                         res.get("suggested_state", "deferred"))
    return {
        "critic_result": res,
        "summary": summary,
        "trace": _trace(state, "card_critic",
                        "blocking" if blocking else ("pass" if res.get("available") else "deferred"),
                        {"c": round(c, 3), "zone": zone.value if zone else "",
                         "defects": len(defects), "blocking": blocking,
                         "score": res.get("score"), "available": res.get("available", False)}),
    }


def n_reject_end(state: ReviewState) -> dict:
    """拒绝终局：不入库、不登记去重索引，仅决策链留痕。

    两种入口：admission REJECT（空/无有效文本）与 propagate LOW（图传播低确定垃圾区）。
    """
    summary = state["summary"]
    summary["decision"] = "rejected"
    summary["persisted"] = False
    if state.get("admission") == Admission.REJECT:
        dec, note = "reject_empty", "内容为空或无有效文本，已拒绝（未入库、不调 LLM）"
    else:
        dec, note = "reject_low", "图传播低确定区，疑似垃圾，已丢弃（未入库）"
    return {
        "summary": summary,
        "trace": _trace(state, "persist", dec, {"note": note}),
    }


def n_persist(state: ReviewState) -> dict:
    """⑨ 落库：按裁决新建 / 并列 + 登记去重索引 + 打质量种子 + 写贝叶斯置信"""
    store = _store(state)
    draft = state["draft"]
    qf = state["quality"]
    dr = state["dedup_result"]
    adm = state["admission"]
    cluster_text = state["cluster_text"]

    # 空内容已在 admission 拦截（REJECT）；此处仅对非空内容落库。未抽取的草稿以
    # pending 滞留，等待 card_refine 回填，属零丢失合法流，不拒绝。
    status = "published" if (adm == Admission.ADMIT and draft.extracted) else "pending"
    cls = state.get("classification") or Classification()
    pr = state.get("propagate_result")
    # 贝叶斯先验 c（三因子加权）+ Beta 后验；无反馈时后验均值 = 先验 c
    c = compute_prior_c(qf, draft, cls)
    alpha, beta, pmean, pvar = beta_posterior(c)
    zone_val = pr.zone.value if pr else ""
    corr = dr.corroboration_factor or 1.0
    # NEW 卡未调 _fill_corroboration → 恒 1.0，该乘子形同虚设。新知识多为独立题簇，
    # 按「同域同类已入库卡数」给领域密度弱佐证（上限 1.25），让该维度产生真实方差。
    if corr <= 1.0:
        try:
            cat = getattr(cls, "category", "") or ""
            dom = getattr(cls, "domain", "") or ""
            n_cat = _store(state).count_category(cat, dom) if cat else 0
            corr = round(min(1.25, 1.0 + 0.1 * math.log1p(max(0, n_cat))), 3)
        except Exception:
            corr = 1.0
    # ---- critic 缺陷 → disputed（不动贝叶斯 alpha/beta，仅 dispute_factor 压低排序）----
    cr = state.get("critic_result")
    critic_defects_json = "[]"
    disputed = False
    if cr and cr.get("available"):
        c_defects = cr.get("defects") or []
        critic_defects_json = json.dumps(c_defects, ensure_ascii=False)
        disputed = any(d.get("blocking") for d in c_defects)
    # ---- mask_verify 留痕（仅记录，不回滚脱敏；过度/不足由后续治理流程处理）----
    mv = state.get("mask_verify_result")
    if mv:
        if mv.get("available"):
            mask_verified = ("over" if mv.get("over_masked") else
                             "under" if mv.get("under_masked") else "pass")
        else:
            mask_verified = mv.get("status", "deferred")
        mask_quality = float(mv.get("quality_score") or 0.0)
    else:
        mask_verified = ""
        mask_quality = 0.0
    fs = final_score(1.0, pmean, corr, disputed=disputed)   # relevance=1 的基线排序分
    decision_chain = json.dumps(
        [t.model_dump() for t in state.get("trace", [])], ensure_ascii=False)
    # 语义向量在事务外计算（模型加载/推理慢，不占事务锁）；失败则跳过，不阻塞落库
    qvec = state.get("query_vec")
    if qvec is None:
        try:
            emb = get_embedder()
            if emb.is_available:
                qvec = emb.embed_one(cluster_text)
        except Exception:
            qvec = None

    # 事务包裹：add_card / record_item / seed_set / embedding_set 同生共死，
    # 任一失败整体回滚，避免卡片已写而索引/种子/向量缺失的不一致态
    item = TextItem(
        item_id=state["raw_item"].raw_id, text=cluster_text,
        source_url=draft.source_url or state["raw_item"].source,
    )
    label = _seed_label(draft.accepted, qf.quality_score)
    with store.transaction(library=LIBRARY_SHARED):
        card_id = store.add_card(
            question=draft.question,
            solution=draft.solution,
            key_points=draft.key_points,
            source_url=draft.source_url,
            source_name=draft.source_name,
            source_type="公开导入",
            contributor_id=(state["raw_item"].contributor or "system"),
            contributed_date=time.strftime("%Y-%m-%d", time.localtime(state["raw_item"].timestamp)),
            origin_report_id="",
            assets=state["raw_item"].image_assets,
            tags=draft.tags,
            accepted=draft.accepted,
            answer_score=draft.answer_score,
            quality_score=qf.quality_score,
            problem_cluster_id=dr.problem_cluster_id,
            solution_cluster_id=dr.solution_cluster_id,
            doc_id=state["normalized_doc"].doc_id,
            status=status,
            normalized_text=cluster_text,
            library=LIBRARY_SHARED,            # 公开爬取 A 类 → 共享库
            domain=cls.domain,
            category=cls.category,
            category_method=cls.category_method,
            classification=cls.classification,
            authority_level=cls.authority_level,
            confidence=c,
            posterior_mean=pmean,
            posterior_var=pvar,
            alpha=alpha,
            beta=beta,
            visibility="public",
            disputed=disputed,
            critic_defects=critic_defects_json,
            mask_verified=mask_verified,
            mask_quality=mask_quality,
            corroboration_factor=corr,
            propagate_zone=zone_val,
            decision_chain=decision_chain,
            commit=False,
        )
        store.record_item(item, dr, commit=False)
        # add_card 内部已写缓存（normalized_hash → card_id），此处无需重复写
        store.seed_set(item.item_id, label, source="rule", commit=False)
        if qvec:
            store.embedding_set(card_id, qvec, library=LIBRARY_SHARED,
                                domain=cls.domain, category=cls.category, commit=False)

    summary = state["summary"]
    summary["card_id"] = card_id
    # Q 规范化结果写旁表（原始/清洗/规范三态并存，可溯源可回滚）；失败不影响主流程
    qn = state.get("qnorm")
    if qn:
        try:
            from question_norm_store import get_question_norm_store
            get_question_norm_store().upsert(
                card_id, qn.get("question_raw", ""), qn.get("question_clean", ""),
                qn.get("question_norm", ""), qn.get("must_keep", []),
                qn.get("confidence", 0.0), qn.get("status", "fallback"),
                qn.get("model", ""),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Q 规范化旁表写入失败（不阻塞）：%s", exc)
    summary["persisted"] = True
    summary["status"] = status
    summary["seed_label"] = label
    summary["confidence"] = pmean
    summary["posterior_var"] = pvar
    summary["propagate_zone"] = zone_val
    summary["final_score"] = fs
    summary["decision"] = ("coexist" if dr.decision == DedupDecision.SAME_PROBLEM_DIFF_SOL
                           else ("new" if dr.decision == DedupDecision.NEW else "merged"))
    return {
        "summary": summary,
        "trace": _trace(state, "persist", summary["decision"],
                        {"card_id": card_id, "status": status,
                         "seed_label": label, "quality_score": qf.quality_score,
                         "confidence": pmean, "posterior_var": pvar,
                         "propagate_zone": zone_val, "final_score": fs}),
    }


def n_isolate_end(state: ReviewState) -> dict:
    """高危隔离终局：不入库，零丢失（登记到 dedup_index 备查）"""
    store = _store(state)
    raw_item = state["raw_item"]
    text = state["work_text"]
    item = TextItem(item_id=raw_item.raw_id, text=text, source_url=raw_item.source)
    dr = DedupResult(
        item_id=raw_item.raw_id, decision=DedupDecision.NEW,
        problem_cluster_id="", solution_cluster_id="",
    )
    store.record_item(item, dr)
    summary = state["summary"]
    summary["decision"] = "isolate"
    summary["persisted"] = False
    return {
        "summary": summary,
        "trace": _trace(state, "persist", "isolate",
                        {"note": "高危命中，不入库，已登记备查"}),
    }


# ---- 路由 ----
def route_after_admission(state: ReviewState) -> str:
    adm = state["admission"]
    if adm == Admission.ISOLATE:
        return "isolate"
    if adm == Admission.MASK_REQUIRED:
        return "mask"
    if adm == Admission.REJECT:
        return "reject"
    return "extract"  # admit 直接进抽取


def route_after_cache(state: ReviewState) -> str:
    return state.get("next_stage") or "propagate"


def route_after_propagate(state: ReviewState) -> str:
    # LOW → reject（丢弃）；HIGH / MID → llm_residual（MID 才实际调 LLM）
    return state.get("next_stage") or "llm_residual"


def build_graph():
    b = StateGraph(ReviewState)
    b.add_node("normalize", n_normalize)
    b.add_node("guardrail", n_guardrail)
    b.add_node("admission", n_admission)
    b.add_node("mask", n_mask)
    b.add_node("mask_verify", n_mask_verify)
    b.add_node("extract", n_extract)
    b.add_node("qnorm", n_qnorm)
    b.add_node("quality", n_quality)
    b.add_node("classify", n_classify)
    b.add_node("dedup", n_dedup)
    b.add_node("cache", n_cache)
    b.add_node("propagate", n_propagate)
    b.add_node("llm_residual", n_llm_residual)
    b.add_node("card_critic", n_card_critic)
    b.add_node("reject_end", n_reject_end)
    b.add_node("persist", n_persist)
    b.add_node("isolate_end", n_isolate_end)

    b.add_edge(START, "normalize")
    b.add_edge("normalize", "guardrail")
    b.add_edge("guardrail", "admission")
    b.add_conditional_edges(
        "admission", route_after_admission,
        {"isolate": "isolate_end", "mask": "mask", "extract": "extract",
         "reject": "reject_end"},
    )
    b.add_edge("mask", "mask_verify")
    b.add_edge("mask_verify", "extract")
    b.add_edge("extract", "qnorm")
    b.add_edge("qnorm", "quality")
    b.add_edge("quality", "classify")
    b.add_edge("classify", "dedup")
    b.add_edge("dedup", "cache")
    b.add_conditional_edges(
        "cache", route_after_cache,
        {"merged": END, "persist": "persist", "propagate": "propagate"},
    )
    b.add_conditional_edges(
        "propagate", route_after_propagate,
        {"reject": "reject_end", "llm_residual": "llm_residual"},
    )
    b.add_edge("llm_residual", "card_critic")
    b.add_edge("card_critic", "persist")
    b.add_edge("reject_end", END)
    b.add_edge("persist", END)
    b.add_edge("isolate_end", END)
    return b.compile()


_graph = None


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


def review(raw_item: RawItem, base_dir: str | Path,
           store: Optional[KnowledgeStore] = None) -> ReviewState:
    """便捷入口：跑完整条审核 DAG，返回最终状态（含决策链留痕与落库摘要）。

    顶层异常兜底（对齐设计 §11 降级模式）：任一节点未捕获异常不向上抛，
    返回带 error 字段的状态 + trace，保证批量 ingest 不被单条中断。
    """
    try:
        return get_graph().invoke({
            "raw_item": raw_item,
            "base_dir": str(base_dir),
            "store": store,
            "trace": [],
        })
    except Exception as e:
        logger.exception("review failed for raw_id=%s", raw_item.raw_id)
        err = f"{type(e).__name__}: {e}"
        return {
            "raw_item": raw_item,
            "base_dir": str(base_dir),
            "store": store,
            "summary": {"raw_id": raw_item.raw_id, "persisted": False,
                        "decision": "error", "error": err},
            "trace": [TraceStep(stage="review", decision="error",
                                detail={"error": err})],
        }


def refine_pending_cards(store: Optional[KnowledgeStore] = None,
                         limit: Optional[int] = None) -> dict:
    """批处理回填存量 pending 卡：按问题簇分组，每簇只调一次 card_refine。

    LLM 不可用时标记 skipped（不阻塞；is_cluster_refined 仅认 done，配置 key 后
    重跑可重试）。回填到 question/solution 后将 status 升为 published。
    """
    store = store or get_store()
    conn = store._card_conn(LIBRARY_SHARED)
    rows = conn.execute(
        "SELECT card_id, problem_cluster_id, question, solution, doc_id"
        " FROM cards WHERE status='pending'"
    ).fetchall()
    seen: set[str] = set()
    stats = {"cards": len(rows), "clusters": 0,
             "refined": 0, "skipped": 0, "errors": 0}
    for r in rows:
        cid = r["card_id"]
        cluster = r["problem_cluster_id"] or cid
        if cluster in seen:
            continue
        seen.add(cluster)
        if store.is_cluster_refined(cluster):   # done 的簇不重复调 LLM
            continue
        stats["clusters"] += 1
        text = (r["question"] or "") + "\n" + (r["solution"] or "")
        doc = NormalizedDoc(
            doc_id=r["doc_id"] or cid,
            blocks=[TextBlock(text=text)] if text.strip() else [],
        )
        try:
            res = CardRefineSkill().run(doc)
        except Exception as e:
            logger.warning("refine cluster %s failed: %s", cluster, e)
            store.mark_cluster_refined(cluster, "failed", cid)
            stats["errors"] += 1
            continue
        if res.get("available") and res.get("card"):
            card = res["card"]
            fields: dict = {}
            if not r["question"] and card.get("problem"):
                fields["question"] = card["problem"]
            if not r["solution"] and card.get("solution"):
                fields["solution"] = card["solution"]
            if fields:
                fields["status"] = "published"
                store.update_card_fields(cid, fields)
            store.mark_cluster_refined(cluster, "done", cid)
            stats["refined"] += 1
        else:
            store.mark_cluster_refined(cluster, "skipped", cid)
            stats["skipped"] += 1
        if limit and stats["clusters"] >= limit:
            break
    return stats


if __name__ == "__main__":
    import json
    import sys
    from models import EntryType

    if "--refine-pending" in sys.argv:
        lim = None
        for a in sys.argv:
            if a.startswith("--limit="):
                lim = int(a.split("=", 1)[1])
        print("=== 批处理回填 pending ===")
        print(json.dumps(refine_pending_cards(limit=lim),
                         ensure_ascii=False, indent=2))
    else:
        base = Path(__file__).parent
        demo = RawItem(
            raw_id="demo-001", entry_type=EntryType.QUICK_INPUT,
            raw_text="排查记录：调用 datagrid 的 getColumnOption 时报错，修复后正常。",
        )
        final = review(demo, base)
        print("=== 审核决策链 ===")
        for s in final["trace"]:
            print(f"  [{s.stage:10s}] {s.decision:14s} {s.detail}")
        print("=== 落库摘要 ===")
        print(json.dumps(final["summary"], ensure_ascii=False, indent=2))
