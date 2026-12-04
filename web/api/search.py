# -*- coding: utf-8 -*-
"""检索端点：复用 mcp_tools.search 混合检索流水线，API 层做密级过滤与争议排除。

knowledge_search 本身不带密级/争议过滤参数，故在返回后统一过滤（当前 573 张
无压力；数据增长后需下沉过滤到 storage，已在计划预留）。
"""
from __future__ import annotations

import hashlib
import re
import threading
from typing import Optional

from fastapi import APIRouter, Query

import search as mcp_search  # mcp_tools/search.py
import expert_map as mcp_experts  # mcp_tools/expert_map.py
from web import deps

router = APIRouter()

# scope → library（None = 跨库合并）
_SCOPE_LIB = {"public": "shared", "personal": "personal", "all": None}

MODE_TITLE = "title"
MODE_FULLTEXT = "fulltext"
_MODES = {MODE_TITLE, MODE_FULLTEXT}


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _item_get(item, key: str) -> str:
    if isinstance(item, dict):
        return str(item.get(key) or "")
    return str(getattr(item, key, "") or "")


def _dedupe_by_content(items: list) -> tuple[list, int]:
    """合并跨库同内容卡片。

    同一份经验可能同时存在于个人库与共享库，标题与正文完全一致但 card_id 不同。
    以归一化后的标题 + 正文指纹去重，保留排序更靠前（置信度更高）的一条；
    同题不同解不合并，仍由同题多解与冲突提示展示。
    """
    seen: set[str] = set()
    out: list = []
    for item in items:
        q = _norm_text(_item_get(item, "question"))
        s = _norm_text(_item_get(item, "solution"))
        fp = hashlib.sha1((q + "\x1f" + s).encode("utf-8")).hexdigest()
        if fp in seen:
            continue
        seen.add(fp)
        out.append(item)
    return out, len(items) - len(out)


def _record_gap(query: str, user_id: str, top_relevance: float) -> None:
    """隐式采集搜索未命中信号（异步，失败不影响检索响应）。"""
    if not (query or "").strip() or not (user_id or "").strip():
        return

    def _run() -> None:
        try:
            from gap_service import record_query

            record_query("search", query, user_id, top_relevance=top_relevance)
        except Exception:  # noqa: BLE001
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _experts_for(query: str, domain: str = "", limit: int = 3) -> list[dict]:
    """检索零结果时的专家推荐：按查询主题命中，隐私过滤在 expert_map 内部完成。"""
    if not (query or "").strip():
        return []
    try:
        caller = (deps.get_caller_id() or "").strip()
        res = mcp_experts.expert_search(
            query=query, domain=domain or None, limit=limit,
            exclude_user_id=caller or None, viewer_id=caller
        )
        return res.get("experts") or []
    except Exception:  # noqa: BLE001
        return []


def _resolve_search_domain(domain_scope: str, domain: Optional[str],
                           caller: str) -> tuple[str, bool]:
    """解析检索域：own 只允许本人画像域，all 允许显式域或全部域。

    返回 (实际域过滤值, 是否成功解析到本人域)；空字符串表示不过滤。
    """
    return deps.resolve_domain_scope(domain_scope, domain, caller)


def _personal_blocked_ids(caller: str) -> set[str]:
    """当前 caller 不可见的个人卡 ID（个人库按贡献人隔离，跨库检索时统一剔除）。"""
    caller = (caller or "").strip()
    if not caller:
        return set()
    try:
        cards = deps.get_store_dep().list_cards(limit=50000, library="personal")
    except Exception:  # noqa: BLE001
        return set()
    blocked = set()
    for c in cards:
        owner = (getattr(c, "contributor_id", "") or "").strip()
        if owner and owner != caller:
            blocked.add(getattr(c, "card_id", ""))
    return blocked


def _project_visible(obj, caller: str) -> bool:
    """团队项目卡仅项目成员可见；无 project_id 的卡片维持原有口径。"""
    pid = obj.get("project_id", "") if isinstance(obj, dict) else getattr(obj, "project_id", "")
    if not pid:
        return True
    if not caller:
        return False
    try:
        from project_store import get_project_store

        return get_project_store().is_member(pid, caller)
    except Exception:  # noqa: BLE001
        return True


def _title_matches(question: str, terms: list[str]) -> bool:
    """问题标题需包含全部词（空格分词，中文整段子串）。"""
    q = _norm_text(question)
    return all(t in q for t in terms)


def _title_result(card, truncate: int = 400) -> dict:
    """把卡片映射成与混合检索兼容的结果结构，供前端统一渲染。"""
    sol = card.solution or ""
    return {
        "card_id": card.card_id,
        "similarity": float(card.posterior_mean or 0),
        "final_score": float(card.posterior_mean or 0),
        "question": card.question,
        "question_norm": card.question,
        "contributor_id": getattr(card, "contributor_id", "") or "",
        "contributor_name": _name_of(getattr(card, "contributor_id", "") or ""),
        "solution": sol[:truncate] + ("…" if len(sol) > truncate else ""),
        "domain": card.domain,
        "category": card.category,
        "source_url": card.source_url,
        "source_name": card.source_name,
        "key_points": list(card.key_points or []),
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
    }


def _name_of(uid: str) -> str:
    if not uid:
        return ""
    try:
        from user_profile_store import get_user_profile_store

        prof = get_user_profile_store().get(uid) or {}
        return prof.get("name") or uid
    except Exception:
        return uid


def _enrich(results: list[dict]) -> list[dict]:
    """补贡献人姓名与所属项目名称（团队项目卡入口用）。"""
    if not results:
        return results
    store = deps.get_store_dep()
    need = [r.get("card_id") for r in results if not r.get("contributor_id")]
    found = {}
    if need:
        try:
            found = store.get_cards_by_ids([c for c in need if c])
        except Exception:
            found = {}
    pid_name: dict[str, str] = {}
    pids = {r.get("project_id") for r in results if r.get("project_id")}
    if pids:
        try:
            from project_store import get_project_store

            ps = get_project_store()
            for pid in pids:
                p = ps.get(pid) or {}
                pid_name[pid] = p.get("name") or pid
        except Exception:
            pass
    for r in results:
        cid = r.get("card_id")
        if not r.get("contributor_id") and cid in found:
            r["contributor_id"] = getattr(found[cid], "contributor_id", "") or ""
        r["contributor_name"] = _name_of(r.get("contributor_id") or "")
        pid = r.get("project_id") or ""
        r["project_name"] = pid_name.get(pid, pid)
    return results


def _title_search(
    query: str,
    library: Optional[str],
    domain: Optional[str],
    k: int,
    offset: int,
    exclude_disputed: bool,
    max_rank: int,
) -> tuple[list[dict], int, int]:
    """标题检索：仅在 question 字段做包含匹配，按置信度降序。"""
    store = deps.get_store_dep()
    caller = (deps.get_caller_id() or "").strip()
    blocked_personal = _personal_blocked_ids(caller)
    terms = [t for t in _norm_text(query).split(" ") if t]
    if not terms:
        return [], 0, 0
    cards = store.list_cards(limit=20000, library=library, domain=domain)
    hits = []
    for c in cards:
        if getattr(c, "card_id", "") in blocked_personal:
            continue
        if getattr(c, "status", "published") != "published":
            continue
        if exclude_disputed and getattr(c, "disputed", False):
            continue
        if deps.class_rank(getattr(c, "classification", None)) > max_rank:
            continue
        if not _project_visible(c, caller):
            continue
        if not _title_matches(getattr(c, "question", ""), terms):
            continue
        hits.append(c)
    hits.sort(
        key=lambda c: (float(c.posterior_mean or 0), int(c.verify_count or 0)),
        reverse=True,
    )
    hits, merged = _dedupe_by_content(hits)
    total = len(hits)
    return [_title_result(c) for c in hits[offset:offset + k]], total, merged


@router.get("/api/search/overview")
def api_search_overview(limit: int = Query(8, ge=1, le=20)):
    """搜索页默认内容：全站汇总 + 高置信推荐卡片。"""
    store = deps.get_store_dep()
    max_rank = deps.class_rank(deps.get_user_max_classification())
    cards = store.list_cards(library="shared", limit=5000)
    visible = [c for c in cards if deps.class_rank(getattr(c, "classification", None)) <= max_rank]

    domains = {getattr(c, "domain", None) for c in visible if getattr(c, "domain", None)}
    contributors = {getattr(c, "contributor_id", None) for c in visible
                    if getattr(c, "contributor_id", None)}
    answers = [c for c in visible if (getattr(c, "solution", "") or "").strip()]

    def _score(c):
        return (float(getattr(c, "posterior_mean", 0) or getattr(c, "confidence", 0) or 0),
                int(getattr(c, "verify_count", 0) or 0))

    # 推荐位优先展示中文卡片；库内暂无中文时回退全量
    _cjk = re.compile(r"[\u4e00-\u9fff]")

    def _has_cn(c):
        text = (getattr(c, "question", "") or "") + (getattr(c, "solution", "") or "")
        return bool(_cjk.search(text))

    cn_answers = [c for c in answers if _has_cn(c)]
    pool = cn_answers or answers
    featured = sorted(pool, key=_score, reverse=True)[:limit]
    return {
        "ok": True,
        "stats": {
            "domains": len(domains),
            "contributors": len(contributors),
            "cards": len(visible),
            "answers": len(answers),
        },
        "featured": [{
            "card_id": getattr(c, "card_id", ""),
            "question": getattr(c, "question", ""),
            "solution": (getattr(c, "solution", "") or "")[:180],
            "confidence": getattr(c, "posterior_mean", None) or getattr(c, "confidence", None),
            "authority_level": getattr(c, "authority_level", None),
            "classification": getattr(c, "classification", None),
            "domain": getattr(c, "domain", None),
            "verify_count": getattr(c, "verify_count", 0),
            "disputed": bool(getattr(c, "disputed", False)),
        } for c in featured],
    }


@router.get("/api/search")
def api_search(
    q: str = Query("", description="自然语言搜索词"),
    scope: str = Query("all", description="public / personal / all"),
    k: int = Query(10, ge=1, le=50, description="返回条数"),
    offset: int = Query(0, ge=0, description="分页偏移（预留）"),
    domain: Optional[str] = Query(None, description="业务域过滤"),
    domain_scope: str = Query("all", description="own=本域 / all=全域"),
    exclude_disputed: bool = Query(False, description="排除争议卡"),
    mode: str = Query(MODE_TITLE, description="title=标题检索 / fulltext=全文混合检索"),
):
    query = (q or "").strip()
    mode = (mode or MODE_TITLE).strip().lower()
    if mode not in _MODES:
        mode = MODE_TITLE
    library = _SCOPE_LIB.get(scope)
    max_rank = deps.class_rank(deps.get_user_max_classification())
    caller = (deps.get_caller_id() or "").strip()
    domain_filter, domain_resolved = _resolve_search_domain(domain_scope, domain, caller)

    if mode == MODE_TITLE:
        page, matched, merged = _title_search(
            query, library, domain_filter, k, offset, exclude_disputed, max_rank,
        )
        page = _enrich(page)
        _record_gap(query, caller, 1.0 if matched > 0 else 0.0)
        return {
            "results": page,
            "experts": _experts_for(query, domain_filter) if query else [],
            "meta": {
                "query": query,
                "query_used": query,
                "rewritten": False,
                "scope": scope,
                "mode": mode,
                "matched": matched,
                "returned": len(page),
                "duplicates_merged": merged,
                "filters": {
                    "exclude_disputed": exclude_disputed,
                    "max_classification": deps.get_user_max_classification(),
                    "domain": domain_filter,
                    "domain_scope": (domain_scope or "all").lower(),
                    "domain_resolved": domain_resolved,
                },
            },
        }

    # 过采样以抵消过滤后的截断（过滤掉的条数不确定，先多拉再筛）
    fetch_k = max((k + offset) * 3, k + offset)
    results, meta = mcp_search.knowledge_search_ex(
        query, k=fetch_k, library=library, domain=domain_filter, return_meta=True
    )

    filtered = []
    blocked_personal = _personal_blocked_ids(caller)
    for r in results:
        if r.get("card_id") in blocked_personal:
            continue
        if exclude_disputed and r.get("disputed"):
            continue
        if deps.class_rank(r.get("classification")) > max_rank:
            continue
        if not _project_visible(r, caller):
            continue
        filtered.append(r)

    filtered, merged = _dedupe_by_content(filtered)
    page = _enrich(filtered[offset : offset + k])
    top_rel = float(filtered[0].get("similarity") or 0.0) if filtered else 0.0
    _record_gap(query, caller, top_rel)

    return {
        "results": page,
        "experts": _experts_for(query, domain_filter) if query else [],
        "meta": {
            "query": query,
            "query_used": meta.get("query_used"),
            "rewritten": meta.get("rewritten"),
            "scope": scope,
            "mode": mode,
            "matched": len(filtered),
            "returned": len(page),
            "duplicates_merged": merged,
            "embedding_available": meta.get("embedding_available"),
            "filters": {
                "exclude_disputed": exclude_disputed,
                "max_classification": deps.get_user_max_classification(),
                "domain": domain_filter,
                "domain_scope": (domain_scope or "all").lower(),
                "domain_resolved": domain_resolved,
            },
        },
    }
