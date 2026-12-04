# -*- coding: utf-8 -*-
"""cache_lookup：结果缓存命中查询。

对齐《审核Agent方案》§9 缓存复用：命中时只复用结构（card 骨架），来源与时效性重新计算。

能力边界（向调用方透明）：
  - hash_exact 路径：传入 store 时走持久化缓存（SQLite，跨批次/重启有效）；
    未传 store 时退化为进程内 dict（单进程生命周期）。
  - embedding_nn 路径：query 向量 + storage.embedding_knn，余弦 ≥ 阈值 → 语义命中
    （同一问题的不同表述复用 card 骨架）；模型不可用时自动降级，不阻塞。
  - 命中复用结构，不复用来源（来源需重新计算，保持时效性）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from models import CacheResult

# 与 dedup / storage 共用同一套归一化 hash，三处口径一致
from mcp_tools.dedup import _exact_hash

if TYPE_CHECKING:
    from storage import KnowledgeStore

# 进程内兜底缓存（未传 store 时使用）
_MEM_CACHE: dict[str, str] = {}
# 语义缓存命中阈值（与 dedup L3 near 一致：同题异述 → 复用骨架）
_EMB_CACHE_THRESHOLD = 0.82


def _emb_available() -> bool:
    """懒检测 embedding 模型可用性（导入失败 / 未加载 → False，不抛异常）。"""
    try:
        from embedding import get_embedder
        return get_embedder().is_available
    except Exception:
        return False


def cache_lookup(
    normalized_text: str,
    embedding: list[float] | None = None,
    store: "KnowledgeStore | None" = None,
) -> CacheResult:
    """查询缓存。store 存在时查持久化缓存，否则查进程内缓存。"""
    h = _exact_hash(normalized_text)
    backend = "persistent" if store is not None else "memory"

    hit_card = None
    if store is not None:
        hit_card = store.cache_get(h)
    elif h in _MEM_CACHE:
        hit_card = _MEM_CACHE[h]

    if hit_card:
        return CacheResult(hit=True, cache_type="hash_exact", reused_card_id=hit_card)

    # 语义缓存命中：hash 未命中但向量近邻足够近 → 同题异述，复用 card 骨架
    emb_avail = _emb_available()
    if embedding is not None and store is not None and emb_avail:
        try:
            knn = store.embedding_knn(embedding, k=1)
        except Exception:
            knn = []
        if knn:
            cid, sim = knn[0]
            if sim >= _EMB_CACHE_THRESHOLD:
                return CacheResult(
                    hit=True, cache_type="embedding_nn", reused_card_id=cid,
                    message=f"semantic cache hit sim={sim:.3f}",
                )
            return CacheResult(
                hit=False, cache_type="embedding_nn",
                message=f"nearest sim={sim:.3f} < {_EMB_CACHE_THRESHOLD}; "
                        f"cache_backend={backend}",
            )
    return CacheResult(
        hit=False, cache_type="none",
        message=f"no cache hit; embedding={'available' if emb_avail else 'unavailable'}; "
                f"cache_backend={backend}",
    )


def cache_store(normalized_text: str, card_id: str, store: "KnowledgeStore | None" = None) -> None:
    """写入缓存。store 存在时写持久化缓存，否则写进程内缓存。"""
    h = _exact_hash(normalized_text)
    if store is not None:
        store.cache_set(h, card_id)
    else:
        _MEM_CACHE[h] = card_id
