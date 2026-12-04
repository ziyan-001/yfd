# -*- coding: utf-8 -*-
"""knowledge_search：显式检索流水线（Agent 消费知识库的入口）。

流水线（每个 SearchConfig 旋钮映射到明确阶段）：
  改写(可选 LLM) → 语义召回(bge 余弦) → 关键词召回(BM25, 可选)
  → 融合重排(RRF/weighted) → min_score 同域过滤 → 三路融合打分
  → 返回 top-k 经验卡片（结构化 + 可解释 score_breakdown）。

设计契约（守住《个人回顾与检索消费方案》§4.4）：
  - 默认 knowledge_search 直接返回卡片列表，不做 LLM 综合答案生成（避免幻觉与归因偏差）。
  - LLM 综合答案是独立的 opt-in 工具（见 search_answer.knowledge_answer），默认关闭。
  - 透明降级：embedding 不可用 → 退化为 BM25-only；BM25 为空 → 语义-only；query 空 → []。
  - 相似度统一归一化到 0~1，与 min_score 阈值同域。
"""
from __future__ import annotations

import copy
import hashlib
import re
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Optional

from embedding import get_embedder
from mcp_tools import bm25 as bm25_mod
from mcp_tools.query_rewrite import rewrite_query_cached
from mcp_tools.rerank import fuse_and_score
from mcp_tools.search_config import SearchConfig, get_config

if TYPE_CHECKING:
    from models import CardRecord
    from storage import KnowledgeStore

# 可进主检索的生命周期状态白名单（四态状态机；disputed 为独立 bool 标记，在打分中降权）。
RETRIEVABLE_STATUS = {"published"}


def _qnorm_of(card_id: str) -> str:
    """取卡片规范 Q（旁表），带进程内缓存；无记录返回空串。"""
    if not card_id:
        return ""
    if card_id in _QN_CACHE:
        return _QN_CACHE[card_id]
    try:
        from question_norm_store import get_question_norm_store
        v = get_question_norm_store().get_norms([card_id]).get(card_id, "")
    except Exception:
        v = ""
    if len(_QN_CACHE) < 5000:
        _QN_CACHE[card_id] = v
    return v


_QN_CACHE: dict[str, str] = {}


def _format_card(card: "CardRecord", item: dict, truncate: int) -> dict:
    sol = card.solution or ""
    solution_out = sol
    if truncate and truncate > 0 and len(sol) > truncate:
        solution_out = sol[:truncate] + "…"
    bd = item["score_breakdown"]
    return {
        "card_id": card.card_id,
        "similarity": item["relevance"],            # 融合后 0~1 相关度（用于排序）
        "final_score": item["final_score"],
        "question": card.question,
        "question_norm": _qnorm_of(card.card_id) or card.question,
        "solution": solution_out,
        "domain": card.domain,
        "category": card.category,
        "source_url": card.source_url,
        "source_name": card.source_name,
        "key_points": list(card.key_points or []),
        "quality_score": card.quality_score,
        # ---- 战绩卡 / 置信字段 ----
        "confidence": card.posterior_mean,
        "posterior_var": card.posterior_var,
        "corroboration_factor": card.corroboration_factor,
        "disputed": bool(card.disputed),
        "solved": card.solved,
        "unsolved": card.unsolved,
        "verify_count": card.verify_count,
        "authority_level": card.authority_level,
        # ---- 时效 / 状态 / 权限元数据 ----
        "last_verified_at": card.last_verified_at,
        "status": card.status,
        "classification": card.classification,
        "visibility": card.visibility,
        "project_id": getattr(card, "project_id", "") or "",
        "problem_cluster_id": card.problem_cluster_id,
        "solution_cluster_id": card.solution_cluster_id,
        # ---- 可解释检索信息（新增，向后兼容：仅追加字段）----
        "score_breakdown": bd,
        "retrieval": {
            "hit_by": bd["hit_by"],
            "ranks": bd["ranks"],
            "fusion": bd["fusion"],
        },
    }


def _run_pipeline(
    query: str,
    config: SearchConfig,
    store: "KnowledgeStore",
    library: Optional[str] = None,
    domain: Optional[str] = None,
    category: Optional[str] = None,
) -> tuple[list[dict], dict]:
    """执行检索流水线，返回 (结果列表, 调试元信息)。结果已按 final_score 降序、未截断。"""
    query = (query or "").strip()
    meta: dict = {
        "original_query": query,
        "query_used": query,
        "rewritten": False,
        "embedding_available": False,
        "semantic_count": 0,
        "bm25_enabled": bool(config.enable_bm25),
        "bm25_count": 0,
    }
    if not query:
        return [], meta

    # 阶段 1：query 改写（三态；默认 off，不调 LLM）
    retv_query, original, rewritten, rewrite_reason = rewrite_query_cached(query, config)
    meta["query_used"] = retv_query
    meta["rewritten"] = rewritten
    meta["rewrite_reason"] = rewrite_reason

    candidate_k = max(config.max_k * config.candidate_multiplier, config.candidate_min)

    # 内存读模型（可选）：卡片/向量/BM25 常驻，查询不占用 SQLite 读连接
    read_model = None
    if config.enable_read_model:
        try:
            from mcp_tools import read_model as read_model_mod
            read_model = read_model_mod.get_model(
                store, config.read_model_refresh_debounce_ms)
        except Exception:
            read_model = None
    meta["read_model"] = read_model is not None
    meta["two_stage"] = False

    # 阶段 2：语义召回
    semantic_hits: list[tuple[str, float]] = []
    emb = get_embedder()
    if emb.is_available:
        meta["embedding_available"] = True
        qv = emb.embed_query(retv_query)
        if qv:
            hits = None
            if read_model is not None:
                hits = read_model.semantic_search(
                    qv, k=candidate_k, library=library, domain=domain, category=category,
                    two_stage=config.enable_two_stage,
                    projection_dim=config.projection_dim,
                    coarse_k=config.coarse_k,
                    min_cards=config.two_stage_min_cards)
                meta["two_stage"] = bool(
                    config.enable_two_stage and len(read_model.card_ids) >= config.two_stage_min_cards)
            if hits is None:
                try:
                    hits = store.embedding_knn(
                        qv, k=candidate_k, library=library, domain=domain, category=category)
                except Exception:
                    hits = []
            semantic_hits = hits
    meta["semantic_count"] = len(semantic_hits)

    # 阶段 3：BM25 关键词召回
    bm25_hits: list[tuple[str, float]] = []
    if config.enable_bm25:
        hits = None
        if read_model is not None:
            hits = read_model.bm25_search(
                retv_query, n=candidate_k, domain=domain, category=category, library=library)
        if hits is None:
            try:
                idx = bm25_mod.get_index(store)
                hits = idx.search(
                    retv_query, n=candidate_k,
                    domain=domain, category=category, library=library)
            except Exception:
                hits = []
        bm25_hits = hits
    meta["bm25_count"] = len(bm25_hits)

    # 阶段 4：取并集卡片（批量取回，消除 N+1）
    union_ids = {cid for cid, _ in semantic_hits} | {cid for cid, _ in bm25_hits}
    cards: dict[str, "CardRecord"] = {}
    if read_model is not None:
        cards = read_model.get_cards(union_ids)
    else:
        try:
            cards = store.get_cards_by_ids(union_ids, config.batch_fetch_size)
        except Exception:
            for cid in union_ids:
                c = store.get_card(cid)
                if c is not None:
                    cards[cid] = c

    # 阶段 5：融合重排 + 过滤 + 三路融合打分
    scored = fuse_and_score(semantic_hits, bm25_hits, cards, config)

    # 阶段 6：格式化
    out = [_format_card(s["_card"], s, config.solution_truncate) for s in scored]
    return out, meta


def knowledge_search(
    query: str,
    k: int = 5,
    store: "KnowledgeStore | None" = None,
    library: Optional[str] = None,
    domain: Optional[str] = None,
    category: Optional[str] = None,
) -> list[dict]:
    """语义+关键词混合检索：返回 top-k 经验卡片（按 final_score 三路融合降序）。

    向后兼容：签名与返回主键与改造前一致（仅追加 score_breakdown / retrieval 字段）。
    默认配置 == 改造前行为（纯语义为主、无硬阈值、不生成答案、不调 LLM 改写）。

    Params:
      query: 用户自然语言问题。
      k: 返回条数，默认 5（覆盖配置 max_k）。
      store: KnowledgeStore；None 取默认全局库。
      library / domain / category: 可选过滤（三层库 + 域隔离检索口径）。
    Returns:
      list[dict]：每条含 card_id / similarity(final) / final_score / question / solution 摘要 /
      战绩卡字段 / 时效字段 / score_breakdown（可解释打分） / retrieval（命中来源）。
    """
    return knowledge_search_ex(
        query, k=k, store=store, library=library, domain=domain, category=category)


# ============================================================= 单飞合并 + 精确查询缓存
class _Flight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result = None
        self.error: Optional[BaseException] = None


_CACHE: "OrderedDict[str, tuple[float, list[dict], dict]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_FLIGHTS: dict[str, _Flight] = {}
_FLIGHT_LOCK = threading.Lock()
_STATS = {"cache_hits": 0, "cache_misses": 0, "singleflight_joined": 0}


def _cache_key(query: str, cfg: SearchConfig,
               library: Optional[str], domain: Optional[str],
               category: Optional[str]) -> str:
    """单飞/缓存统一 key：query + 过滤 + 配置指纹 + 读模型版本。"""
    try:
        from mcp_tools import read_model as read_model_mod
        ver = read_model_mod.get_version()
    except Exception:
        ver = 0
    payload = "|".join([
        re.sub(r"\s+", " ", (query or "").strip().lower()),
        str(cfg.max_k), library or "", domain or "", category or "",
        cfg.fingerprint(), str(ver),
    ])
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> Optional[tuple[list[dict], dict]]:
    now = time.time()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if not item:
            _STATS["cache_misses"] += 1
            return None
        expires, results, meta = item
        if expires < now:
            _CACHE.pop(key, None)
            _STATS["cache_misses"] += 1
            return None
        _CACHE.move_to_end(key)
        _STATS["cache_hits"] += 1
        return results, meta


def _cache_set(key: str, results: list[dict], meta: dict,
               ttl: int, max_entries: int) -> None:
    if ttl <= 0:
        return
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, results, meta)
        _CACHE.move_to_end(key)
        while len(_CACHE) > max(1, max_entries):
            _CACHE.popitem(last=False)


def clear_query_cache() -> None:
    """清空查询缓存（配置切换 / 排查时使用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def cache_stats() -> dict:
    with _CACHE_LOCK:
        out = dict(_STATS)
        out["cache_entries"] = len(_CACHE)
    with _FLIGHT_LOCK:
        out["in_flight"] = len(_FLIGHTS)
    return out


def knowledge_search_ex(
    query: str,
    k: Optional[int] = None,
    config: Optional[SearchConfig] = None,
    store: "KnowledgeStore | None" = None,
    library: Optional[str] = None,
    domain: Optional[str] = None,
    category: Optional[str] = None,
    return_meta: bool = False,
) -> list[dict] | tuple[list[dict], dict]:
    """完整检索入口：可传入自定义 SearchConfig，可选返回调试元信息。

    读路径增强（均可通过 SearchConfig 关闭）：
      - 单飞合并：并发相同查询只执行一次；
      - 精确查询缓存：仅缓存 public/shared 范围（personal 不缓存，避免跨调用者串数据）；
      - 缓存按配置指纹 + 读模型版本失效，写入后即可见新卡。
    """
    if store is None:
        from storage import get_store
        store = get_store()
    cfg = config or get_config(store)
    if k is not None:
        cfg = SearchConfig.from_dict({**cfg.to_dict(), "max_k": int(k)})

    query = (query or "").strip()
    key = _cache_key(query, cfg, library, domain, category)
    # personal 范围不进缓存：调用者标识不在检索层，只能靠不缓存保证隔离
    cacheable = bool(cfg.enable_query_cache and library == "shared" and query)

    if cacheable:
        hit = _cache_get(key)
        if hit:
            results, meta = copy.deepcopy(hit[0]), dict(hit[1])
            meta["cache_hit"] = True
            return (results, meta) if return_meta else results

    def _compute() -> tuple[list[dict], dict]:
        results, meta = _run_pipeline(query, cfg, store, library, domain, category)
        meta["cache_hit"] = False
        return results[:cfg.max_k], meta

    if not cfg.enable_singleflight:
        results, meta = _compute()
        if cacheable:
            _cache_set(key, results, meta, cfg.query_cache_ttl, cfg.query_cache_max_entries)
        return (results, meta) if return_meta else results

    leader = False
    with _FLIGHT_LOCK:
        flight = _FLIGHTS.get(key)
        if flight is None:
            flight = _Flight()
            _FLIGHTS[key] = flight
            leader = True

    if not leader:
        if flight.event.wait(max(0.05, cfg.singleflight_timeout_ms / 1000.0)):
            if flight.error is not None:
                raise flight.error
            results = copy.deepcopy(flight.result[0])
            meta = dict(flight.result[1])
            meta["singleflight_joined"] = True
            with _FLIGHT_LOCK:
                _STATS["singleflight_joined"] += 1
            return (results, meta) if return_meta else results
        # 等待超时：自行执行（不接管 leader 的注册表与事件）
        results, meta = _compute()
        if cacheable:
            _cache_set(key, results, meta, cfg.query_cache_ttl, cfg.query_cache_max_entries)
        return (results, meta) if return_meta else results

    try:
        results, meta = _compute()
        flight.result = (results, meta)
        if cacheable:
            _cache_set(key, results, meta, cfg.query_cache_ttl, cfg.query_cache_max_entries)
        return (results, meta) if return_meta else results
    except BaseException as e:
        flight.error = e
        raise
    finally:
        with _FLIGHT_LOCK:
            if _FLIGHTS.get(key) is flight:
                _FLIGHTS.pop(key, None)
        flight.event.set()


def get_card_detail(card_id: str, store: "KnowledgeStore | None" = None) -> Optional[dict]:
    """取单张卡片完整内容（不截断 solution），用于点开查看。"""
    if store is None:
        from storage import get_store
        store = get_store()
    card = store.get_card(card_id)
    if card is None:
        return None
    return {
        "card_id": card.card_id,
        "doc_id": card.doc_id,
        "question": card.question,
        "solution": card.solution or "",
        "key_points": list(card.key_points or []),
        "domain": card.domain,
        "category": card.category,
        "source_url": card.source_url,
        "source_name": card.source_name,
        "source_type": card.source_type,
        "contributor_id": card.contributor_id,
        "contributed_date": card.contributed_date,
        "origin_report_id": card.origin_report_id,
        "quality_score": card.quality_score,
        "confidence": card.posterior_mean,
        "posterior_var": card.posterior_var,
        "corroboration_factor": card.corroboration_factor,
        "disputed": bool(card.disputed),
        "solved": card.solved,
        "unsolved": card.unsolved,
        "verify_count": card.verify_count,
        "authority_level": card.authority_level,
        "last_verified_at": card.last_verified_at,
        "status": card.status,
        "classification": card.classification,
        "visibility": card.visibility,
        "project_id": getattr(card, "project_id", "") or "",
        "problem_cluster_id": card.problem_cluster_id,
        "solution_cluster_id": card.solution_cluster_id,
        "tags": list(card.tags or []),
        "created_at": card.created_at,
        "updated_at": card.updated_at,
    }
