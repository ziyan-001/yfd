# -*- coding: utf-8 -*-
"""graph_propagate：相似图上的带阻尼标签传播 + 三区路由（§7.3）。

降级建图方案（方案 §7.3 明确允许）：本地无中文 embedding 模型时，
以 TF-IDF + SVD 构建向量，余弦相似度建 KNN 图。带标签种子（人工/LLM 标注）
向邻居传播置信度，输出每节点的：
  - HIGH（≥ high）→ 高确定区，直接采纳传播结果，不调 LLM
  - LOW（≤ low）  → 低确定垃圾区，规则拒绝
  - MID           → 中间模糊区，下沉 LLM 队列

无种子时返回结构态（全部 MID），调用方需补种子或走 LLM 全量标注。
"""
from __future__ import annotations

import numpy as np
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from models import PropagateResult, PropagateZone, TextItem


def _build_vectors(texts: list[str]):
    """TF-IDF（字 ngram）+ SVD 降级向量化。返回 (vecs, method)。"""
    if len(texts) < 2:
        return None, "tfidf_svd"
    vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), min_df=1)
    try:
        tfidf = vec.fit_transform(texts)
    except ValueError:
        return None, "tfidf_svd"
    n_comp = min(50, tfidf.shape[0] - 1, tfidf.shape[1])
    if n_comp < 1:
        return tfidf.toarray(), "tfidf"
    svd = TruncatedSVD(n_components=n_comp, random_state=42)
    return svd.fit_transform(tfidf), "tfidf_svd"


def graph_propagate(
    corpus: list[TextItem],
    k: int = 5,
    high: float = 0.8,
    low: float = 0.3,
    damping: float = 0.8,
    max_iter: int = 20,
    sim_threshold: float = 0.3,
) -> list[PropagateResult]:
    """对 corpus 执行标签传播，返回与输入等长的结果列表。"""
    results = [PropagateResult(item_id=c.item_id, method="tfidf_svd") for c in corpus]
    if not corpus:
        return results

    texts = [c.text for c in corpus]
    vecs, method = _build_vectors(texts)
    for r in results:
        r.method = method

    if vecs is None or len(corpus) < 2:
        # 样本不足，无法建图 → 全部 MID（模糊区，下沉 LLM）
        return results

    sim = cosine_similarity(vecs)
    np.fill_diagonal(sim, 0.0)

    n = len(corpus)
    labels = np.array([c.label if c.label is not None else np.nan for c in corpus], dtype=float)
    has_seed = ~np.isnan(labels)

    if not has_seed.any():
        # 无种子：仅返回结构态，全部 MID
        for r in results:
            r.zone = PropagateZone.MID
            r.confidence = 0.0
        return results

    conf = np.where(has_seed, labels, 0.0).copy()
    seed_mask = has_seed.astype(float)
    has_prop = np.zeros(n, dtype=bool)   # 非种子节点是否有过有效邻居传播

    for _ in range(max_iter):
        new_conf = conf.copy()
        for i in range(n):
            if has_seed[i]:
                continue
            # top-k 邻居
            nb_idx = np.argsort(sim[i])[::-1][:k]
            nb_sim = sim[i][nb_idx]
            nb_conf = conf[nb_idx]
            mask = nb_sim >= sim_threshold
            if not mask.any():
                continue   # 无相似邻居 → 不传播，保持 MID（冷启动不确定，不下沉丢弃）
            has_prop[i] = True
            w = nb_sim[mask]
            propagated = np.average(nb_conf[mask], weights=w) if w.sum() > 0 else 0.0
            new_conf[i] = damping * propagated + (1 - damping) * conf[i]
        if np.allclose(new_conf, conf, atol=1e-4):
            conf = new_conf
            break
        conf = new_conf

    for i, r in enumerate(results):
        r.confidence = round(float(conf[i]), 3)
        r.propagated = bool(has_seed[i] or has_prop[i])
        r.is_seed = bool(has_seed[i])
        if has_seed[i]:
            r.zone = PropagateZone.HIGH
        elif not has_prop[i]:
            r.zone = PropagateZone.MID   # 无相似邻居：冷启动不确定，下沉 LLM，不丢弃
        elif r.confidence >= high:
            r.zone = PropagateZone.HIGH
        elif r.confidence <= low:
            r.zone = PropagateZone.LOW
        else:
            r.zone = PropagateZone.MID
        # 贡献邻居（top-k 中带标签的）
        nb_idx = np.argsort(sim[i])[::-1][:k]
        r.neighbor_labels = [corpus[j].item_id for j in nb_idx if has_seed[j]][:5]
    return results
