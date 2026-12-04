# -*- coding: utf-8 -*-
"""内存读模型：检索读路径的常驻快照（卡片 / 向量矩阵 / BM25 索引 / 投影）。

对齐《检索加速与并发改造方案》§五、§六：
  - 不可变快照：构建完成后一次性替换引用；读线程持有旧快照继续服务，无需读锁。
  - 写入触发：storage 写入后 bump_version()，下次查询发现版本变化即重建（多次写合并为一次构建）。
  - 两级向量检索：低维随机投影粗排（default 128 维）+ 全维精确精排，语料小于阈值走暴力检索。
  - NumPy 不可用 / 向量缺失 / 构建失败 → 返回 None，调用方自动回退现有 SQLite 暴力检索。
  - 投影矩阵持久化到 meta 库 embedding_projection，避免每次启动重训。
"""
from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from models import CardRecord
    from storage import KnowledgeStore

try:  # NumPy 可选：缺失时整体降级
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

_VERSION = 0
_VERSION_LOCK = threading.Lock()

_MODEL: Optional["ReadModel"] = None
_MODEL_KEY: Optional[tuple[int, int]] = None
_MODEL_BUILT_AT = 0.0
_MODEL_LOCK = threading.Lock()

_PROJ_CACHE: dict[tuple[int, int], "_np.ndarray"] = {}


def bump_version() -> None:
    """写入后递增版本；多次写入自然合并为下一次查询的一次重建。"""
    global _VERSION
    with _VERSION_LOCK:
        _VERSION += 1


def get_version() -> int:
    return _VERSION


class ReadModel:
    """一次构建、只读使用的内存快照。"""

    def __init__(self, store: "KnowledgeStore"):
        self.store = store
        self.version = get_version()
        self.cards: dict[str, "CardRecord"] = {}
        self.card_ids: list[str] = []
        self.vector_ids: list[str] = []   # 与 vectors 行一一对应
        self.vector_row: dict[str, int] = {}
        self.vectors = None          # np.ndarray[N, D] float32（已归一化）
        self.vector_meta: dict[str, dict] = {}
        self.bm25 = None             # BM25Index
        self._projected: dict[int, object] = {}
        self.error = ""
        self._build()

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        try:
            cards = self.store.list_cards(limit=1_000_000)
            self.cards = {c.card_id: c for c in cards}
            self.card_ids = [c.card_id for c in cards]
        except Exception as e:  # noqa: BLE001
            self.error = f"cards: {type(e).__name__}: {e}"
        self._load_vectors()
        self._build_bm25()

    def _load_vectors(self) -> None:
        if _np is None or not self.cards:
            return
        ids: list[str] = []
        vecs: list = []
        dim = 0
        try:
            rows = self.store.meta.execute(
                "SELECT card_id, library, domain, category, vec FROM embeddings"
            ).fetchall()
        except Exception as e:  # noqa: BLE001
            self.error = f"vectors: {type(e).__name__}: {e}"
            return
        for r in rows:
            cid = r["card_id"]
            blob = r["vec"]
            if not cid or cid not in self.cards or not blob:
                continue
            a = _np.frombuffer(blob, dtype=_np.float32)
            if a.size == 0:
                continue
            if dim == 0:
                dim = int(a.size)
            if a.size != dim:      # 维度不一致的脏向量跳过
                continue
            ids.append(cid)
            vecs.append(a)
            self.vector_meta[cid] = {
                "library": r["library"] or "shared",
                "domain": r["domain"] or "",
                "category": r["category"] or "",
            }
        if not vecs:
            return
        self.vectors = _np.vstack(vecs)
        self.vector_ids = ids
        self.vector_row = {cid: i for i, cid in enumerate(ids)}

    def _build_bm25(self) -> None:
        try:
            from mcp_tools import bm25 as bm25_mod
            docs, meta, _sig = bm25_mod.build_corpus(self.store)
            self.bm25 = bm25_mod.BM25Index(docs, meta)
        except Exception as e:  # noqa: BLE001
            self.error = f"bm25: {type(e).__name__}: {e}"

    # ------------------------------------------------------------ 查询
    def get_cards(self, card_ids) -> dict[str, "CardRecord"]:
        """优先内存取卡，缺失部分批量回源（仅新写入/旧快照场景）。"""
        out: dict[str, "CardRecord"] = {}
        missing: list[str] = []
        for cid in dict.fromkeys(card_ids or []):
            card = self.cards.get(cid)
            if card is not None:
                out[cid] = card
            else:
                missing.append(cid)
        if missing:
            try:
                out.update(self.store.get_cards_by_ids(missing))
            except Exception:
                pass
        return out

    def semantic_search(self, query_vec: list[float], k: int = 50,
                        library: Optional[str] = None,
                        domain: Optional[str] = None,
                        category: Optional[str] = None,
                        two_stage: bool = False,
                        projection_dim: int = 128,
                        coarse_k: int = 200,
                        min_cards: int = 5000) -> Optional[list[tuple[str, float]]]:
        """向量召回。返回 None 表示读模型不可用，调用方回退暴力检索。"""
        if _np is None or self.vectors is None or not query_vec:
            return None
        q = _np.asarray(query_vec, dtype=_np.float32)
        if q.size != self.vectors.shape[1]:
            return None
        mask = self._mask(library, domain, category)
        rows = _np.nonzero(mask)[0] if mask is not None else None
        n_candidates = self.vectors.shape[0] if rows is None else rows.size
        if n_candidates == 0:
            return []

        vecs = self.vectors if rows is None else self.vectors[rows]
        candidate_ids = self.vector_ids if rows is None else [self.vector_ids[i] for i in rows]

        if (two_stage and n_candidates >= max(1, min_cards)
                and projection_dim > 0 and 0 < projection_dim < self.vectors.shape[1]):
            try:
                proj = _get_projection(self.store, self.vectors.shape[1], projection_dim)
                projected = self._get_projected(projection_dim)
                if proj is not None and projected is not None:
                    pvecs = projected if rows is None else projected[rows]
                    coarse = pvecs @ (q @ proj)
                    ck = min(max(1, coarse_k), coarse.size)
                    top = _np.argsort(-coarse, kind="stable")[:ck]
                    exact = vecs[top] @ q
                    order = _np.argsort(-exact, kind="stable")[:k]
                    return [(candidate_ids[int(top[i])], float(exact[i])) for i in order]
            except Exception:
                pass  # 投影异常 → 回退暴力

        scores = vecs @ q
        order = _np.argsort(-scores, kind="stable")[:k]
        return [(candidate_ids[int(i)], float(scores[i])) for i in order]

    def bm25_search(self, query: str, n: int = 50,
                    library: Optional[str] = None,
                    domain: Optional[str] = None,
                    category: Optional[str] = None) -> Optional[list[tuple[str, float]]]:
        if self.bm25 is None:
            return None
        try:
            return self.bm25.search(query, n=n, domain=domain, category=category, library=library)
        except Exception:
            return None

    def _mask(self, library: Optional[str], domain: Optional[str],
              category: Optional[str]):
        if _np is None or not (library or domain or category):
            return None
        mask = _np.ones(len(self.vector_ids), dtype=bool)
        for idx, cid in enumerate(self.vector_ids):
            m = self.vector_meta.get(cid) or {}
            ok = True
            if library and m.get("library") != library:
                ok = False
            if ok and domain and m.get("domain") != domain:
                ok = False
            if ok and category and m.get("category") != category:
                ok = False
            if not ok:
                mask[idx] = False
        return mask

    def _get_projected(self, dim: int):
        if _np is None or self.vectors is None:
            return None
        if dim in self._projected:
            return self._projected[dim]
        proj = _get_projection(self.store, self.vectors.shape[1], dim)
        if proj is None:
            return None
        projected = self.vectors @ proj
        self._projected[dim] = projected
        return projected

    def stats(self) -> dict:
        return {
            "version": self.version,
            "cards": len(self.cards),
            "vectors": None if self.vectors is None else int(self.vectors.shape[0]),
            "vector_dim": None if self.vectors is None else int(self.vectors.shape[1]),
            "bm25_docs": 0 if self.bm25 is None else len(self.bm25.card_ids),
            "error": self.error,
        }


def _get_projection(store: "KnowledgeStore", source_dim: int, target_dim: int):
    """获取/创建随机投影矩阵（D×d，按 1/√d 缩放），持久化到 meta 库。"""
    if _np is None:
        return None
    key = (source_dim, target_dim)
    if key in _PROJ_CACHE:
        return _PROJ_CACHE[key]
    table = (
        "CREATE TABLE IF NOT EXISTS embedding_projection ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, source_dim INTEGER, target_dim INTEGER,"
        "matrix BLOB, version INTEGER DEFAULT 1, created_at REAL)"
    )
    try:
        store.meta.execute(table)
        store.meta.commit()
        row = store.meta.execute(
            "SELECT matrix FROM embedding_projection WHERE source_dim=? AND target_dim=?"
            " ORDER BY version DESC LIMIT 1", key
        ).fetchone()
        if row and row["matrix"]:
            mat = _np.frombuffer(row["matrix"], dtype=_np.float32)
            if mat.size == source_dim * target_dim:
                mat = mat.reshape(source_dim, target_dim)
                _PROJ_CACHE[key] = mat
                return mat
        rng = _np.random.default_rng(20261202)
        mat = (rng.standard_normal((source_dim, target_dim))
               / _np.sqrt(float(target_dim))).astype(_np.float32)
        store.meta.execute(
            "INSERT INTO embedding_projection"
            " (source_dim, target_dim, matrix, version, created_at) VALUES (?,?,?,?,?)",
            (source_dim, target_dim, mat.tobytes(), 1, time.time()),
        )
        store.meta.commit()
        _PROJ_CACHE[key] = mat
        return mat
    except Exception:
        return None


def get_model(store: "KnowledgeStore", debounce_ms: int = 1000) -> Optional["ReadModel"]:
    """取当前版本读模型；版本变化按防抖窗口重建，构建失败返回 None（调用方回退）。"""
    global _MODEL, _MODEL_KEY, _MODEL_BUILT_AT
    ver = get_version()
    key = (id(store), ver)
    with _MODEL_LOCK:
        if _MODEL is not None and _MODEL_KEY == key:
            return _MODEL
        if (_MODEL is not None and _MODEL_KEY and _MODEL_KEY[0] == id(store)
                and (time.time() - _MODEL_BUILT_AT) * 1000.0 < max(0, debounce_ms)):
            return _MODEL  # 防抖窗口内沿用旧快照（写入风暴时合并重建）
        try:
            model = ReadModel(store)
        except Exception:
            return None
        _MODEL, _MODEL_KEY, _MODEL_BUILT_AT = model, key, time.time()
        return _MODEL


def invalidate() -> None:
    """强制丢弃读模型（配置切换 / 排查时使用）。"""
    global _MODEL, _MODEL_KEY
    with _MODEL_LOCK:
        _MODEL = None
        _MODEL_KEY = None


def stats(store: "KnowledgeStore") -> dict:
    m = get_model(store)
    return {} if m is None else m.stats()
