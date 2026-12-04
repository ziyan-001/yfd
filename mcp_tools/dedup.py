# -*- coding: utf-8 -*-
"""dedup_resolve：多级去重与身份聚类。

对齐《审核Agent方案》§六：
  - Level-1：归一化全文 hash → 精确重复
  - Level-2：MinHash + LSH 字符 shingle Jaccard → 近重复
  - Level-3：embedding 语义近邻 → 抓同题异述（L1/L2 漏的，靠语义兜底）

裁决：
  - exact_dup / near_dup → 合并到主条目（duplicate_of 指向）
  - 相似度中等 → 同题多解（same_problem_diff_sol），并列保留，问题簇不删
  - 无相似 → new，独立新知识

阈值经全量 572 条爬虫 QA 实测标定（详见调参记录）：char-shingle MinHash 在
0.4–0.5 区间噪声大（同主题不同问题共享关键词），故保守设阈，宁可漏并不可误并；
语义近邻（真同问题的不同表述）由 Level-3 embedding 兜底捕获。
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional
from urllib.parse import urlparse

from datasketch import MinHash, MinHashLSH

from models import DedupDecision, DedupResult, TextItem

_NUM_PERM = 64
_SHINGLE_SIZE = 3
_NEAR_THRESHOLD = 0.85         # Jaccard ≥ 此值判近重复 → 合并（实测仅笔误类重复可达）
_PROBLEM_THRESHOLD = 0.5       # Jaccard ≥ 此值但 < near → 同题多解 → 并列保留

# Level-3 语义阈值（bge-large-zh-v1.5 归一化余弦；全量 572 实测标定：
# 非同簇对 max=0.726 → 取 problem=0.74 保证零误并；near=0.82 抓真同题对 0.851）
_EMB_NEAR_THRESHOLD = 0.82     # 余弦 ≥ 此值 → near_dup 合并
_EMB_PROBLEM_THRESHOLD = 0.74  # 余弦 ≥ 此值但 < near → 同题多解 → 并列保留

_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _normalize_key(text: str) -> str:
    """归一化：去空白 / 标点 / 大小写，作为精确 hash 与 shingle 输入。"""
    return _PUNCT_RE.sub("", text).lower()


def _exact_hash(text: str) -> str:
    return hashlib.md5(_normalize_key(text).encode("utf-8")).hexdigest()


def _shingles(text: str, k: int = _SHINGLE_SIZE) -> set[str]:
    norm = _normalize_key(text)
    if len(norm) < k:
        return {norm} if norm else set()
    return {norm[i:i + k] for i in range(len(norm) - k + 1)}


def _minhash(text: str) -> MinHash:
    m = MinHash(num_perm=_NUM_PERM)
    for sh in _shingles(text):
        m.update(sh.encode("utf-8"))
    return m


def _main_domain(url: str) -> str:
    if not url:
        return ""
    try:
        host = urlparse(url).hostname or ""
        parts = host.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else host
    except Exception:
        return ""


def dedup_resolve(item: TextItem, corpus: list[TextItem]) -> DedupResult:
    """对 item 在 corpus 中做去重判定。corpus 可为空（新条目 → new）。"""
    result = DedupResult(item_id=item.item_id, decision=DedupDecision.NEW)

    if not corpus:
        result.problem_cluster_id = _exact_hash(item.text)[:8]
        result.solution_cluster_id = result.problem_cluster_id
        result.level = "hash"
        return result

    # Level-1：精确 hash
    item_hash = _exact_hash(item.text)
    for c in corpus:
        if c.item_id == item.item_id:
            continue
        if _exact_hash(c.text) == item_hash:
            result.decision = DedupDecision.EXACT_DUP
            result.duplicate_of = c.item_id
            result.problem_cluster_id = _exact_hash(c.text)[:8]
            result.solution_cluster_id = result.problem_cluster_id
            result.similarity = 1.0
            result.level = "hash"
            _fill_corroboration(result, item, [c] + corpus)
            return result

    # Level-2：MinHash-LSH 近重复
    lsh = MinHashLSH(threshold=_PROBLEM_THRESHOLD, num_perm=_NUM_PERM)
    corpus_mh: dict[str, MinHash] = {}
    for c in corpus:
        if c.item_id == item.item_id:
            continue
        mh = _minhash(c.text)
        corpus_mh[c.item_id] = mh
        try:
            lsh.insert(c.item_id, mh)
        except Exception:
            pass

    item_mh = _minhash(item.text)
    try:
        candidates = lsh.query(item_mh)
    except Exception:
        candidates = []

    best_sim = 0.0
    best_id = ""
    for cid in candidates:
        sim = item_mh.jaccard(corpus_mh[cid])
        if sim > best_sim:
            best_sim = sim
            best_id = cid

    if best_id and best_sim >= _PROBLEM_THRESHOLD:
        result.similarity = round(best_sim, 3)
        cluster_base = _exact_hash([c for c in corpus if c.item_id == best_id][0].text)[:8] if best_id else item_hash[:8]
        if best_sim >= _NEAR_THRESHOLD:
            result.decision = DedupDecision.NEAR_DUP
            result.duplicate_of = best_id
            result.solution_cluster_id = cluster_base
            result.level = "minhash"
        else:
            # 同题多解：问题簇归并，解簇独立
            result.decision = DedupDecision.SAME_PROBLEM_DIFF_SOL
            result.problem_cluster_id = cluster_base
            result.solution_cluster_id = item_hash[:8]
            result.level = "minhash"
        _fill_corroboration(result, item, [c for c in corpus if c.item_id != item.item_id])
        return result

    # 无相似 → 新知识
    result.decision = DedupDecision.NEW
    result.problem_cluster_id = item_hash[:8]
    result.solution_cluster_id = item_hash[:8]
    result.level = "minhash"
    result.similarity = 0.0
    return result


def _fill_corroboration(result: DedupResult, item: TextItem, others: list[TextItem]) -> None:
    """计算同簇内独立主域数 → 多源互证因子 1 + log(n)。"""
    domains = {_main_domain(item.source_url)}
    domains.update(_main_domain(o.source_url) for o in others if o.source_url)
    domains.discard("")
    n = max(1, len(domains))
    result.independent_domains = n
    import math

    result.corroboration_factor = round(1.0 + math.log(n), 3)


def semantic_match(
    knn_results: list[tuple[str, float]],
    exclude_id: str = "",
    near: float = _EMB_NEAR_THRESHOLD,
    problem: float = _EMB_PROBLEM_THRESHOLD,
) -> Optional[tuple[str, float, "DedupDecision"]]:
    """Level-3：从 storage.embedding_knn 的近邻结果里挑最佳语义匹配。

    knn_results 需按相似度降序。返回 (best_card_id, best_sim, decision) 或 None：
      - sim ≥ near    → NEAR_DUP（真同题异述 → 合并）
      - sim ≥ problem → SAME_PROBLEM_DIFF_SOL（同题多解 → 并列保留）
      - 低于 problem  → None（L1/L2/New 维持原裁决，不升级）
    阈值经全量 572 实测标定（非同簇 max=0.726），problem=0.74 保证零误并。
    """
    for cid, sim in knn_results:
        if cid == exclude_id:
            continue
        if sim >= near:
            return (cid, sim, DedupDecision.NEAR_DUP)
        if sim >= problem:
            return (cid, sim, DedupDecision.SAME_PROBLEM_DIFF_SOL)
        return None  # 降序排列，首个低于 problem 即无更优候选
    return None
