# -*- coding: utf-8 -*-
"""零依赖 BM25Okapi：补语义召回的精确词 / 代码 token 盲区。

为什么不装 rank_bm25：本机环境未安装，且该项目偏好零联网 / 零新依赖。BM25Okapi 公式
固定，~60 行即可实现，纯 Python 无 native 依赖，573 篇语料构建 < 50ms。

分词策略（不依赖 jieba）：
  - ASCII token：正则 [a-z0-9_]+ → 保留代码标识符 / API 名 / 版本号 / 英文术语
  - 中文：字符 bigram（滑窗 2 字）→ 无分词器时中文短文本检索的标准做法，兼顾召回
  - 两者并集作为 doc 的 token 流

量纲：BM25 原始分为非负实数，无上界；融合阶段统一归一化到 0~1（见 rerank.py），
与语义余弦分同域后才可比较/加阈值。
"""
from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from storage import KnowledgeStore

_ASCII_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 模块级缓存：按语料签名复用 BM25 索引，避免每次检索重建。
_INDEX: Optional["BM25Index"] = None
_SIGNATURE: str = ""


def tokenize(text: str) -> list[str]:
    """ASCII token + 中文 bigram 并集（去重不做，BM25 依赖词频）。"""
    if not text:
        return []
    t = text.lower()
    toks: list[str] = []
    toks.extend(_ASCII_RE.findall(t))
    cjk = _CJK_RE.findall(t)
    for i in range(len(cjk) - 1):
        toks.append(cjk[i] + cjk[i + 1])
    return toks


class BM25Index:
    def __init__(self, docs: list[tuple[str, str]],
                 meta: Optional[dict[str, dict]] = None,
                 k1: float = 1.5, b: float = 0.75):
        self.card_ids: list[str] = []
        self.tokenized: list[list[str]] = []
        self.meta: dict[str, dict] = meta or {}
        self.k1 = k1
        self.b = b
        self._df: dict[str, int] = {}
        self._idf: dict[str, float] = {}
        self._avgdl = 0.0
        self._build(docs)

    def _build(self, docs: list[tuple[str, str]]) -> None:
        n = len(docs)
        if n == 0:
            return
        lens: list[int] = []
        for cid, text in docs:
            toks = tokenize(text)
            self.card_ids.append(cid)
            self.tokenized.append(toks)
            lens.append(len(toks))
            for w in set(toks):
                self._df[w] = self._df.get(w, 0) + 1
        self._avgdl = sum(lens) / n
        for w, df in self._df.items():
            # BM25+ 风格 idf，保证非负
            self._idf[w] = math.log(1 + (n - df + 0.5) / (df + 0.5))

    def _score_doc(self, q_tokens: list[str], doc_idx: int) -> float:
        toks = self.tokenized[doc_idx]
        if not toks:
            return 0.0
        dl = len(toks)
        tf: dict[str, int] = {}
        for w in toks:
            tf[w] = tf.get(w, 0) + 1
        score = 0.0
        for w in q_tokens:
            if w not in tf:
                continue
            idf = self._idf.get(w, 0.0)
            f = tf[w]
            denom = f + self.k1 * (1 - self.b + self.b * dl / self._avgdl)
            score += idf * (f * (self.k1 + 1)) / denom
        return score

    def search(self, query: str, n: int = 50,
               domain: Optional[str] = None,
               category: Optional[str] = None,
               library: Optional[str] = None) -> list[tuple[str, float]]:
        """返回 top-n [(card_id, raw_score)] 降序；可按 domain/category/library 过滤。"""
        q = tokenize(query)
        if not q:
            return []
        scored: list[tuple[str, float]] = []
        for i, cid in enumerate(self.card_ids):
            if domain or category or library:
                m = self.meta.get(cid, {})
                if domain and m.get("domain") != domain:
                    continue
                if category and m.get("category") != category:
                    continue
                if library and m.get("library") != library:
                    continue
            s = self._score_doc(q, i)
            if s > 0:
                scored.append((cid, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:n]


def _card_text(card, question_norm: str = "") -> str:
    parts = [card.question or "", question_norm or "", card.solution or ""]
    kp = card.key_points or []
    if isinstance(kp, list):
        parts.extend(str(x) for x in kp)
    return " \n ".join(p for p in parts if p)


def build_corpus(store: "KnowledgeStore"
                 ) -> tuple[list[tuple[str, str]], dict[str, dict], str]:
    """从 store 拉全部 published 卡片构建 BM25 语料 + 元数据 + 签名。

    library 归属以 meta.card_locations 为权威表（shared/personal/team），
    避免把 personal 卡误标成 shared 导致 library 过滤失效。
    """
    cards = store.list_cards(limit=1000000)
    loc_map: dict[str, str] = {}
    try:
        for r in store.meta.execute("SELECT card_id, library FROM card_locations").fetchall():
            if r[0] and r[1]:
                loc_map[r[0]] = r[1]
    except Exception:
        loc_map = {}
    # 规范 Q 并入 BM25 语料：同题多解的不同表述都能被关键词命中
    try:
        from question_norm_store import get_question_norm_store
        norm_map = get_question_norm_store().all_norms()
    except Exception:
        norm_map = {}
    docs: list[tuple[str, str]] = []
    meta: dict[str, dict] = {}
    for c in cards:
        if c.status != "published":
            continue
        docs.append((c.card_id, _card_text(c, norm_map.get(c.card_id, ""))))
        meta[c.card_id] = {
            "domain": c.domain or "",
            "category": c.category or "",
            "library": loc_map.get(c.card_id, "shared"),
        }
    sig = f"{len(docs)}:" + ",".join(sorted(cid for cid, _ in docs))
    return docs, meta, sig


def get_index(store: "KnowledgeStore") -> BM25Index:
    """获取（必要时重建）BM25 索引，按语料签名缓存。"""
    global _INDEX, _SIGNATURE
    docs, meta, sig = build_corpus(store)
    if _INDEX is None or _SIGNATURE != sig:
        _INDEX = BM25Index(docs, meta)
        _SIGNATURE = sig
    return _INDEX


def invalidate() -> None:
    """语料变化后调用（如审核发布新卡），清空缓存。"""
    global _INDEX, _SIGNATURE
    _INDEX = None
    _SIGNATURE = ""
