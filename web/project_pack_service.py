# -*- coding: utf-8 -*-
"""项目知识资产包业务层（确定性规则优先，LLM 仅做可选改写）。

职责边界：
  - 权限：项目成员校验统一在此层完成，API 层不重复判断；
  - 来源：项目信息 / 成员 / 团队项目卡 / 关联共享卡 / 项目碎片 / 待办 / 日报；
  - 生成：九章节规则筛选 + 去重 + 证据绑定 + 脱敏 + 模板拼接；
  - 版本：draft → published → archived，支持撤回、差异对比与回滚（发布旧版本）；
  - 自动触发：source_signature 变化检测、章节指纹、事件去抖、负责人通知。

所有写操作都写 project_pack_reviews 审计；资产包默认项目私有。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional

from project_pack_store import get_project_pack_store
from project_store import get_project_store

# 九章节：类型 / 标题 / 排序
SECTIONS: list[tuple[str, str, int]] = [
    ("overview", "项目概览", 0),
    ("architecture", "架构与模块", 1),
    ("decisions", "关键决策", 2),
    ("pitfalls", "踩坑与规避", 3),
    ("release_ops", "上线与运维注意事项", 4),
    ("incidents", "常见故障与处置", 5),
    ("open_issues", "开放问题与待办", 6),
    ("roles", "关键角色", 7),
    ("related_cards", "相关经验卡索引", 8),
]
SECTION_TITLES = {k: t for k, t, _ in SECTIONS}
SECTION_ORDER = {k: o for k, _, o in SECTIONS}
DEFAULT_SECTIONS = [k for k, _, _ in SECTIONS]

# 每节候选上限（内容不足时显示待补充，不用低质内容凑数）
SECTION_LIMIT = 8

# 可见范围：项目私有 / 领域可见 / 全公司可见
VISIBILITY = {"project": "项目私有（仅项目成员）", "domain": "领域可见", "company": "全公司可见"}


class PackError(Exception):
    """业务错误：code 供 API 映射 HTTP 状态码。"""

    def __init__(self, code: str, message: str = "", detail: Any = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.detail = detail or {}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _setting(key: str, default: Any = None) -> Any:
    try:
        from web.config_store import load_settings

        return load_settings().get(key, default)
    except Exception:
        return default


def _max_rank() -> int:
    try:
        from web import deps

        return deps.class_rank(deps.get_user_max_classification())
    except Exception:
        return 4


def _rank(v: Optional[str]) -> int:
    try:
        from web import deps

        return deps.class_rank(v)
    except Exception:
        return 1


def _user_name(uid: str) -> str:
    try:
        from user_profile_store import get_user_profile_store

        prof = get_user_profile_store().get(uid) or {}
        return prof.get("name") or uid
    except Exception:
        return uid


def _user_domain(uid: str) -> str:
    try:
        from user_profile_store import get_user_profile_store

        prof = get_user_profile_store().get(uid) or {}
        return prof.get("domain") or ""
    except Exception:
        return ""


# ============================================================= 权限
def require_member(project_id: str, viewer_id: str, need_owner: bool = False) -> dict:
    """项目访问校验：非成员统一 project_not_found（不泄露项目存在性）。"""
    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise PackError("project_not_found", "项目不存在")
    if not viewer_id or not ps.is_member(project_id, viewer_id):
        raise PackError("project_not_found", "项目不存在或无权访问")
    if need_owner and project.get("owner_id") != viewer_id:
        raise PackError("owner_only", "仅项目负责人可执行该操作")
    project = dict(project)
    project["viewer_role"] = "owner" if project.get("owner_id") == viewer_id else "member"
    return project


def project_visibility(project_id: str) -> str:
    st = get_project_pack_store().get_state(project_id) or {}
    return st.get("visibility") or "project"


# ============================================================= 来源收集
def _fragment_visible(f: dict) -> bool:
    """项目碎片准入：仅项目关联且非私有；个人碎片需显式确认共享。"""
    if not f.get("project_id"):
        return False
    vis = (f.get("visibility") or "personal").lower()
    if vis in ("team", "project", "public", "shared"):
        return True
    meta = f.get("meta") or {}
    if isinstance(meta, dict) and meta.get("share_to_project"):
        return True
    return False


def collect_sources(project_id: str) -> dict:
    """按 project_id 汇总项目上下文（团队卡、关联共享卡、项目碎片、待办）。"""
    ps = get_project_store()
    project = ps.get(project_id)
    if not project:
        raise PackError("project_not_found", "项目不存在")

    members = []
    for m in ps.list_members(project_id):
        uid = m.get("user_id") or ""
        members.append({
            "user_id": uid,
            "name": _user_name(uid),
            "role": m.get("role") or "member",
            "joined_at": m.get("joined_at") or "",
            "domain": _user_domain(uid),
        })

    from storage import get_store

    store = get_store()
    max_rank = _max_rank()
    team_cards = [
        c for c in store.list_cards_by_project(project_id, library="team", limit=200)
        if getattr(c, "status", "published") == "published"
        and _rank(getattr(c, "classification", None)) <= max_rank
    ]

    # 项目碎片：仅 project_id 匹配且已显式共享才进入资产包正文；
    # 未共享的个人碎片只用于「日报 / 待办 → 项目」的关联判断，不展示原文。
    all_project_frags: list[dict] = []
    try:
        from fragment_store import get_fragment_store

        all_project_frags = get_fragment_store().list_by_window(project_id=project_id, limit=1000)
    except Exception:
        all_project_frags = []
    fragments = [f for f in all_project_frags if _fragment_visible(f)]

    # 关联共享卡：项目 fragment 提炼出的共享卡 + project_id 直接匹配的共享卡
    related_ids: set[str] = set()
    for f in all_project_frags:
        cid = f.get("derived_experience")
        if cid:
            related_ids.add(cid)
    for c in store.list_cards_by_project(project_id, library="shared", limit=200):
        related_ids.add(c.card_id)
    shared_cards = []
    if related_ids:
        try:
            found = store.get_cards_by_ids(list(related_ids))
        except Exception:
            found = {}
        for cid, c in found.items():
            if getattr(c, "visibility", "") == "public" \
                    and _rank(getattr(c, "classification", None)) <= max_rank:
                shared_cards.append(c)

    # 待办：只取 source_ref 指向项目相关日报的待办（避免把个人无关待办带进项目包）
    project_reports: dict[str, dict] = {}
    if all_project_frags:
        frag_ids = {f.get("fragment_id") for f in all_project_frags if f.get("fragment_id")}
        try:
            from daily_report_store import get_daily_report_store

            for r in get_daily_report_store().list_reports(limit=500):
                if frag_ids & set(r.get("fragments") or []):
                    project_reports[r.get("report_id")] = r
        except Exception:
            pass
    todos: list[dict] = []
    try:
        from todo_store import get_todo_store

        ts = get_todo_store()
        for m in members:
            for t in ts.list(m["user_id"], status="all", sync=False).get("items", []):
                ref = t.get("source_ref") or ""
                if ref and ref in project_reports:
                    todos.append(t)
    except Exception:
        todos = []

    # 碎片 → 日报映射（证据补链）
    frag_report: dict[str, str] = {}
    for rid, r in project_reports.items():
        for fid in (r.get("fragments") or []):
            frag_report[fid] = rid

    return {
        "project": dict(project),
        "members": members,
        "team_cards": team_cards,
        "shared_cards": shared_cards,
        "fragments": fragments,
        "todos": todos,
        "reports": list(project_reports.values()),
        "frag_report": frag_report,
    }


# ============================================================= 脱敏
_PII_PATTERNS = [
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[手机号已脱敏]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[邮箱已脱敏]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[身份证已脱敏]"),
    (re.compile(r"(?i)\b(?:sk|ak|as)-[A-Za-z0-9]{10,}\b"), "[密钥已脱敏]"),
    (re.compile(r"(?<![\d.])10\.\d{1,3}\.\d{1,3}\.\d{1,3}(?![\d.])"), "[内网地址已脱敏]"),
    (re.compile(r"(?<![\d.])192\.168\.\d{1,3}\.\d{1,3}(?![\d.])"), "[内网地址已脱敏]"),
    (re.compile(r"(?<![\d.])172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}(?![\d.])"),
     "[内网地址已脱敏]"),
]


def sanitize_text(text: str) -> tuple[str, int]:
    """敏感信息扫描：命中即替换，返回 (清洗后文本, 命中数)。"""
    s = text or ""
    hits = 0
    for pat, repl in _PII_PATTERNS:
        s, n = pat.subn(repl, s)
        hits += n
    return s, hits


# ============================================================= 条目构造
def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def _bigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", "", text or "")
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


def _similar(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _card_item(card, section: str, frag_report: dict[str, str]) -> dict:
    tags = list(getattr(card, "tags", None) or [])
    text = (getattr(card, "solution", "") or "").strip()
    return {
        "id": f"card:{card.card_id}",
        "kind": "card",
        "title": (getattr(card, "question", "") or card.card_id).strip(),
        "text": text,
        "key_points": list(getattr(card, "key_points", None) or []),
        "tags": tags,
        "confidence": float(getattr(card, "posterior_mean", 0) or 0),
        "source_name": getattr(card, "source_name", "") or "",
        "source_url": getattr(card, "source_url", "") or "",
        "date": getattr(card, "contributed_date", "") or "",
        "contributor_id": getattr(card, "contributor_id", "") or "",
        "contributor_name": _user_name(getattr(card, "contributor_id", "") or ""),
        "cluster": getattr(card, "problem_cluster_id", "") or "",
        "origin_report_id": getattr(card, "origin_report_id", "") or "",
        "evidence": [{"type": "card", "ref_id": card.card_id,
                      "title": getattr(card, "question", "") or card.card_id}],
    }


def _frag_item(f: dict, frag_report: dict[str, str]) -> dict:
    fid = f.get("fragment_id") or ""
    text = f.get("summary") or f.get("raw_content") or ""
    ev = [{"type": "fragment", "ref_id": fid, "title": f.get("topic") or "碎片"}]
    rid = frag_report.get(fid)
    if rid:
        ev.append({"type": "report", "ref_id": rid, "title": "来源日报"})
    return {
        "id": f"fragment:{fid}",
        "kind": "fragment",
        "title": (f.get("topic") or "项目碎片").strip(),
        "text": text,
        "key_points": [],
        "tags": [f.get("topic")] if f.get("topic") else [],
        "confidence": float(f.get("quality_score") or 0.6),
        "source_name": "项目碎片",
        "source_url": "",
        "date": f.get("date") or "",
        "contributor_id": f.get("user_id") or "",
        "contributor_name": _user_name(f.get("user_id") or ""),
        "cluster": "",
        "origin_report_id": rid or "",
        "experience_type": f.get("experience_type") or "",
        "bucket": f.get("bucket") or "",
        "evidence": ev,
    }


def _todo_item(t: dict) -> dict:
    text = (t.get("text") or "待办").strip()
    return {
        "id": f"todo:{t.get('todo_id')}",
        "kind": "todo",
        "title": text[:60],
        "text": f"状态：{'已完成' if t.get('done') else '未完成'}"
                + (f"；截止：{t.get('due_date')}" if t.get("due_date") else ""),
        "key_points": [],
        "tags": ["待办"],
        "confidence": None,
        "source_name": "待办中心",
        "source_url": "",
        "date": t.get("date") or "",
        "contributor_id": t.get("user_id") or "",
        "contributor_name": _user_name(t.get("user_id") or ""),
        "cluster": "",
        "origin_report_id": t.get("source_ref") or "",
        "done": bool(t.get("done")),
        "due_date": t.get("due_date") or "",
        "evidence": [{"type": "todo", "ref_id": t.get("todo_id") or "", "title": "待办"},
                     {"type": "report", "ref_id": t.get("source_ref") or "", "title": "来源日报"}],
    }


def _contains_any(text: str, words: list[str]) -> bool:
    t = (text or "").lower()
    return any(w.lower() in t for w in words)


def _matches(item: dict, words: list[str]) -> bool:
    blob = " ".join([
        item.get("title") or "", item.get("text") or "",
        " ".join(item.get("tags") or []),
    ])
    return _contains_any(blob, words)


def _dedupe(items: list[dict], max_items: int = SECTION_LIMIT) -> list[dict]:
    """按内容哈希、问题簇与近似文本去重；同簇最多保留三条。"""
    out: list[dict] = []
    seen_hash: set[str] = set()
    cluster_count: dict[str, int] = {}
    for it in sorted(items, key=lambda x: (x.get("confidence") or 0, x.get("date") or ""),
                     reverse=True):
        text = _norm(it.get("text") or "")
        if not text:
            continue
        h = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if h in seen_hash:
            continue
        cluster = it.get("cluster") or ""
        if cluster and cluster_count.get(cluster, 0) >= 3:
            continue
        if any(_similar(text, _norm(x.get("text") or "")) >= 0.82 for x in out):
            continue
        seen_hash.add(h)
        if cluster:
            cluster_count[cluster] = cluster_count.get(cluster, 0) + 1
        out.append(it)
        if len(out) >= max_items:
            break
    return out


def _item_fingerprint(it: dict) -> str:
    raw = "|".join([
        it.get("id") or "", it.get("title") or "", it.get("text") or "",
        str(it.get("confidence") or ""),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def section_fingerprint(items: list[dict]) -> str:
    parts = sorted(_item_fingerprint(i) for i in items)
    return hashlib.sha1(("|".join(parts)).encode("utf-8")).hexdigest()


def _render_item(it: dict) -> str:
    title = (it.get("title") or "").strip()
    text = (it.get("text") or "").strip()
    conf = it.get("confidence")
    lines = [f"- **{title}**" if title else "- 条目"]
    if text:
        lines.append(f"  - {text}")
    for kp in (it.get("key_points") or [])[:5]:
        lines.append(f"  - 要点：{kp}")
    ev_refs = []
    for e in it.get("evidence") or []:
        t = e.get("type") or ""
        rid = e.get("ref_id") or ""
        if not rid:
            continue
        label = {"card": "卡片", "fragment": "碎片", "report": "日报", "todo": "待办"}.get(t, t)
        ev_refs.append(f"{label} {rid}")
    if ev_refs:
        lines.append(f"  - 证据：{'；'.join(ev_refs)}")
    if conf is not None:
        lines.append(f"  - 置信：{float(conf):.2f}")
    return "\n".join(lines)


def render_body(title: str, items: list[dict], empty_hint: str = "待补充") -> str:
    if not items:
        return f"## {title}\n\n> 暂无足够证据，待补充。{empty_hint}"
    body = [f"## {title}", ""]
    for it in items:
        body.append(_render_item(it))
        body.append("")
    return "\n".join(body).strip() + "\n"


# ============================================================= 章节规则
def build_sections(src: dict) -> dict[str, list[dict]]:
    """按九章节规则筛选候选内容；每节内部去重并限制数量。"""
    project = src["project"]
    members = src["members"]
    cards = src["team_cards"] + src["shared_cards"]
    frags = src["fragments"]
    todos = src["todos"]
    frag_report = src["frag_report"]

    card_items = [_card_item(c, "", frag_report) for c in cards]
    frag_items = [_frag_item(f, frag_report) for f in frags]
    all_items = card_items + frag_items

    out: dict[str, list[dict]] = {}

    # 概览：项目信息本身即内容（结构化条目，不依赖卡片）
    overview_items = [{
        "id": f"project:{project.get('project_id')}",
        "kind": "project",
        "title": project.get("name") or project.get("project_id"),
        "text": (project.get("description") or "暂无项目简介").strip(),
        "key_points": [
            f"领域：{project.get('domain') or '—'}",
            f"状态：{'进行中' if project.get('status') == 'active' else '已归档'}",
            f"周期：{project.get('start_date') or '—'} ~ {project.get('end_date') or '至今'}",
            f"负责人：{_user_name(project.get('owner_id') or '')}",
            f"成员：{'、'.join(m['name'] for m in members) or '—'}",
        ],
        "tags": ["项目概览"],
        "confidence": None,
        "source_name": "项目档案",
        "source_url": "",
        "date": project.get("start_date") or "",
        "contributor_id": project.get("owner_id") or "",
        "contributor_name": _user_name(project.get("owner_id") or ""),
        "cluster": "",
        "origin_report_id": "",
        "evidence": [{"type": "project", "ref_id": project.get("project_id") or "",
                      "title": project.get("name") or ""}],
    }]
    out["overview"] = overview_items

    out["architecture"] = _dedupe(
        [i for i in all_items if _matches(
            i, ["架构", "模块", "链路", "分片", "依赖", "数据迁移", "设计"])])

    out["decisions"] = _dedupe(
        [i for i in all_items if _matches(
            i, ["决策", "选型", "方案", "确定", "评估", "评审", "取舍"])])

    out["pitfalls"] = _dedupe(
        [i for i in all_items if _matches(
            i, ["踩坑", "故障", "回滚", "事故", "泄漏", "耗尽", "误触发", "超时"])])

    out["release_ops"] = _dedupe(
        [i for i in all_items if _matches(
            i, ["上线", "发布", "运维", "监控", "回滚", "容量", "压测", "值班", "告警", "阈值"])])

    out["incidents"] = _dedupe(
        [i for i in all_items if _matches(
            i, ["报错", "异常", "超时", "排查", "定位", "降噪", "故障"])])

    # 开放问题：未完成待办 + 低置信/争议卡 + blocker 碎片
    open_items = [_todo_item(t) for t in todos if not t.get("done")]
    for it in card_items:
        if (it.get("confidence") or 0) < 0.5:
            open_items.append({**it, "title": "待验证：" + (it.get("title") or "")})
    for it in frag_items:
        if (it.get("experience_type") == "pitfall") or (it.get("bucket") == "blocker"):
            open_items.append({**it, "title": "阻塞：" + (it.get("title") or "")})
    out["open_issues"] = _dedupe(open_items)

    # 关键角色：成员与负责人（一定有内容）
    role_items = []
    seen_uids = set()
    for m in [{"user_id": project.get("owner_id"), "name": _user_name(project.get("owner_id") or ""),
               "role": "owner", "joined_at": project.get("start_date") or ""}] + members:
        uid = m.get("user_id") or ""
        if not uid or uid in seen_uids:
            continue
        seen_uids.add(uid)
        role_items.append({
            "id": f"member:{uid}",
            "kind": "member",
            "title": m.get("name") or uid,
            "text": f"角色：{'项目负责人' if m.get('role') == 'owner' else '项目成员'}",
            "key_points": [],
            "tags": ["关键角色"],
            "confidence": None,
            "source_name": "项目成员",
            "source_url": "",
            "date": m.get("joined_at") or "",
            "contributor_id": uid,
            "contributor_name": m.get("name") or uid,
            "cluster": "",
            "origin_report_id": "",
            "evidence": [{"type": "member", "ref_id": uid, "title": m.get("name") or uid}],
        })
    out["roles"] = role_items

    out["related_cards"] = _dedupe(card_items, max_items=30)

    return out


# ============================================================= 签名
def project_signature(project_id: str) -> str:
    """项目知识源签名：碎片 / 团队卡 / 待办 / 成员 / 项目档案的最大更新时间、数量与内容哈希。"""
    src_parts: list[str] = []
    ps = get_project_store()
    project = ps.get(project_id) or {}
    src_parts.append("project:" + "|".join(str(project.get(k) or "") for k in
                                         ("name", "domain", "status", "start_date", "end_date",
                                          "description")))
    members = ps.list_members(project_id)
    src_parts.append("members:%d:%s" % (
        len(members),
        hashlib.sha1("|".join(sorted(f"{m.get('user_id')}:{m.get('role')}:{m.get('joined_at')}"
                                     for m in members)).encode("utf-8")).hexdigest(),
    ))
    src_parts.append("todos:" + _source_part_for_todos(project_id))
    src_parts.append("fragments:" + _source_part_for_fragments(project_id))
    src_parts.append("cards:" + _source_part_for_cards(project_id))
    return hashlib.sha256("\n".join(src_parts).encode("utf-8")).hexdigest()


def _source_part_for_cards(project_id: str) -> str:
    try:
        from storage import get_store

        cards = get_store().list_cards_by_project(project_id, limit=500)
        rows = sorted(f"{c.card_id}:{getattr(c, 'updated_at', 0)}:{c.question}"
                      for c in cards)
        return f"{len(rows)}:{hashlib.sha1('|'.join(rows).encode('utf-8')).hexdigest()}"
    except Exception:
        return "0:"


def _source_part_for_fragments(project_id: str) -> str:
    try:
        from fragment_store import get_fragment_store

        rows = get_fragment_store().list_by_window(project_id=project_id, limit=2000)
        parts = sorted(f"{f.get('fragment_id')}:{f.get('updated_at') or f.get('date')}:{f.get('summary')}"
                       for f in rows)
        return f"{len(parts)}:{hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()}"
    except Exception:
        return "0:"


def _source_part_for_todos(project_id: str) -> str:
    try:
        from todo_store import get_todo_store

        ts = get_todo_store()
        rows = []
        for m in get_project_store().list_members(project_id):
            for t in ts.list(m.get("user_id"), status="all", sync=False).get("items", []):
                rows.append(f"{t.get('todo_id')}:{t.get('done')}:{t.get('updated_at')}:{t.get('text')}")
        rows.sort()
        return f"{len(rows)}:{hashlib.sha1('|'.join(rows).encode('utf-8')).hexdigest()}"
    except Exception:
        return "0:"


# ============================================================= 生成
def _audit(project_id: str, action: str, actor: str, pack_id: Optional[str] = None,
           before: Any = None, after: Any = None, detail: str = "") -> None:
    try:
        get_project_pack_store().add_review(
            project_id, action, actor=actor, pack_id=pack_id,
            before=before, after=after, detail=detail,
        )
    except Exception:
        pass


def _build_pack_content(project_id: str, section_types: list[str], use_llm: bool = False) -> dict:
    src = collect_sources(project_id)
    built = build_sections(src)
    project = src["project"]
    sections: list[dict] = []
    masked_total = 0
    for st in section_types:
        if st not in SECTION_TITLES:
            continue
        title = SECTION_TITLES[st]
        try:
            items = built.get(st) or []
        except Exception as e:  # noqa: BLE001 —— 单章节失败不阻塞整包
            items = []
            masked_total += 0
            sections.append({
                "section_type": st, "title": title, "sort_order": SECTION_ORDER[st],
                "items": [], "body": f"## {title}\n\n> 本章节生成失败，已保留待补充；原因：{e}\n",
                "fingerprint": section_fingerprint([]),
            })
            continue
        masked = 0
        clean_items = []
        for it in items:
            title, n1 = sanitize_text(it.get("title") or "")
            text, n2 = sanitize_text(it.get("text") or "")
            points = []
            for kp in it.get("key_points") or []:
                clean_kp, n3 = sanitize_text(kp)
                masked += n3
                points.append(clean_kp)
            ev = []
            for e in it.get("evidence") or []:
                e2 = dict(e)
                e2["title"], n4 = sanitize_text(e2.get("title") or "")
                masked += n4
                if e2.get("ref_id"):
                    ev.append(e2)
            masked += n1 + n2
            clean_items.append({**it, "title": title, "text": text,
                                "key_points": points, "evidence": ev,
                                "masked": bool(n1 or n2 or masked)})
        masked_total += masked
        body = render_body(title, clean_items)
        if masked:
            body = body.rstrip() + "\n\n> 本章节含敏感信息，已脱敏后展示。\n"
        if use_llm:
            body = _maybe_llm_body(title, clean_items, body)
        sections.append({
            "section_type": st,
            "title": title,
            "sort_order": SECTION_ORDER[st],
            "items": clean_items,
            "body": body,
            "fingerprint": section_fingerprint(clean_items),
        })
    summary = (
        f"{project.get('name')} 知识资产包摘录："
        f"{len(src['team_cards'])} 张团队卡、{len(src['shared_cards'])} 张关联共享卡、"
        f"{len(src['fragments'])} 条项目碎片、{len([t for t in src['todos'] if not t.get('done')])} 条开放待办。"
    )
    return {
        "sections": sections,
        "summary": summary,
        "signature": project_signature(project_id),
        "masked_total": masked_total,
        "source_counts": {
            "team_cards": len(src["team_cards"]),
            "shared_cards": len(src["shared_cards"]),
            "fragments": len(src["fragments"]),
            "todos": len(src["todos"]),
            "members": len(src["members"]),
        },
    }


def _maybe_llm_body(title: str, items: list[dict], fallback: str) -> str:
    """可选 LLM 章节摘要：只输入已选证据，失败或未配置时退回模板结果。"""
    try:
        import llm_client

        if not llm_client.is_configured():
            return fallback
        evidence = "\n".join(
            f"- {it.get('title')}：{(it.get('text') or '')[:300]}" for it in items
        )
        prompt = (
            "你是项目知识整理助手。只能改写下面已选证据，不得补充证据之外的事实；"
            "输出 Markdown，保留每条证据的标题，不要编造。\n\n" + evidence
        )
        res = llm_client.call_llm(prompt, system="只做有据可依的归纳，不得编造证据之外的事实。",
                                  scene="project_pack")
        text = (res.get("data") or "") if res.get("available") else ""
        text = str(text).strip()
        if not text:
            return fallback
        return f"## {title}\n\n{text}\n"
    except Exception:
        return fallback


def generate_pack(
    project_id: str,
    actor: str,
    section_types: Optional[list[str]] = None,
    use_llm: bool = False,
    reason: str = "manual",
) -> dict:
    """生成/刷新草稿。最近版本是 draft 时原地刷新，否则新建版本。"""
    require_member(project_id, actor)
    section_types = [s for s in (section_types or DEFAULT_SECTIONS) if s in SECTION_TITLES]
    if not section_types:
        raise PackError("bad_sections", "没有可生成的章节")

    started = time.time()
    content = _build_pack_content(project_id, section_types, use_llm=use_llm)
    store = get_project_pack_store()
    latest = store.latest_pack(project_id)
    visibility = project_visibility(project_id)
    title = f"{(get_project_store().get(project_id) or {}).get('name') or project_id} · 知识资产包"

    if latest and latest.get("status") == "draft":
        pack_id = latest["pack_id"]
        before_fp = latest.get("section_fingerprints") or {}
        store.update_pack(pack_id, source_signature=content["signature"],
                          section_fingerprints={}, summary=content["summary"],
                          llm_used=bool(use_llm), last_error="")
        version = latest["version"]
    else:
        version = store.next_version(project_id)
        pack_id = store.create_pack(
            project_id, version, created_by=actor, visibility=visibility,
            title=title, summary=content["summary"],
            source_signature=content["signature"], llm_used=use_llm,
        )
        before_fp = {}

    fingerprints: dict[str, str] = {}
    for sec in content["sections"]:
        st = sec["section_type"]
        store.replace_section(
            pack_id, st, sec["title"], sec["body"], sec["items"], sec["fingerprint"],
            sort_order=sec["sort_order"],
        )
        store.clear_evidence(pack_id, st)
        for it in sec["items"]:
            for e in it.get("evidence") or []:
                store.add_evidence(
                    pack_id, st, e.get("type") or "card", e.get("ref_id") or "",
                    title=e.get("title") or "", snippet=(it.get("text") or "")[:200],
                    confidence=it.get("confidence"),
                    weight=it.get("confidence"),
                    meta={"item_id": it.get("id"), "item_title": it.get("title")},
                )
        fingerprints[st] = sec["fingerprint"]

    # 未重算的章节沿用旧指纹
    for st, fp in before_fp.items():
        fingerprints.setdefault(st, fp)
    store.update_pack(pack_id, section_fingerprints=fingerprints,
                      source_signature=content["signature"], summary=content["summary"])
    store.set_state(project_id, source_signature=content["signature"],
                    last_generated_at=now_iso())
    store.mark_events(project_id, "processed")
    duration_ms = int((time.time() - started) * 1000)
    _audit(project_id, "generate", actor, pack_id=pack_id,
           after={"version": version, "sections": section_types,
                  "masked": content["masked_total"], "reason": reason,
                  "duration_ms": duration_ms, "llm_used": bool(use_llm)},
           detail=f"{reason} 生成草稿 v{version}；耗时 {duration_ms}ms")
    return {
        "ok": True,
        "pack_id": pack_id,
        "project_id": project_id,
        "version": version,
        "status": "draft",
        "sections": content["sections"],
        "summary": content["summary"],
        "signature": content["signature"],
        "source_counts": content["source_counts"],
        "masked_count": content["masked_total"],
        "duration_ms": duration_ms,
        "llm_used": bool(use_llm),
    }


def refresh_pack(project_id: str, actor: str, pack_id: Optional[str] = None,
                 use_llm: bool = False) -> dict:
    """章节级增量刷新：只重算指纹变化的章节，不整包重写。"""
    require_member(project_id, actor)
    store = get_project_pack_store()
    latest = store.latest_pack(project_id)
    if not latest:
        return generate_pack(project_id, actor, use_llm=use_llm, reason="refresh")
    if pack_id and latest["pack_id"] != pack_id:
        target = store.get_pack(pack_id)
        if not target or target.get("project_id") != project_id:
            raise PackError("pack_not_found", "资产包不存在")
        latest = target

    all_content = _build_pack_content(project_id, DEFAULT_SECTIONS, use_llm=use_llm)
    current_fp = {s["section_type"]: s["fingerprint"] for s in all_content["sections"]}
    base_fp = latest.get("section_fingerprints") or {}
    changed = [st for st in DEFAULT_SECTIONS
               if current_fp.get(st) and current_fp.get(st) != base_fp.get(st)]
    # 签名与章节指纹都没变化：不创建新版本、不调用 LLM
    if not changed:
        store.mark_events(project_id, "skipped")
        return {"ok": True, "pack_id": latest["pack_id"], "version": latest["version"],
                "changed": [], "no_change": True,
                "signature": all_content["signature"]}

    # 已发布的包刷新时先复制成新草稿，保持发布版本不被就地改写
    if latest.get("status") in ("published", "stale", "archived"):
        base = latest
        version_out = store.next_version(project_id)
        pack_id_new = store.create_pack(
            project_id, version_out, created_by=actor,
            visibility=base.get("visibility") or "project",
            title=base.get("title") or "", summary=base.get("summary") or "",
            source_signature=base.get("source_signature") or "",
        )
        for sec in store.list_sections(base["pack_id"]):
            store.replace_section(pack_id_new, sec["section_type"], sec["title"],
                                  sec["body"], sec["items"], sec["fingerprint"],
                                  sort_order=sec["sort_order"])
        for ev in store.list_evidence(base["pack_id"]):
            store.add_evidence(pack_id_new, ev["section_type"], ev["evidence_type"],
                               ev["ref_id"], title=ev.get("title") or "",
                               snippet=ev.get("snippet") or "",
                               confidence=ev.get("confidence"), weight=ev.get("weight"),
                               meta=ev.get("meta") or {})
        pack_id = pack_id_new
    else:
        pack_id = latest["pack_id"]
        version_out = latest["version"]

    for sec in all_content["sections"]:
        if sec["section_type"] not in changed:
            continue
        store.replace_section(pack_id, sec["section_type"], sec["title"], sec["body"],
                              sec["items"], sec["fingerprint"], sort_order=sec["sort_order"])
        store.clear_evidence(pack_id, sec["section_type"])
        for it in sec["items"]:
            for e in it.get("evidence") or []:
                store.add_evidence(pack_id, sec["section_type"], e.get("type") or "card",
                                   e.get("ref_id") or "", title=e.get("title") or "",
                                   snippet=(it.get("text") or "")[:200],
                                   confidence=it.get("confidence"),
                                   weight=it.get("confidence"),
                                   meta={"item_id": it.get("id")})
    merged_fp = dict(base_fp)
    merged_fp.update({st: current_fp[st] for st in changed if current_fp.get(st)})
    store.update_pack(pack_id, section_fingerprints=merged_fp,
                      source_signature=all_content["signature"],
                      summary=all_content["summary"])
    store.set_state(project_id, source_signature=all_content["signature"],
                    last_generated_at=now_iso())
    store.mark_events(project_id, "processed")
    _audit(project_id, "refresh", actor, pack_id=pack_id,
           after={"changed": changed, "version": version_out},
           detail=f"章节增量刷新：{', '.join(changed) if changed else '无变化'}")
    return {
        "ok": True,
        "pack_id": pack_id,
        "version": version_out,
        "changed": changed,
        "no_change": not changed,
        "signature": all_content["signature"],
    }


# ============================================================= 读取
def get_pack(project_id: str, viewer_id: str, pack_id: Optional[str] = None,
             version: Optional[int] = None) -> dict:
    require_member(project_id, viewer_id)
    store = get_project_pack_store()
    pack = None
    if pack_id:
        pack = store.get_pack(pack_id)
    elif version:
        pack = store.get_pack_by_version(project_id, int(version))
    else:
        pack = store.published_pack(project_id) or store.latest_pack(project_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    sections = store.list_sections(pack["pack_id"])
    evidence = store.list_evidence(pack["pack_id"])
    ev_map: dict[str, list[dict]] = {}
    for e in evidence:
        ev_map.setdefault(e["section_type"], []).append(e)
    for sec in sections:
        sec["evidence"] = ev_map.get(sec["section_type"], [])
    project = get_project_store().get(project_id) or {}
    return {
        "ok": True,
        "pack": pack,
        "sections": sections,
        "project": {
            "project_id": project_id,
            "name": project.get("name"),
            "domain": project.get("domain"),
            "owner_id": project.get("owner_id"),
            "status": project.get("status"),
            "start_date": project.get("start_date"),
            "end_date": project.get("end_date"),
        },
        "visibility": pack.get("visibility") or "project",
        "visibility_label": VISIBILITY.get(pack.get("visibility") or "project",
                                           pack.get("visibility") or "project"),
    }


def pack_status(project_id: str, viewer_id: str) -> dict:
    require_member(project_id, viewer_id)
    store = get_project_pack_store()
    latest = store.latest_pack(project_id)
    published = store.published_pack(project_id)
    st = store.ensure_state(project_id)
    current_sig = project_signature(project_id)
    stale = bool(published and published.get("source_signature")
                 and published.get("source_signature") != current_sig)
    if not latest:
        status = "none"
    elif published and published.get("status") == "stale":
        status = "stale"
    elif stale:
        status = "stale"
    else:
        status = latest.get("status") or "draft"
    return {
        "ok": True,
        "project_id": project_id,
        "status": status,
        "status_label": {
            "none": "未生成", "draft": "草稿", "published": "已发布",
            "stale": "待刷新", "withdrawn": "已撤回", "archived": "历史版本",
        }.get(status, status),
        "visibility": st.get("visibility") or "project",
        "visibility_label": VISIBILITY.get(st.get("visibility") or "project"),
        "latest": _pack_brief(latest),
        "published": _pack_brief(published),
        "stale": stale,
        "pending_events": store.count_pending(),
        "last_generated_at": st.get("last_generated_at") or "",
        "current_signature": current_sig,
    }


def _pack_brief(p: Optional[dict]) -> Optional[dict]:
    if not p:
        return None
    return {
        "pack_id": p.get("pack_id"),
        "version": p.get("version"),
        "status": p.get("status"),
        "visibility": p.get("visibility"),
        "title": p.get("title"),
        "created_at": p.get("created_at"),
        "published_at": p.get("published_at"),
        "updated_at": p.get("updated_at"),
    }


def list_versions(project_id: str, viewer_id: str) -> dict:
    require_member(project_id, viewer_id)
    rows = get_project_pack_store().list_packs(project_id)
    return {"ok": True, "project_id": project_id,
            "items": [_pack_brief(p) for p in rows], "count": len(rows)}


# ============================================================= 编辑 / 发布
def update_section(
    project_id: str,
    pack_id: str,
    section_type: str,
    actor: str,
    body: Optional[str] = None,
    items: Optional[list[dict]] = None,
    title: Optional[str] = None,
) -> dict:
    """在线编辑章节正文与条目；保留编辑前后差异审计。"""
    require_member(project_id, actor)
    store = get_project_pack_store()
    pack = store.get_pack(pack_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    if pack.get("status") in ("published", "archived"):
        raise PackError("pack_readonly", "已发布版本不可直接编辑，请先刷新生成新草稿")
    sec = store.get_section(pack_id, section_type)
    if not sec:
        raise PackError("section_not_found", "章节不存在")
    before = {"body": sec.get("body"), "items": sec.get("items")}
    new_items = items if items is not None else sec.get("items")
    new_title = title or sec.get("title") or SECTION_TITLES.get(section_type, section_type)
    clean_items = []
    hits = 0
    for it in (new_items or []):
        text, n = sanitize_text(it.get("text") or "")
        hits += n
        clean_items.append({**it, "text": text})
    # 只改条目时自动重排本章正文，避免正文与条目不一致
    if body is None and items is not None:
        new_body = render_body(new_title, clean_items)
    else:
        new_body = body if body is not None else sec.get("body")
    clean_body, body_hits = sanitize_text(new_body or "")
    hits += body_hits
    fp = section_fingerprint(clean_items)
    store.replace_section(pack_id, section_type, new_title, clean_body, clean_items, fp,
                          sort_order=sec.get("sort_order") or SECTION_ORDER.get(section_type, 0))
    fps = pack.get("section_fingerprints") or {}
    fps[section_type] = fp
    store.update_pack(pack_id, section_fingerprints=fps)
    _audit(project_id, "edit", actor, pack_id=pack_id, before=before,
           after={"body": clean_body, "items": clean_items},
           detail=f"编辑章节 {section_type}；脱敏命中 {hits}")
    return {"ok": True, "pack_id": pack_id, "section_type": section_type,
            "fingerprint": fp, "masked_count": hits}


def delete_item(project_id: str, pack_id: str, section_type: str, item_id: str,
                actor: str) -> dict:
    """删除章节内条目并保留操作记录。"""
    require_member(project_id, actor)
    store = get_project_pack_store()
    pack = store.get_pack(pack_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    if pack.get("status") in ("published", "archived"):
        raise PackError("pack_readonly", "已发布版本不可直接编辑")
    sec = store.get_section(pack_id, section_type)
    if not sec:
        raise PackError("section_not_found", "章节不存在")
    before_items = sec.get("items") or []
    after_items = [i for i in before_items if i.get("id") != item_id]
    if len(after_items) == len(before_items):
        raise PackError("item_not_found", "条目不存在")
    body = render_body(sec.get("title") or section_type, after_items)
    fp = section_fingerprint(after_items)
    store.replace_section(pack_id, section_type, sec.get("title") or section_type,
                          body, after_items, fp,
                          sort_order=sec.get("sort_order") or 0)
    fps = pack.get("section_fingerprints") or {}
    fps[section_type] = fp
    store.update_pack(pack_id, section_fingerprints=fps)
    _audit(project_id, "delete_item", actor, pack_id=pack_id,
           before={"item_id": item_id}, after={"remaining": len(after_items)},
           detail=f"删除 {section_type} 条目 {item_id}")
    return {"ok": True, "pack_id": pack_id, "remaining": len(after_items)}


def publish_pack(project_id: str, pack_id: str, actor: str) -> dict:
    """发布（负责人）：旧发布版本转为 archived，保留可回滚。"""
    require_member(project_id, actor, need_owner=True)
    store = get_project_pack_store()
    pack = store.get_pack(pack_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    if pack.get("status") not in ("draft", "archived", "withdrawn", "stale"):
        raise PackError("bad_status", "当前版本不可发布")
    old = store.published_pack(project_id)
    if old and old["pack_id"] != pack_id:
        store.update_pack(old["pack_id"], status="archived")
    store.update_pack(pack_id, status="published", published_at=now_iso(),
                      published_by=actor, withdrawn_at=None)
    _audit(project_id, "publish", actor, pack_id=pack_id,
           before={"status": pack.get("status")}, after={"status": "published"},
           detail=f"发布 v{pack.get('version')}")
    try:
        from notification_store import notify

        project = get_project_store().get(project_id) or {}
        for m in get_project_store().list_members(project_id):
            if m.get("user_id") == actor:
                continue
            notify(m.get("user_id"), "project_pack", "项目资产包已发布",
                   f"{project.get('name') or project_id} · v{pack.get('version')}",
                   {"kind": "project_pack", "project_id": project_id, "pack_id": pack_id})
    except Exception:
        pass
    return {"ok": True, "pack_id": pack_id, "status": "published"}


def withdraw_pack(project_id: str, pack_id: str, actor: str) -> dict:
    """撤回发布（负责人）：立即失效，历史版本保留。"""
    require_member(project_id, actor, need_owner=True)
    store = get_project_pack_store()
    pack = store.get_pack(pack_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    store.update_pack(pack_id, status="withdrawn", withdrawn_at=now_iso())
    _audit(project_id, "withdraw", actor, pack_id=pack_id,
           before={"status": pack.get("status")}, after={"status": "withdrawn"},
           detail=f"撤回 v{pack.get('version')}")
    return {"ok": True, "pack_id": pack_id, "status": "withdrawn"}


def update_visibility(project_id: str, actor: str, visibility: str,
                      confirm_owner: bool = False) -> dict:
    """修改资产包可见范围（负责人）；领域/全公司需显式确认。"""
    require_member(project_id, actor, need_owner=True)
    if visibility not in VISIBILITY:
        raise PackError("bad_visibility", "可见范围不合法")
    if visibility != "project" and not confirm_owner:
        raise PackError("need_confirm", "开启领域/全公司可见需要负责人确认")
    store = get_project_pack_store()
    before = project_visibility(project_id)
    store.set_state(project_id, visibility=visibility)
    for p in store.list_packs(project_id):
        if p.get("status") in ("draft", "published", "stale"):
            store.update_pack(p["pack_id"], visibility=visibility)
    _audit(project_id, "visibility", actor, before={"visibility": before},
           after={"visibility": visibility}, detail="修改资产包可见范围")
    return {"ok": True, "visibility": visibility,
            "visibility_label": VISIBILITY[visibility]}


# ============================================================= 差异 / 导出
def diff_packs(project_id: str, viewer_id: str, from_version: Optional[int] = None,
               to_version: Optional[int] = None) -> dict:
    require_member(project_id, viewer_id)
    store = get_project_pack_store()
    packs = store.list_packs(project_id)
    if not packs:
        raise PackError("pack_not_found", "暂无资产包版本")
    if to_version is None:
        to_pack = packs[0]
    else:
        to_pack = store.get_pack_by_version(project_id, int(to_version))
    if from_version is None:
        older = [p for p in packs if p["version"] < to_pack["version"]]
        from_pack = older[0] if older else None
    else:
        from_pack = store.get_pack_by_version(project_id, int(from_version))
    if not to_pack or (from_version is not None and not from_pack):
        raise PackError("pack_not_found", "版本不存在")

    before_secs = {s["section_type"]: s for s in store.list_sections(from_pack["pack_id"])} if from_pack else {}
    after_secs = {s["section_type"]: s for s in store.list_sections(to_pack["pack_id"])}
    sections = []
    for st, title, _ in SECTIONS:
        b = before_secs.get(st)
        a = after_secs.get(st)
        b_items = {i.get("id"): i for i in ((b or {}).get("items") or [])}
        a_items = {i.get("id"): i for i in ((a or {}).get("items") or [])}
        added = [a_items[i] for i in a_items.keys() - b_items.keys()]
        removed = [b_items[i] for i in b_items.keys() - a_items.keys()]
        changed = [
            {"id": i, "before": b_items[i].get("text"), "after": a_items[i].get("text")}
            for i in a_items.keys() & b_items.keys()
            if _item_fingerprint(a_items[i]) != _item_fingerprint(b_items[i])
        ]
        if added or removed or changed:
            sections.append({
                "section_type": st, "title": title,
                "added": added, "removed": removed, "changed": changed,
            })
    return {
        "ok": True,
        "from": _pack_brief(from_pack),
        "to": _pack_brief(to_pack),
        "sections": sections,
        "count": len(sections),
    }


def export_markdown(project_id: str, pack_id: str, actor: str,
                    fmt: str = "markdown") -> dict:
    """导出：再次做权限与脱敏检查；DOCX / 飞书预留。"""
    require_member(project_id, actor)
    if fmt not in ("markdown", "md", "docx", "feishu"):
        raise PackError("bad_format", "不支持的导出格式")
    if fmt in ("docx", "feishu"):
        raise PackError("not_supported", "DOCX 与飞书导出将在后续版本提供")
    store = get_project_pack_store()
    pack = store.get_pack(pack_id)
    if not pack or pack.get("project_id") != project_id:
        raise PackError("pack_not_found", "资产包不存在")
    if pack.get("status") in ("withdrawn", "archived"):
        raise PackError("pack_not_exportable", "历史或已撤回版本不可导出")
    project = get_project_store().get(project_id) or {}
    sections = store.list_sections(pack_id)
    parts = [
        f"# {project.get('name') or project_id} · 知识资产包",
        "",
        f"> 项目编号：{project_id} · 版本：v{pack.get('version')} · "
        f"可见范围：{VISIBILITY.get(pack.get('visibility') or 'project')} · "
        f"导出人：{_user_name(actor)} · 导出时间：{now_iso()}",
        f"> 项目标识：{project_id} · 仅限项目授权范围使用，请勿外传。",
        "",
    ]
    if pack.get("summary"):
        parts.extend([pack["summary"], ""])
    hits_total = 0
    for sec in sections:
        body, hits = sanitize_text(sec.get("body") or "")
        hits_total += hits
        parts.append(body.strip())
        parts.append("")
    markdown = "\n".join(parts).strip() + "\n"
    store.add_review(project_id, "export", actor=actor, pack_id=pack_id,
                     after={"format": fmt, "bytes": len(markdown.encode("utf-8")),
                            "sections": len(sections), "masked": hits_total},
                     detail=f"导出 {fmt}")
    return {
        "ok": True,
        "format": "markdown",
        "filename": f"{project_id}_knowledge_pack_v{pack.get('version')}.md",
        "content": markdown,
        "bytes": len(markdown.encode("utf-8")),
        "masked_count": hits_total,
        "watermark": f"{project_id} · {_user_name(actor)} · {now_iso()}",
    }


def list_audit(project_id: str, viewer_id: str, limit: int = 100) -> dict:
    require_member(project_id, viewer_id)
    rows = get_project_pack_store().list_reviews(project_id, limit=limit)
    labels = {
        "generate": "生成", "edit": "编辑", "publish": "发布", "withdraw": "撤回",
        "export": "导出", "visibility": "权限变更", "refresh": "刷新",
        "delete_item": "删除条目", "member_add": "添加成员", "member_remove": "移除成员",
    }
    for r in rows:
        r["action_label"] = labels.get(r.get("action"), r.get("action"))
        r["actor_name"] = _user_name(r.get("actor") or "")
    return {"ok": True, "project_id": project_id, "items": rows, "count": len(rows)}


# ============================================================= 自动触发
def mark_dirty(project_id: str, kind: str, ref_id: str = "") -> None:
    """写操作埋点：项目存在才入队；队列去抖由调度器处理。"""
    if not project_id:
        return
    try:
        if get_project_store().get(project_id):
            get_project_pack_store().add_event(project_id, kind, ref_id)
    except Exception:
        pass


def mark_dirty_by_record(kind: str, ref_id: str, project_id: str = "") -> None:
    if project_id:
        mark_dirty(project_id, kind, ref_id)


def projects_for_report(report_id: str) -> set[str]:
    """日报 → 引用碎片 → 所属项目（用于确认日报 / 待办变化触发资产包刷新）。"""
    if not report_id:
        return set()
    try:
        from daily_report_store import get_daily_report_store
        from fragment_store import get_fragment_store

        report = get_daily_report_store().get(report_id) or {}
        fs = get_fragment_store()
        out: set[str] = set()
        for fid in report.get("fragments") or []:
            frag = fs.get(fid) or {}
            if frag.get("project_id"):
                out.add(frag["project_id"])
        return out
    except Exception:
        return set()


def mark_dirty_for_report(report_id: str, kind: str = "report") -> None:
    for pid in projects_for_report(report_id):
        mark_dirty(pid, kind, report_id)


def mark_dirty_for_card(card_id: str) -> None:
    if not card_id:
        return
    try:
        from storage import get_store

        card = get_store().get_card(card_id)
        pid = getattr(card, "project_id", "") if card else ""
        if pid:
            mark_dirty(pid, "card", card_id)
    except Exception:
        pass


def _notify_owner(project_id: str, title: str, body: str, payload: Optional[dict] = None) -> None:
    if not _setting("project_pack_notify_owner", True):
        return
    try:
        from notification_store import notify

        project = get_project_store().get(project_id) or {}
        owner = project.get("owner_id")
        if owner:
            notify(owner, "project_pack", title, body,
                   {"kind": "project_pack", "project_id": project_id, **(payload or {})})
    except Exception:
        pass


_tick_lock = threading.Lock()


def auto_tick() -> dict:
    """调度器入口：事件去抖生成 + 每晚签名检查 + 每周兜底草稿。"""
    if not _setting("project_pack_auto_enabled", True):
        return {"ok": True, "skipped": "disabled"}
    if not _tick_lock.acquire(blocking=False):
        return {"ok": True, "skipped": "busy"}
    try:
        store = get_project_pack_store()
        debounce = int(_setting("project_pack_debounce_minutes", 5) or 5) * 60
        generated = []
        notified = []
        for row in store.pending_projects(debounce)[:3]:
            pid = row["project_id"]
            try:
                project = get_project_store().get(pid)
                if not project:
                    store.mark_events(pid, "skipped", "project_not_found")
                    continue
                latest = store.latest_pack(pid)
                sig = project_signature(pid)
                # 签名未变化：跳过生成，避免重复调用 LLM / 产生空版本
                if latest and latest.get("source_signature") == sig:
                    store.mark_events(pid, "skipped")
                    continue
                # 同项目同时间只允许一个任务：已有草稿时刷新，否则新建
                result = generate_pack(pid, project.get("owner_id") or "", reason="auto")
                generated.append(result["pack_id"])
                _notify_owner(
                    pid, "项目资产包待确认",
                    f"{project.get('name') or pid} 有新变化，已生成草稿 v{result.get('version')}，请确认发布。",
                    {"pack_id": result.get("pack_id")},
                )
                notified.append(pid)
            except Exception as e:  # noqa: BLE001
                store.touch_event_attempts(pid, str(e))
                events = store.list_pending_events(pid)
                if events and max(int(x.get("attempts") or 0) for x in events) >= 1:
                    store.mark_events(pid, "failed", str(e))
                continue

        # 每晚签名检查（01:00 后各项目一次）：变化只标 stale，不自动发布
        today = today_str()
        now_hm = datetime.now().astimezone().strftime("%H:%M")
        if now_hm >= "01:00":
            for p in get_project_store().list_projects(status="active", limit=200):
                pid = p.get("project_id")
                st = store.ensure_state(pid)
                if st.get("last_checked_date") == today:
                    continue
                latest = store.latest_pack(pid)
                sig = project_signature(pid)
                if latest and latest.get("source_signature") and latest["source_signature"] != sig:
                    if latest.get("status") == "published":
                        store.update_pack(latest["pack_id"], status="stale")
                        _notify_owner(pid, "项目资产包待刷新",
                                      f"{p.get('name')} 有新的项目知识，资产包已标记为待刷新。")
                        notified.append(pid)
                    store.add_event(pid, "signature", "")
                store.set_state(pid, last_checked_date=today, source_signature=sig)
                break  # 每轮只检查一个项目，避免长时间占用

        # 每周兜底（周一 02:30 后）：仍为 stale 或从未生成的项目补一份草稿
        if datetime.now().astimezone().weekday() == 0 and now_hm >= "02:30":
            for p in get_project_store().list_projects(status="active", limit=200):
                pid = p.get("project_id")
                st = store.ensure_state(pid)
                if st.get("last_weekly_date") == today:
                    continue
                latest = store.latest_pack(pid)
                if not latest or latest.get("status") == "stale":
                    try:
                        result = generate_pack(pid, p.get("owner_id") or "", reason="weekly")
                        generated.append(result["pack_id"])
                        _notify_owner(pid, "项目资产包周度草稿",
                                      f"{p.get('name')} 已生成周度兜底草稿 v{result.get('version')}。")
                    except Exception:
                        pass
                store.set_state(pid, last_weekly_date=today)
                break
        return {"ok": True, "generated": generated, "notified": notified}
    finally:
        _tick_lock.release()


def scheduler_status() -> dict:
    store = get_project_pack_store()
    return {
        "auto_enabled": bool(_setting("project_pack_auto_enabled", True)),
        "debounce_minutes": int(_setting("project_pack_debounce_minutes", 5) or 5),
        "notify_owner": bool(_setting("project_pack_notify_owner", True)),
        "pending_events": store.count_pending(),
    }
