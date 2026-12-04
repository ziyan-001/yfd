# -*- coding: utf-8 -*-
"""日报相关经验推送（日报 confirmed 后触发）。

对应《日报相关经验推送设计方案》。链路：
  日报 confirmed → 取当日碎片 topic（去重，空则 summary 兜底）
  → 逐 topic 检索公开库（同域可配） → relevance 硬门槛 → final_score 排序
  → 跨 topic 去重（同卡留最高 relevance） → 排除已推送（幂等）
  → top-M 写回日报 pushed_public_refs

不新增表：复用 daily_report_store.add_pushed_ref / pushed_public_refs 字段。
精度优先于召回：relevance 做硬门槛保证真相关，final_score 在相关卡里挑最优。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from mcp_tools.chat import confidence_label
from mcp_tools.search import knowledge_search_ex
from mcp_tools.search_config import SearchConfig, get_config
from mcp_tools.visibility import is_within_classification

if TYPE_CHECKING:
    from storage import KnowledgeStore

_MCP_DIR = Path(__file__).resolve().parent
_KNOWLEDGE_DIR = _MCP_DIR.parent

_domain_cache: dict[str, str] = {}
_domain_loaded = False


def _user_domain(user_id: Optional[str]) -> Optional[str]:
    """取用户所属域（fragments.db 的 user_profiles.domain），用于同域过滤。"""
    global _domain_loaded
    if not user_id:
        return None
    if not _domain_loaded:
        try:
            con = sqlite3.connect(str(_KNOWLEDGE_DIR / "fragments.db"))
            for r in con.execute("SELECT user_id, domain FROM user_profiles"):
                if r[0] and r[1]:
                    _domain_cache[r[0]] = r[1]
            con.close()
        except Exception:
            pass
        _domain_loaded = True
    return _domain_cache.get(user_id)


def _collect_topics(report: dict) -> tuple[list[str], bool]:
    """取当日碎片 topic（去重、过滤空）；全空时用 summary 前 200 字兜底。

    Returns: (topics, fallback_used)
    """
    from fragment_store import get_fragment_store

    frag_ids = report.get("fragments") or []
    topics: list[str] = []
    if frag_ids:
        try:
            frags = get_fragment_store().list_by_ids(list(frag_ids))
        except Exception:
            frags = []
        for f in frags:
            t = (f.get("topic") or "").strip()
            if t and t not in topics:
                topics.append(t)
    if topics:
        return topics, False
    summary = (report.get("summary") or "").strip()
    if summary:
        return [summary[:200]], True
    return [], False


def _title_hit(topic: str, hit: dict) -> bool:
    """标题/标签确定性命中：相似度被 BM25 上限压到 0.6 时仍能识别真相关。

    仅在卡片标题、规范 Q 或标签里出现该主题（含词表别名）时放行，
    不降低整体 similarity 门槛，避免噪声卡片借道进入推送。
    """
    text = " ".join([
        str(hit.get("question") or ""),
        str(hit.get("question_norm") or ""),
        " ".join(str(x) for x in (hit.get("tags") or [])),
    ]).lower()
    topic = (topic or "").strip().lower()
    if not text or not topic:
        return False
    if topic in text:
        return True
    try:
        from mcp_tools.expert_map import TOPIC_ALIASES, extract_topics, normalize_topic

        canon = normalize_topic(topic)
        if canon and canon in set(extract_topics(text)):
            return True
        for alias in TOPIC_ALIASES.get(canon, []):
            if len(alias) >= 2 and alias.lower() in text:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def push_relevant_cards(
    report_id: str,
    store: "KnowledgeStore | None" = None,
    cfg=None,
    max_classification: str = "L4",
) -> dict:
    """对已确认日报执行经验推送（幂等：重复调用不会重复推同一张卡）。

    Params:
      report_id: 日报 id。
      store: KnowledgeStore；None 取默认全局库。
      cfg: 覆盖 SearchConfig；None 读取持久化配置。
      max_classification: 调用方密级上限（默认 L4 不额外限制）；
        超密级卡片不会被写入日报 pushed_public_refs。
    Returns:
      dict: {ok, report_id, user_id, domain, topics, fallback, pushed, count, skipped}
    """
    from daily_report_store import get_daily_report_store

    drs = get_daily_report_store()
    report = drs.get(report_id)
    if not report:
        return {"ok": False, "error": "report_not_found",
                "report_id": report_id, "pushed": [], "count": 0}

    config = cfg or get_config(store)
    if not config.push_enable:
        return {"ok": True, "report_id": report_id, "pushed": [], "count": 0,
                "skipped": "push_disabled"}

    user_id = report.get("user_id") or ""
    domain = _user_domain(user_id) if config.push_same_domain else None

    # 幂等封顶：已推满上限的日报不再推（重复 confirm 不会累积超过 push_max_count）
    already = set(report.get("pushed_public_refs") or [])
    max_count = max(1, int(config.push_max_count))
    if len(already) >= max_count:
        return {"ok": True, "report_id": report_id, "user_id": user_id,
                "domain": domain, "topics": [], "fallback": False,
                "pushed": [], "count": 0, "skipped": "already_pushed"}

    topics, fallback = _collect_topics(report)
    if not topics:
        return {"ok": True, "report_id": report_id, "user_id": user_id,
                "domain": domain, "topics": [], "fallback": False,
                "pushed": [], "count": 0, "skipped": "no_topic_no_summary"}
    topics = topics[: max(1, int(config.push_max_topics))]

    min_rel = float(config.push_min_relevance)
    per_topic = max(1, int(config.push_per_topic))
    # topic 已是清洗后的关键词，无需再走 LLM 改写（确定性 + 省调用）
    search_cfg = SearchConfig.from_dict(
        {**config.to_dict(), "search_rewrite_mode": "off", "enable_query_rewrite": False})

    # 逐 topic 检索：过滤硬门槛 → 按 final_score 降序取 per_topic 张 → 跨 topic 合并去重
    candidates: dict[str, dict] = {}
    for topic in topics:
        try:
            hits = knowledge_search_ex(topic, k=10, config=search_cfg, store=store,
                                       library="shared", domain=domain)
        except Exception:
            continue
        # knowledge_search 已按 final_score 降序
        taken = 0
        for h in hits:
            rel = float(h.get("similarity") or 0.0)
            if rel < min_rel and not _title_hit(topic, h):
                continue
            # 统一密级口径：超密级卡片不得写入日报推送记录
            if not is_within_classification(h, max_classification):
                continue
            cid = h.get("card_id")
            if not cid:
                continue
            rec = {
                "card_id": cid,
                "question": h.get("question") or "",
                "relevance": round(rel, 4),
                "final_score": round(float(h.get("final_score") or 0.0), 4),
                "matched_topic": topic,
                "source_name": h.get("source_name") or "",
                "source_url": h.get("source_url") or "",
                "confidence_label": confidence_label(h),
            }
            prev = candidates.get(cid)
            if prev is None or rec["relevance"] > prev["relevance"]:
                candidates[cid] = rec
            taken += 1
            if taken >= per_topic:
                break

    # 排除该日报已推送的卡（幂等）
    pool = [r for r in candidates.values() if r["card_id"] not in already]

    # 排序取 top-M，并受剩余配额约束（已推数量 + 本次 ≤ max_count）
    pool.sort(key=lambda x: (-x["final_score"], -x["relevance"]))
    quota = max_count - len(already)
    chosen = pool[:quota]

    for r in chosen:
        drs.add_pushed_ref(report_id, r["card_id"])

    if not candidates:
        skipped_reason = "no_match"
    elif not chosen:
        skipped_reason = "all_already_pushed"
    else:
        skipped_reason = None

    return {
        "ok": True,
        "report_id": report_id,
        "user_id": user_id,
        "domain": domain,
        "topics": topics,
        "fallback": fallback,
        "pushed": chosen,
        "count": len(chosen),
        "skipped": skipped_reason,
    }
