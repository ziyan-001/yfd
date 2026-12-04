# -*- coding: utf-8 -*-
"""经历侧碎片检索 —— 复用 bm25.BM25Index 对 fragments 做关键词召回。

与 knowledge_search（搜 A 类卡）不同：搜 B 类碎片，支持按人 / 项目 / 期间过滤。
语义召回（embedding）为后续增强，当前 BM25 + 过滤已可跑（方案 §三：不引 FTS5）。

纯函数，由 mcp_server.py 用 @mcp.tool() 注册为 experience_search 工具。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional

# mcp_tools 同目录 + knowledge 根加入 path，确保可独立 import
_MCP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_MCP_DIR))
sys.path.insert(0, str(_MCP_DIR.parent))

from bm25 import BM25Index  # noqa: E402
import fragment_store  # noqa: E402

# 模块级 BM25 缓存：按碎片行数 + TTL 失效（碎片新增/归档后自动重建）
_index_cache: dict = {"idx": None, "count": -1, "ts": 0.0}
_CACHE_TTL = 30  # 秒

# user_id → domain 映射（fragments 表无 domain 列，domain 来自 user_profiles，按部门固化）
_user_domain_cache: dict = {"loaded": False, "map": {}}


def _user_domain(user_id: Optional[str]) -> Optional[str]:
    if not user_id:
        return None
    if not _user_domain_cache["loaded"]:
        try:
            import sqlite3
            con = sqlite3.connect(str(_MCP_DIR.parent / "fragments.db"))
            for r in con.execute("SELECT user_id, domain FROM user_profiles"):
                if r[0]:
                    _user_domain_cache["map"][r[0]] = r[1]
            con.close()
        except Exception:
            pass
        _user_domain_cache["loaded"] = True
    return _user_domain_cache["map"].get(user_id)


def _fragment_text(f: dict) -> str:
    """拼接可检索文本：覆盖 L2 回填字段 + 原始正文 + JSON 列表/断言，避免 summary 短时漏召回。"""
    def _join(v):
        if isinstance(v, list):
            return " ".join(str(x) for x in v if x)
        if isinstance(v, dict):
            return " ".join(str(k) for k in v.keys() if k)
        return str(v) if v else ""
    parts = [
        f.get("topic") or "",
        f.get("experience_type") or "",
        f.get("summary") or "",
        f.get("raw_content") or "",
        _join(f.get("decisions")),
        _join(f.get("action_items")),
        _join(f.get("info_for_me")),
        f.get("derived_experience") or "",
        _join(f.get("evidence")),
    ]
    return " ".join(p for p in parts if p)


def _fragment_meta(f: dict) -> dict:
    return {
        "fragment_id": f.get("fragment_id"),
        "user_id": f.get("user_id"),
        "project_id": f.get("project_id"),
        "date": f.get("date"),
        "week": f.get("week"),
        "topic": f.get("topic"),
        "experience_type": f.get("experience_type"),
        "domain": _user_domain(f.get("user_id")),
        "text": _fragment_text(f),
        "summary": (f.get("summary") or "")[:120],
    }


def _build_index() -> BM25Index:
    s = fragment_store.get_fragment_store()
    # 全量碎片（status=None / clean_status=None 不过滤），上限兜底
    frags = s.list_fragments(status=None, clean_status=None, limit=20000)
    docs = []
    meta = {}
    for f in frags:
        fid = f["fragment_id"]
        docs.append((fid, _fragment_text(f)))
        meta[fid] = _fragment_meta(f)
    return BM25Index(docs, meta)


def get_fragment_index() -> BM25Index:
    """获取（或失效重建）碎片 BM25 索引。"""
    s = fragment_store.get_fragment_store()
    cnt = s.count()
    now = time.time()
    c = _index_cache
    if c["idx"] is None or c["count"] != cnt or (now - c["ts"]) > _CACHE_TTL:
        c["idx"] = _build_index()
        c["count"] = cnt
        c["ts"] = now
    return c["idx"]


def _hit_to_result(h) -> dict:
    return {
        "fragment_id": h.id,
        "score": round(float(h.score), 4),
        "text": h.text,
        "meta": h.meta or {},
    }


def experience_search(
    query: str = "",
    k: int = 10,
    user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    min_score: float = 0.0,
) -> dict:
    """碎片检索：query 为空时退化为窗口过滤（按时间返回），否则 BM25 召回 + 过滤。

    score 归一化到 0~1（max 归一：本次查询最高分 = 1.0），原始分保留在 raw_score。
    min_score 仅对 bm25 模式生效：过滤归一化后低于阈值的结果（0 = 不过滤）。
    返回 {"mode": "bm25"|"window", "results": [{fragment_id, score, raw_score, text, meta}]}。
    """
    if not query or not query.strip():
        s = fragment_store.get_fragment_store()
        frags = s.list_by_window(
            user_id=user_id, project_id=project_id,
            date_from=date_from, date_to=date_to, limit=k,
        )
        return {
            "mode": "window",
            "results": [
                {"fragment_id": f["fragment_id"], "score": 0.0,
                 "text": _fragment_text(f), "meta": _fragment_meta(f)}
                for f in frags
            ],
        }
    idx = get_fragment_index()
    # BM25Index.search 返回 [(id, raw_score)]；多取再过滤，保证过滤后够数
    hits = idx.search(query.strip(), n=max(k * 3, 30))
    candidates = []
    for cid, score in hits:
        m = idx.meta.get(cid, {})
        if user_id and m.get("user_id") != user_id:
            continue
        if project_id and m.get("project_id") != project_id:
            continue
        d = m.get("date") or ""
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        candidates.append({
            "fragment_id": cid,
            "raw_score": round(float(score), 4),
            "text": m.get("text", ""),
            "meta": m,
        })
    # 归一化到 0~1（max 归一：本次查询最高分 = 1.0），再按 min_score 过滤
    if candidates:
        max_s = max(c["raw_score"] for c in candidates)
        for c in candidates:
            c["score"] = round(c["raw_score"] / max_s, 4) if max_s > 0 else 0.0
        if min_score and min_score > 0:
            candidates = [c for c in candidates if c["score"] >= min_score]
    out = candidates[:k]
    return {"mode": "bm25", "results": out}
