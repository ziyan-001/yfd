# -*- coding: utf-8 -*-
"""经历回顾聚合（零 LLM）—— 对话与前端共用的结构化经历概览。

对齐《经历总结Agent设计方案》§5.2 / §5.3 / §5.4：
  - experience_review：按人/期间/项目聚合统计、项目归纳、关键进展、决策、阻塞与贡献卡
  - resolve_period：中文时间词 → date_from / date_to
  - match_project：项目字典匹配
  - detect_intent：对话意图路由（规则，不依赖 LLM）

纯函数层，由 mcp_server.py 注册为 MCP 工具，也被 chat 的 node_route_intent 直接调用。
"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
sys.path.insert(0, str(_KNOWLEDGE_DIR / "mcp_tools"))

import fragment_store  # noqa: E402
import daily_report_store  # noqa: E402
import project_store  # noqa: E402

_DEFAULT_BUCKETS = ["progress", "decision", "blocker", "learning", "other"]
_EXP_TYPE_TO_BUCKET = {
    "decision": "decision",
    "pitfall": "blocker",
    "result": "progress",
    "reflection": "learning",
}
_EXPERIENCE_WORDS = (
    "做了什么", "干了什么", "做了哪些", "完成了什么", "经历", "回顾", "复盘",
    "周报", "月报", "总结", "进展", "产出", "工作内容", "忙了什么",
)
_MIXED_WORDS = ("差异", "对比", "区别", "公开", "通用", "竞品")
_CARD_WORDS = ("贡献", "经验卡", "卡片", "哪些经验")
_NEAR_RE = re.compile(r"近\s*(\d+)\s*天")
_FULL_DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_MONTH_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_YEAR_MONTH_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")
_MONTH_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月")


# ============================================================= 基础辅助
def _bucket_of(f: dict) -> str:
    """桶口径与 experience_tools / 日报 Agent 一致。"""
    b = (f.get("bucket") or "").strip()
    if b in _DEFAULT_BUCKETS:
        return b
    et = (f.get("experience_type") or "").strip()
    return _EXP_TYPE_TO_BUCKET.get(et, "other")


def _evidence_valid(f: dict) -> dict:
    """仅保留绑定了 capture_id 的断言。"""
    ev = f.get("evidence")
    valid: dict = {}
    if isinstance(ev, dict):
        for claim, cap_ids in ev.items():
            if isinstance(cap_ids, list) and cap_ids:
                valid[claim] = cap_ids
    return valid


def _evidence_caps(f: dict) -> list[str]:
    caps: list[str] = []
    if f.get("capture_id"):
        caps.append(f["capture_id"])
    for cap_ids in _evidence_valid(f).values():
        for c in cap_ids:
            if c not in caps:
                caps.append(c)
    return caps


def _text_of(f: dict, limit: int = 120) -> str:
    t = (f.get("summary") or f.get("topic") or "").strip()
    return t[:limit]


def _card_tier(card) -> str:
    """A 类卡质量分层：verified / disputed / pending（与 experience_summary 同口径）。"""
    if bool(getattr(card, "disputed", False)):
        return "disputed"
    if int(getattr(card, "verify_count", 0) or 0) > 0 and int(getattr(card, "solved", 0) or 0) > 0:
        return "verified"
    return "pending"


# ============================================================= 时间解析
def resolve_period(text: str, now: Optional[datetime] = None) -> Optional[dict]:
    """中文时间词 → {date_from, date_to, label}；未命中返回 None。

    覆盖：今天/昨天/本周/上周/本月/上个月/近 N 天/本季度/上季度。
    """
    q = text or ""
    today = (now or datetime.now()).date()

    m = _NEAR_RE.search(q)
    if m:
        n = max(1, int(m.group(1)))
        start = today - timedelta(days=n - 1)
        return {"date_from": start.isoformat(), "date_to": today.isoformat(),
                "label": f"近{n}天"}

    # 指定日期：2026年10月21日 / 10月21日 / 10月21号
    try:
        m = _FULL_DATE_RE.search(q)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            day = date(y, mo, d)
            return {"date_from": day.isoformat(), "date_to": day.isoformat(),
                    "label": f"{y}年{mo}月{d}日"}
        m = _MONTH_DATE_RE.search(q)
        if m:
            mo, d = int(m.group(1)), int(m.group(2))
            y = today.year if mo <= today.month else today.year - 1
            day = date(y, mo, d)
            return {"date_from": day.isoformat(), "date_to": day.isoformat(),
                    "label": f"{mo}月{d}日"}
    except ValueError:
        pass

    # 指定月份：2026年10月 / 10月（未写年份时取最近一次）
    try:
        m = _YEAR_MONTH_RE.search(q)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            start = date(y, mo, 1)
            end = date(y + (mo == 12), (mo % 12) + 1, 1) - timedelta(days=1)
            return {"date_from": start.isoformat(), "date_to": end.isoformat(),
                    "label": f"{y}年{mo}月"}
        m = _MONTH_RE.search(q)
        if m:
            mo = int(m.group(1))
            y = today.year if mo <= today.month else today.year - 1
            start = date(y, mo, 1)
            end = date(y + (mo == 12), (mo % 12) + 1, 1) - timedelta(days=1)
            return {"date_from": start.isoformat(), "date_to": end.isoformat(),
                    "label": f"{y}年{mo}月"}
    except ValueError:
        pass

    if "今天" in q:
        d = today.isoformat()
        return {"date_from": d, "date_to": d, "label": "今天"}
    if "昨天" in q:
        d = (today - timedelta(days=1)).isoformat()
        return {"date_from": d, "date_to": d, "label": "昨天"}

    if "上周" in q:
        this_monday = today - timedelta(days=today.weekday())
        start = this_monday - timedelta(days=7)
        end = this_monday - timedelta(days=1)
        return {"date_from": start.isoformat(), "date_to": end.isoformat(), "label": "上周"}
    if "本周" in q or "这周" in q:
        start = today - timedelta(days=today.weekday())
        return {"date_from": start.isoformat(), "date_to": today.isoformat(), "label": "本周"}

    if "上个月" in q or "上月" in q:
        first_this = today.replace(day=1)
        end = first_this - timedelta(days=1)
        start = end.replace(day=1)
        return {"date_from": start.isoformat(), "date_to": end.isoformat(), "label": "上个月"}
    if "本月" in q or "这个月" in q:
        start = today.replace(day=1)
        return {"date_from": start.isoformat(), "date_to": today.isoformat(), "label": "本月"}

    if "本季度" in q or "这季度" in q:
        qidx = (today.month - 1) // 3
        start = date(today.year, qidx * 3 + 1, 1)
        return {"date_from": start.isoformat(), "date_to": today.isoformat(), "label": "本季度"}
    if "上季度" in q:
        qidx = (today.month - 1) // 3
        if qidx == 0:
            start = date(today.year - 1, 10, 1)
            end = date(today.year - 1, 12, 31)
        else:
            start = date(today.year, (qidx - 1) * 3 + 1, 1)
            end = date(today.year, qidx * 3, 1) - timedelta(days=1)
        return {"date_from": start.isoformat(), "date_to": end.isoformat(), "label": "上季度"}
    return None


# ============================================================= 项目匹配
def match_project(text: str) -> Optional[dict]:
    """项目 id / 全名 / 名称 token 匹配；多个命中取匹配串最长者。"""
    q = text or ""
    if not q:
        return None
    try:
        projects = project_store.get_project_store().list_projects(limit=200) or []
    except Exception:
        return None
    best: Optional[dict] = None
    best_len = 0
    for p in projects:
        pid = p.get("project_id") or ""
        name = p.get("name") or ""
        if pid and pid in q and len(pid) > best_len:
            best = {"project_id": pid, "name": name, "matched": pid}
            best_len = len(pid)
        if not name:
            continue
        candidates = [name]
        candidates += [t for t in re.split(r"[\s、（）()\-_/]+", name) if len(t) >= 3]
        for token in candidates:
            if token and token in q and len(token) > best_len:
                best = {"project_id": pid, "name": name, "matched": token}
                best_len = len(token)
    return best


# ============================================================= 意图识别
def detect_intent(query: str, user_id: str = "") -> dict:
    """规则意图路由：card_contribution / mixed / experience / clarify / knowledge。

    返回 {intent, date_from, date_to, period_label, project_id, project_name,
          include_cards, message}。
    """
    q = query or ""
    period = resolve_period(q)
    project = match_project(q)
    has_exp = any(w in q for w in _EXPERIENCE_WORDS)
    has_mixed = any(w in q for w in _MIXED_WORDS)

    def _base(intent: str) -> dict:
        return {
            "intent": intent,
            "date_from": period["date_from"] if period else None,
            "date_to": period["date_to"] if period else None,
            "period_label": period["label"] if period else None,
            "project_id": project["project_id"] if project else None,
            "project_name": project["name"] if project else None,
            "include_cards": True,
            "message": "",
        }

    # 1) 贡献卡
    if any(w in q for w in _CARD_WORDS) and "我" in q:
        info = _base("card_contribution")
        info["period_label"] = info["period_label"] or "全部"
        return info

    # 2) 混合：先经历后公开
    if has_mixed and (has_exp or period):
        info = _base("mixed")
        if not period:
            end = datetime.now().date()
            start = end - timedelta(days=6)
            info["date_from"] = start.isoformat()
            info["date_to"] = end.isoformat()
            info["period_label"] = "近7天"
        return info

    # 3) 纯经历
    if (period and has_exp) or (project and (has_exp or "做了什么" in q)):
        info = _base("experience")
        if not period:
            end = datetime.now().date()
            start = end - timedelta(days=6)
            info["date_from"] = start.isoformat()
            info["date_to"] = end.isoformat()
            info["period_label"] = "近7天"
        # 4) 提了项目但字典匹配不到 → 追问一次，不默认
        if "项目" in q and not project:
            info["intent"] = "clarify"
            info["message"] = "未匹配到具体项目，请补充项目名称（或直接说明时间范围）。"
        return info

    return _base("knowledge")


# ============================================================= 聚合
def experience_review(
    user_id: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    project_id: Optional[str] = None,
    query: str = "",
    include_cards: bool = True,
    card_limit: int = 10,
    period_label: Optional[str] = None,
) -> dict:
    """按用户/期间/项目聚合经历概览、关键进展、决策、阻塞与贡献卡（零 LLM）。

    query 非空时仅在窗口内用 BM25 收窄，不扩大时间范围。
    """
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(
        user_id=user_id or None, project_id=project_id or None,
        date_from=date_from, date_to=date_to, limit=2000,
    )

    # query 收窄（窗口内求交，搜索异常不阻断）
    if query and query.strip() and frags:
        try:
            from mcp_tools import experience_search as _exp
            hits = _exp.experience_search(
                query, k=500, user_id=user_id or None, project_id=project_id or None,
                date_from=date_from, date_to=date_to,
            ).get("results") or []
            keep = {h["fragment_id"] for h in hits}
            frags = [f for f in frags if f["fragment_id"] in keep]
        except Exception:
            pass

    reports = daily_report_store.get_daily_report_store().list_by_window(
        user_id=user_id, date_from=date_from, date_to=date_to,
        report_type="daily", limit=2000,
    )

    by_bucket = {b: 0 for b in _DEFAULT_BUCKETS}
    for f in frags:
        by_bucket[_bucket_of(f)] = by_bucket.get(_bucket_of(f), 0) + 1

    # 项目归纳
    proj_counts: dict[str, int] = {}
    for f in frags:
        pid = f.get("project_id") or ""
        if pid:
            proj_counts[pid] = proj_counts.get(pid, 0) + 1
    pstore = project_store.get_project_store()
    projects = []
    for pid, n in sorted(proj_counts.items(), key=lambda x: -x[1]):
        p = pstore.get(pid) or {}
        projects.append({"project_id": pid, "name": p.get("name") or pid, "fragments": n})

    # 关键进展：progress+evidence 优先，不足 8 条用其他有 evidence 的补
    highlights: list[dict] = []
    used: set[str] = set()
    for f in frags:
        if len(highlights) >= 8:
            break
        if _bucket_of(f) == "progress" and _evidence_valid(f) and f.get("fragment_id") not in used:
            highlights.append({
                "text": _text_of(f), "fragment_ids": [f["fragment_id"]],
                "evidence": _evidence_caps(f),
            })
            used.add(f["fragment_id"])
    for f in frags:
        if len(highlights) >= 8:
            break
        if f.get("fragment_id") in used:
            continue
        caps = _evidence_caps(f)
        if caps:
            highlights.append({
                "text": _text_of(f), "fragment_ids": [f["fragment_id"]],
                "evidence": caps,
            })
            used.add(f["fragment_id"])

    decisions = []
    blockers = []
    for f in frags:
        b = _bucket_of(f)
        if b == "decision":
            dec = f.get("decisions")
            text = dec[0] if isinstance(dec, list) and dec else _text_of(f, 60)
            decisions.append({"text": text, "date": f.get("date"),
                              "fragment_id": f.get("fragment_id")})
        elif b == "blocker":
            blockers.append({"text": _text_of(f, 60), "date": f.get("date"),
                             "fragment_id": f.get("fragment_id")})

    # 贡献卡三条链路并集去重
    contributed_cards: list[dict] = []
    if include_cards:
        ids: list[str] = []
        for f in frags:
            cid = f.get("derived_experience")
            if cid:
                ids.append(cid)
        for r in reports:
            for cid in (r.get("derived_experiences") or []):
                if cid:
                    ids.append(cid)
        try:
            from storage import get_store
            store = get_store()
            for card in store.list_cards_by_contributor(
                user_id, date_from=date_from, date_to=date_to, limit=max(card_limit, 50)
            ):
                ids.append(card.card_id)
        except Exception:
            store = None
        ids = list(dict.fromkeys(ids))[:max(0, int(card_limit))]
        if ids:
            try:
                from storage import get_store
                store = store or get_store()
                found = store.get_cards_by_ids(ids)
            except Exception:
                found = {}
            for cid in ids:
                card = found.get(cid)
                if card is None:  # 不编造不存在的卡
                    continue
                pid = getattr(card, "project_id", "") or ""
                contributed_cards.append({
                    "card_id": card.card_id,
                    "question": card.question,
                    "tier": _card_tier(card),
                    "confidence": round(float(card.posterior_mean or card.confidence or 0.0), 4),
                    "verify_count": int(card.verify_count or 0),
                    "origin_report_id": card.origin_report_id or "",
                    "contributed_date": card.contributed_date or "",
                    "project_id": pid,
                    "project_name": ((pstore.get(pid) or {}).get("name") or pid) if pid else "",
                })

    label = period_label
    if not label:
        if date_from and date_to:
            label = f"{date_from} ~ {date_to}"
        elif date_from:
            label = f"{date_from} 起"
        elif date_to:
            label = f"截至 {date_to}"
        else:
            label = "全部"

    empty = not frags and not reports and not contributed_cards
    out = {
        "mode": "experience_review",
        "period": {"from": date_from, "to": date_to, "label": label},
        "user_id": user_id,
        "stats": {
            "fragments": len(frags),
            "reports": len(reports),
            "cards": len(contributed_cards),
            "by_bucket": by_bucket,
        },
        "projects": projects,
        "highlights": highlights,
        "decisions": decisions,
        "blockers": blockers,
        "contributed_cards": contributed_cards,
        "degraded": False,
        "empty": empty,
    }
    if empty:
        out["message"] = "该期间暂无可回顾的经历记录"
    return out
