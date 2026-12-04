# -*- coding: utf-8 -*-
"""日报 / 周报 / 月报生成：LLM 归纳优先，规则聚合降级。

日报面向「某人工号某天」的全部碎片，先由 LLM 归纳出主线、进展、决策、风险与
下一步，再附上确定性统计与证据锚点；周报 / 月报在日报与碎片之上做跨周期归纳。
LLM 未配置或调用失败时，自动退回原有确定性汇总，不阻断报告生成。
"""
from __future__ import annotations

import logging
import re
import time
from collections import Counter
from typing import Optional

import daily_report_store
import fragment_store
import llm_client
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

_BUCKET_LABEL = {
    "progress": "关键进展",
    "decision": "决策与取舍",
    "blocker": "问题与风险",
    "learning": "复盘与学习",
    "other": "其他记录",
}
_BUCKET_ORDER = ["progress", "decision", "blocker", "learning", "other"]


class DailyNarrative(BaseModel):
    """LLM 对单日碎片的归纳结果。"""

    headline: str = ""
    overview: str = ""
    progress: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    themes: list[str] = Field(default_factory=list)


class PeriodNarrative(BaseModel):
    """LLM 对周 / 月周期的归纳结果。"""

    headline: str = ""
    overview: str = ""
    outcomes: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    themes: list[str] = Field(default_factory=list)


def _clean_inline(text: str, n: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip().strip("#").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _clean_paragraph(text: str) -> str:
    text = str(text or "").replace("\r\n", "\n").strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def _clean_bullet(text: str) -> str:
    text = str(text or "").strip()
    text = re.sub(r"^\s*(?:[-*•]\s+|\d{1,2}[.、)]\s+)", "", text)
    return _clean_inline(text, 160)


def _narrative_ready(n) -> bool:
    if n is None:
        return False
    fields = ("headline", "overview", "progress", "decisions", "risks",
              "next_steps", "outcomes")
    return any(getattr(n, f, None) for f in fields)


def _line(f: dict) -> str:
    info = f.get("info_for_me") or []
    text = (info[0] if info else "") or f.get("summary") or f.get("topic") or f.get("fragment_id")
    return str(text).strip()


def _topic(f: dict) -> str:
    return str(f.get("topic") or "未分类").strip() or "未分类"


def _card_title(cid: str) -> str:
    """卡片标题；查不到时用中性文案，绝不把 card_id 展示给用户。"""
    try:
        from storage import get_store

        card = get_store().get_card(cid)
        if card is not None:
            title = (getattr(card, "question", "") or getattr(card, "title", "") or "").strip()
            if title:
                return title
    except Exception:
        pass
    return "经验卡片"


def _short(text: str, n: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _project_names(frags: list[dict]) -> dict[str, str]:
    """project_id → 可读项目名（取不到时退回 id）。"""
    ids = {f.get("project_id") for f in frags if f.get("project_id")}
    names: dict[str, str] = {}
    try:
        from project_store import get_project_store

        store = get_project_store()
        for pid in ids:
            p = store.get(pid) or {}
            names[pid] = p.get("name") or pid
    except Exception:  # noqa: BLE001
        pass
    return names


def _brief_fragment(f: dict, pnames: dict[str, str], include_date: bool = False,
                    max_len: int = 200) -> str:
    """构造喂给 LLM 的单条碎片摘要，保留主题、项目、结果与待办。"""
    project = pnames.get(f.get("project_id") or "") or ""
    parts = [f"bucket={f.get('bucket') or 'other'}", f"主题={_topic(f)}"]
    if include_date and f.get("date"):
        parts.insert(0, f"日期={f.get('date')}")
    if project:
        parts.append(f"项目={project}")
    line = _line(f)
    if line:
        parts.append(f"内容={_short(line, max_len)}")
    decisions = [str(x).strip() for x in (f.get("decisions") or []) if str(x).strip()]
    if decisions:
        parts.append("决策=" + "；".join(_short(x, 100) for x in decisions[:2]))
    actions = [str(x).strip() for x in (f.get("action_items") or []) if str(x).strip()]
    if actions:
        parts.append("待办=" + "；".join(_short(x, 80) for x in actions[:2]))
    if f.get("derived_experience"):
        parts.append("产出=已提炼经验卡")
    return "- " + " | ".join(parts)


def _day_documents(user_id: str, date: str) -> list[dict]:
    """本人当日关联文档；异常降级为空列表，不阻断日报生成。"""
    try:
        from doc_store import get_doc_store

        return get_doc_store().list_documents(user_id, date=date)
    except Exception:  # noqa: BLE001
        return []


def _doc_brief(d: dict, max_content: int = 300) -> str:
    """关联文档 → 喂给 LLM 的单行摘要。"""
    title = str(d.get("title") or "飞书文档").strip()
    summary = str(d.get("summary") or "").strip()
    content = str(d.get("content") or "").strip()
    if content.startswith("（待粘贴正文）"):
        content = ""
    parts = [f"《{title}》"]
    if summary:
        parts.append(f"摘要={_short(summary, 160)}")
    if content:
        parts.append(f"正文={_short(content, max_content)}")
    return "- " + " | ".join(parts)


def _daily_narrative(
    frags: list[dict], date: str, user_id: str,
    feishu: Optional[dict], todos: Optional[list[str]],
    documents: Optional[list[dict]] = None,
) -> tuple[Optional[DailyNarrative], dict]:
    """调用 LLM 归纳单日工作；失败返回 None，由规则渲染降级。"""
    if not llm_client.is_configured():
        return None, {"llm_available": False, "message": "LLM 未配置，使用规则汇总"}
    if not frags and not (todos or []) and not (documents or []):
        return None, {"llm_available": True, "message": "无素材"}

    pnames = _project_names(frags)
    counts = Counter(f.get("bucket") or "other" for f in frags)
    projects = Counter(pnames.get(f.get("project_id") or "", f.get("project_id") or "未归项目")
                       for f in frags)
    topics = Counter(_topic(f) for f in frags)
    stats = (
        f"碎片 {len(frags)} 条；"
        + "；".join(f"{_BUCKET_LABEL.get(k, k)} {counts[k]}" for k in _BUCKET_ORDER if counts.get(k))
        + ("；项目：" + "、".join(f"{k}({v})" for k, v in projects.most_common(5)) if projects else "")
        + ("；主题：" + "、".join(f"{k}({v})" for k, v in topics.most_common(6)) if topics else "")
    )
    briefs = [_brief_fragment(f, pnames) for f in frags[:120]]
    feishu_lines = _feishu_lines(feishu)
    todo_lines = [f"- {t}" for t in (todos or [])[:15]]
    doc_lines = [_doc_brief(d) for d in (documents or [])[:8]]

    prompt = (
        f"请把 {date} 的工作记录归纳成一份日报，而不是逐条复述。\n\n"
        f"用户：{user_id}\n素材统计：{stats}\n\n"
        "碎片：\n" + ("\n".join(briefs) if briefs else "（无本机碎片）") + "\n\n"
        + ("飞书上下文：\n" + "\n".join(feishu_lines) + "\n\n" if feishu_lines else "")
        + ("关联文档：\n" + "\n".join(doc_lines) + "\n\n" if doc_lines else "")
        + ("待办：\n" + "\n".join(todo_lines) + "\n\n" if todo_lines else "")
        + "要求：\n"
        "1. 合并同主题、同项目的记录，写成「动作 → 结果/影响」的进展；没有结果的写「推进中/待验证」，不要虚构结果。\n"
        "2. 只使用素材中出现的事实、项目名和数字，不得补造。\n"
        "3. headline 一句话，不超过 40 字，点出当天最重要的事。\n"
        "4. overview 2-4 句，说明当天主线、最大进展、主要风险。\n"
        "5. progress 3-5 条，优先有结果、指标、上线的；decisions 0-3 条，写清取舍理由；"
        "risks 0-3 条，写阻塞、隐患或待验证项；next_steps 1-3 条，来自待办或风险的自然延续。\n"
        "6. themes 3-5 个短标签，不要与 progress 重复。\n"
        "7. 如有关联文档，吸收其中的结论、指标与调整，与碎片形成互补，避免重复罗列。\n"
        "8. 不要输出 fragment_id、capture_id 或 Markdown 标题；敏感信息只写占位，不复述具体值。\n"
        "9. 使用书面中文，避免「我们/大家」和口号式表达。"
    )
    parsed = llm_client.call_structured(
        prompt, DailyNarrative,
        system="你是资深研发负责人的日报归纳助手，只输出结构化 JSON。",
        scene="report",
    )
    if parsed is None:
        return None, {"llm_available": True, "message": "LLM 调用失败，使用规则汇总"}
    return parsed, {"llm_available": True, "message": "", "model": llm_client.model_name()}


def _period_narrative(
    period_type: str, start: str, end: str, user_id: str,
    frags: list[dict], reports: list[dict],
) -> tuple[Optional[PeriodNarrative], dict]:
    """调用 LLM 归纳周 / 月周期；失败返回 None，由规则渲染降级。"""
    if not llm_client.is_configured():
        return None, {"llm_available": False, "message": "LLM 未配置，使用规则汇总"}
    if not frags and not reports:
        return None, {"llm_available": True, "message": "无素材"}

    label = "周报" if period_type == "weekly" else "月报"
    pnames = _project_names(frags)
    counts = Counter(f.get("bucket") or "other" for f in frags)
    topics = Counter(_topic(f) for f in frags)
    projects = Counter(pnames.get(f.get("project_id") or "", f.get("project_id") or "未归项目")
                       for f in frags)
    briefs = [_brief_fragment(f, pnames, include_date=True) for f in frags[:150]]
    digests = [
        f"- {r.get('date') or ''} · {_report_digest(r)}"
        for r in reports[:31]
    ]
    todos: list[str] = []
    for f in frags:
        for t in (f.get("action_items") or []):
            t = str(t).strip()
            if t and t not in todos:
                todos.append(t)

    prompt = (
        f"请基于 {start} ~ {end} 的日报与碎片，归纳一份{label}。\n\n"
        f"用户：{user_id}\n"
        f"周期：{start} ~ {end}\n"
        f"素材：碎片 {len(frags)} 条，日报 {len(reports)} 份；"
        + "；".join(f"{_BUCKET_LABEL.get(k, k)} {counts[k]}" for k in _BUCKET_ORDER if counts.get(k))
        + ("；项目：" + "、".join(f"{k}({v})" for k, v in projects.most_common(6)) if projects else "")
        + ("；主题：" + "、".join(f"{k}({v})" for k, v in topics.most_common(8)) if topics else "")
        + "\n\n"
        + ("日报摘要：\n" + "\n".join(digests) + "\n\n" if digests else "")
        + ("关键碎片：\n" + "\n".join(briefs) + "\n\n" if briefs else "")
        + ("待办：\n" + "\n".join(f"- {t}" for t in todos[:20]) + "\n\n" if todos else "")
        + "要求：\n"
        "1. 跨天归纳，不按日期罗列。识别周期主线、投入方向、结果与影响；合并重复事项。\n"
        "2. outcomes 3-5 条，优先上线、指标、交付、决策落地；没有结果的写推进状态。\n"
        "3. decisions 0-3 条，体现决策演进与取舍，而不是重复某一天的结论。\n"
        "4. risks 0-3 条，识别反复出现的阻塞、隐患和遗留风险。\n"
        "5. next_steps 2-4 条，面向下一周期，能直接执行。\n"
        "6. overview 3-5 句，说明周期主线、最大变化和整体判断。\n"
        "7. headline 一句话，不超过 50 字；themes 3-5 个短标签。\n"
        "8. 只使用素材中的事实与数字，不得补造；不要输出 fragment_id 或 Markdown 标题；敏感信息只写占位。\n"
        "9. 使用书面中文，避免流水账和口号式表达。"
    )
    parsed = llm_client.call_structured(
        prompt, PeriodNarrative,
        system="你是资深研发负责人的周期总结助手，只输出结构化 JSON。",
        scene="report",
    )
    if parsed is None:
        return None, {"llm_available": True, "message": "LLM 调用失败，使用规则汇总"}
    return parsed, {"llm_available": True, "message": "", "model": llm_client.model_name()}


def _one_liner(frags: list[dict], project_names: Optional[dict[str, str]] = None) -> str:
    """一句话概括当天，优先写关键进展，其次决策。"""
    if not frags:
        return "今日无本机碎片，以下汇总来自飞书输入。"
    project_names = project_names or {}
    projects = Counter(f.get("project_id") or "未归项目" for f in frags)
    top_pid = projects.most_common(1)[0][0]
    top_project = project_names.get(top_pid, top_pid)
    progress = [f for f in frags if (f.get("bucket") or "") == "progress"]
    decisions = [f for f in frags if (f.get("bucket") or "") == "decision"]
    if progress:
        return f"推进「{top_project}」{len(progress)} 项关键进展：{_short(_line(progress[0]), 60)}"
    if decisions:
        return f"围绕「{top_project}」形成 {len(decisions)} 项决策：{_short(_line(decisions[0]), 60)}"
    topics = len({_topic(f) for f in frags})
    return f"完成 {len(frags)} 条工作记录，覆盖 {topics} 个主题。"


def _feishu_lines(feishu: Optional[dict]) -> list[str]:
    """飞书输入摘要：主要协作人、聊天文件、读取的文档。"""
    if not feishu:
        return []
    msgs = feishu.get("messages") or []
    docs = feishu.get("docs") or []
    lines: list[str] = []
    if msgs:
        senders = Counter(m.get("sender") for m in msgs if m.get("sender"))
        names = "、".join(n for n, _ in senders.most_common(3)) or "飞书"
        line = f"- 聊天 {len(msgs)} 条，主要来自 {names}"
        files = [m.get("content") for m in msgs if m.get("is_file")]
        if files:
            line += f"；聊天文件 {len(files)} 个：" + "、".join(str(x) for x in files[:3])
        lines.append(line)
    if docs:
        titles = [d.get("title") or "未命名文档" for d in docs]
        lines.append(f"- 读取文档 {len(docs)} 篇：" + "、".join(f"《{t}》" for t in titles[:3]))
    return lines


def _feishu_meta(feishu: Optional[dict]) -> dict:
    """飞书上下文的可展示统计。"""
    if not feishu:
        return {"message_count": 0, "file_count": 0, "doc_count": 0,
                "todo_count": 0, "notes": []}
    msgs = feishu.get("messages") or []
    docs = feishu.get("docs") or []
    return {
        "message_count": len(msgs),
        "file_count": sum(1 for m in msgs if m.get("is_file")),
        "doc_count": len(docs),
        "todo_count": len(feishu.get("todos") or []),
        "notes": feishu.get("notes") or [],
    }


def _todo_text(item) -> str:
    if isinstance(item, str):
        return item.strip()
    text = str(item.get("text") or "").strip()
    source = str(item.get("source") or "").strip()
    return f"{text}（{source}）" if source and text else text


def _dedupe_todos(items: list) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = _todo_text(item)
        key = text[:60]
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def _owned_projects(user_id: str) -> dict[str, dict]:
    """该用户负责的项目（project_id → project）。任何异常降级为空。"""
    try:
        from project_store import get_project_store

        return {p["project_id"]: p
                for p in get_project_store().list_owned_projects(user_id)}
    except Exception:  # noqa: BLE001
        return {}


def _project_experience_lines(frags: list[dict], user_id: str) -> list[str]:
    """负责人当日日报的项目经验段：按项目汇总决策 / 需规避 / 上线注意。

    仅项目负责人可见此段；普通成员不渲染。零 LLM、确定性聚合。
    """
    owned = _owned_projects(user_id)
    if not owned:
        return []
    by_pid: dict[str, list[dict]] = {}
    for f in frags:
        pid = f.get("project_id") or ""
        if pid in owned:
            by_pid.setdefault(pid, []).append(f)
    if not by_pid:
        return []

    lines = ["## 项目经验（负责人）", ""]
    for pid, items in by_pid.items():
        name = owned[pid].get("name") or pid
        lines.append(f"### {name}")
        decisions = [f for f in items if (f.get("bucket") or "") == "decision"]
        risks = [f for f in items if (f.get("bucket") or "") in ("blocker", "learning")]
        progress = [f for f in items if (f.get("bucket") or "") == "progress"]
        if decisions:
            lines.append("- 项目决策：" + "；".join(
                _short(_line(f), 70) for f in decisions[:2]))
        if risks:
            lines.append("- 需规避 / 注意：" + "；".join(
                _short(_line(f), 70) for f in risks[:3]))
        if progress:
            lines.append("- 关键进展：" + "；".join(
                _short(_line(f), 70) for f in progress[:2]))
        lines.append("")
    return lines


def _render(frags: list[dict], date: str, user_id: str,
            feishu: Optional[dict] = None, todos: Optional[list[str]] = None,
            narrative: Optional[DailyNarrative] = None,
            llm_meta: Optional[dict] = None,
            documents: Optional[list[dict]] = None) -> str:
    by_bucket: dict[str, list[dict]] = {}
    for f in frags:
        by_bucket.setdefault(f.get("bucket") or "other", []).append(f)

    counts = Counter(f.get("bucket") or "other" for f in frags)
    pnames = _project_names(frags)
    projects = Counter(
        pnames.get(f.get("project_id") or "", f.get("project_id") or "未归项目")
        for f in frags
    )
    topics = Counter(_topic(f) for f in frags)
    derived_pairs = [
        (f.get("derived_experience"), _topic(f))
        for f in frags if f.get("derived_experience")
    ]
    fmeta = _feishu_meta(feishu)
    llm_meta = llm_meta or {}
    use_llm = _narrative_ready(narrative)

    lines = [f"# 日报 · {date}", ""]
    if use_llm:
        headline = _clean_inline(narrative.headline or _one_liner(frags, pnames), 90)
        lines.append(f"> **今日摘要**：{headline}")
        lines.append("")
        lines.append(
            f"> LLM 归纳 · 基于 {len(frags)} 条碎片、{len(todos or [])} 条待办；"
            "证据清单见文末。")
        lines.append("")
    else:
        lines.append(f"> **今日摘要**：{_one_liner(frags, pnames)}")
        if llm_meta and not llm_meta.get("llm_available"):
            lines.append("> LLM 未配置，以下为规则汇总。")
        elif llm_meta:
            lines.append("> LLM 归纳暂不可用，以下为规则汇总。")
        lines.append("")

    lines.append(f"- 用户：{user_id}")
    if frags:
        lines.append("- 素材：" + " · ".join(
            f"{_BUCKET_LABEL.get(k, k)} {counts[k]}" for k in _BUCKET_ORDER if counts.get(k)))
        lines.append("- 项目：" + "、".join(f"{k}（{v}）" for k, v in projects.most_common()))
        theme_names = narrative.themes if use_llm and narrative.themes else \
            [k for k, _ in topics.most_common(5)]
        lines.append("- 主题：" + "、".join(theme_names))
    else:
        lines.append("- 素材：本机今日无碎片（以下内容来自飞书）")
    if derived_pairs:
        lines.append("- 关联产出：" + "、".join(topic or _card_title(cid) for cid, topic in derived_pairs))
    if documents:
        lines.append(f"- 文档：{len(documents)} 篇")
    if fmeta["message_count"] or fmeta["doc_count"]:
        lines.append(
            f"- 飞书：聊天 {fmeta['message_count']} 条 · 文件 {fmeta['file_count']} 个"
            f" · 文档 {fmeta['doc_count']} 篇")
    lines.append("")

    if use_llm:
        if narrative.overview:
            lines.append("## 工作概览")
            lines.append("")
            lines.append(_clean_paragraph(narrative.overview))
            lines.append("")
        if narrative.progress:
            lines.append("## 关键进展")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.progress if _clean_bullet(x))
            lines.append("")
        if narrative.decisions:
            lines.append("## 决策与取舍")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.decisions if _clean_bullet(x))
            lines.append("")
        if narrative.risks:
            lines.append("## 风险与待验证")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.risks if _clean_bullet(x))
            lines.append("")
        if narrative.next_steps:
            lines.append("## 下一步")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.next_steps if _clean_bullet(x))
            lines.append("")
    else:
        for bucket in _BUCKET_ORDER:
            items = by_bucket.get(bucket)
            if not items:
                continue
            lines.append(f"## {_BUCKET_LABEL[bucket]}")
            for f in items:
                lines.append(f"- **{_topic(f)}** · {_line(f)}")
            lines.append("")

    if derived_pairs:
        lines.append("## 关联产出")
        for cid, topic in derived_pairs:
            lines.append(f"- {topic or _card_title(cid)}")
        lines.append("")

    project_lines = _project_experience_lines(frags, user_id)
    if project_lines:
        lines.extend(project_lines)

    if documents:
        lines.append("## 关联文档")
        for d in documents:
            title = str(d.get("title") or "飞书文档").strip()
            summary = str(d.get("summary") or "").strip()
            url = str(d.get("url") or "").strip()
            item = f"- 《{title}》"
            if summary:
                item += f" · {summary}"
            if url:
                item += f" · [链接]({url})"
            lines.append(item)
        lines.append("")

    feishu_lines = _feishu_lines(feishu)
    if feishu_lines:
        lines.append("## 飞书输入")
        lines.extend(feishu_lines)
        lines.append("")

    if todos:
        lines.append("## 待办清单")
        lines.extend(f"- {t}" for t in todos)
        lines.append("")

    if frags:
        lines.append("## 证据")
        for i, f in enumerate(frags[:80], 1):
            lines.append(f"- 记录 {i} · {_topic(f)}")
        if len(frags) > 80:
            lines.append(f"- …另有 {len(frags) - 80} 条，见报告素材")
        lines.append("")
    return "\n".join(lines)


def _collect_feishu(date: str, include_docs: Optional[bool] = None) -> Optional[dict]:
    """抓取飞书聊天/文档上下文；任何异常都降级为空，不阻断日报生成。"""
    try:
        from web.feishu_digest import collect
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "messages": [], "docs": [], "todos": [],
                "notes": [f"飞书模块不可用：{e}"]}

    if include_docs is None:
        try:
            import config_store
            include_docs = bool(config_store.load_settings().get("feishu_include_docs", True))
        except Exception:  # noqa: BLE001
            include_docs = True
    return collect(date, include_docs=include_docs)


def _setting(key: str, default):
    try:
        import config_store

        return config_store.load_settings().get(key, default)
    except Exception:  # noqa: BLE001
        return default


def _auto_push(report_id: str) -> dict:
    """日报 / 周报 / 月报生成后的相关公开经验推送（受设置开关控制）。"""
    if not _setting("report_auto_push", True):
        return {"count": 0, "pushed": [], "skipped": "auto_push_disabled"}
    try:
        from mcp_tools.push_experience import push_relevant_cards

        res = push_relevant_cards(
            report_id, max_classification=str(_setting("max_classification", "L4") or "L4")
        )
    except Exception as e:  # noqa: BLE001
        return {"count": 0, "pushed": [], "skipped": f"push_error: {e}"}
    # 每次生成都发站内消息：新推送的卡片优先，幂等跳过时复用日报已推送的卡片
    try:
        from notification_store import notify

        uid = res.get("user_id") or ""
        items = list(res.get("pushed") or [])
        if not items or not uid:
            from daily_report_store import get_daily_report_store

            report = get_daily_report_store().get(report_id) or {}
            uid = uid or (report.get("user_id") or "")
            if not items:
                items = [{"card_id": cid} for cid in (report.get("pushed_public_refs") or [])]
        for item in items:
            cid = (item or {}).get("card_id")
            if not cid:
                continue
            question = (item.get("question") or "").strip()
            if not question:
                try:
                    from storage import get_store

                    card = get_store().get_card(cid)
                    question = (getattr(card, "question", "") or getattr(card, "title", "") or "").strip()
                except Exception:
                    question = ""
            question = question or "与今日日报相关的公开经验"
            topic = (item.get("matched_topic") or "").strip()
            body = f"{question}（匹配：{topic}）" if topic else question
            notify(uid, "recommend", "相关经验推荐", body,
                   {"kind": "card", "card_id": cid})
    except Exception:  # noqa: BLE001 消息失败不影响推送结果
        pass
    return res


def _auto_extract_for_report(frags: list[dict], user_id: str, limit: int = 2) -> dict:
    """日报生成时同步检查可提炼碎片，尝试提炼并返回候选与产出卡片。

    只处理未关联经验、非敏感、文本足够的碎片，最多提炼 limit 条，避免拖慢生成。
    """
    from web.fragment_service import extract_fragment

    candidates: list[str] = []
    for f in frags:
        if f.get("derived_experience") or f.get("contains_sensitive"):
            continue
        text = (f.get("summary") or f.get("raw_content") or f.get("ocr_text") or "").strip()
        if len(text) < 40:
            continue
        candidates.append(f.get("fragment_id") or "")
        if len(candidates) >= 20:
            break
    candidates = [c for c in candidates if c]
    extracted: list[dict] = []
    for fid in candidates[:max(1, int(limit))]:
        try:
            res = extract_fragment(fid, user_id)
        except Exception:  # noqa: BLE001 单条失败不阻断日报
            continue
        cid = res.get("persisted_card_id") or res.get("reused_card_id")
        if cid:
            extracted.append({"card_id": cid, "fragment_id": fid,
                              "status": res.get("status")})
    return {"candidates": candidates, "extracted": extracted}


def generate_report(user_id: str, date: str, include_feishu: bool = True,
                    include_docs: Optional[bool] = None,
                    auto_extract: bool = False) -> dict:
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(user_id=user_id, date_from=date, date_to=date, limit=1000)

    # 截图碎片延迟 OCR：提取日报时在后台补齐图片文本（采集阶段不识别）
    ocr_stats = {"pending": 0, "recognized": 0, "failed": 0, "skipped": 0}
    try:
        from web.ocr_backfill import ensure_fragment_ocr

        ocr_stats = ensure_fragment_ocr(frags)
    except Exception:  # noqa: BLE001 OCR 失败不阻断日报
        pass

    extract_info = {"candidates": [], "extracted": []}
    if auto_extract:
        extract_info = _auto_extract_for_report(frags, user_id)

    feishu = _collect_feishu(date, include_docs) if include_feishu else None
    feishu_todos = (feishu or {}).get("todos") or []
    documents = _day_documents(user_id, date)
    if not frags and not feishu_todos and not documents:
        return {"ok": False, "reason": "no_fragments", "date": date,
                "message": f"{date} 没有可汇总的碎片、飞书待办或关联文档",
                "feishu": _feishu_meta(feishu)}

    frag_todos = []
    for f in frags:
        for t in (f.get("action_items") or []):
            if t and t not in frag_todos:
                frag_todos.append(str(t))
    todo_lines = _dedupe_todos([{"text": t, "source": ""} for t in frag_todos] + feishu_todos)

    narrative, llm_meta = _daily_narrative(
        frags, date, user_id, feishu, todo_lines, documents=documents)
    summary = _render(frags, date, user_id, feishu=feishu, todos=todo_lines,
                      narrative=narrative, llm_meta=llm_meta, documents=documents)
    drs = daily_report_store.get_daily_report_store()
    existing = drs.get_by_date(user_id, date)
    created = False
    if existing:
        report_id = existing["report_id"]
        drs.update_summary(report_id, summary)
        drs.set_fragments(report_id, [f["fragment_id"] for f in frags])
    else:
        report_id, created = drs.create_draft(
            user_id, date, fragments=[f["fragment_id"] for f in frags],
            summary=summary, report_type="daily")
        drs.update_summary(report_id, summary)
    drs.set_todo(report_id, todo_lines)
    try:
        from todo_store import get_todo_store

        get_todo_store().sync_report(user_id, date, report_id, todo_lines)
    except Exception:  # noqa: BLE001
        pass

    for f in frags:
        cid = f.get("derived_experience")
        if cid:
            try:
                drs.add_derived(report_id, cid)
            except Exception:
                pass
    for item in (extract_info.get("extracted") or []):
        try:
            drs.add_derived(report_id, item["card_id"])
        except Exception:
            pass

    counts = Counter(f.get("bucket") or "other" for f in frags)
    push = _auto_push(report_id)
    return {
        "ok": True,
        "report_id": report_id,
        "date": date,
        "created": created,
        "fragment_count": len(frags),
        "by_bucket": dict(counts),
        "summary": summary,
        "llm_used": _narrative_ready(narrative),
        "llm": llm_meta,
        "todo_count": len(todo_lines),
        "todos": todo_lines,
        "document_count": len(documents),
        "extract_candidates": extract_info.get("candidates") or [],
        "extracted_count": len(extract_info.get("extracted") or []),
        "extracted_cards": [x.get("card_id") for x in (extract_info.get("extracted") or [])],
        "feishu": _feishu_meta(feishu),
        "pushed_count": push.get("count", 0),
        "pushed": push.get("pushed") or [],
        "push_skipped": push.get("skipped"),
        "ocr": ocr_stats,
    }


def unreported_dates(user_id: str, limit: int = 60) -> list[dict]:
    fs = fragment_store.get_fragment_store()
    drs = daily_report_store.get_daily_report_store()
    frags = fs.list_by_window(user_id=user_id, limit=5000)
    counts = Counter(f.get("date") for f in frags if f.get("date"))
    reports = drs.list_by_window(user_id, limit=2000)
    covered = {r.get("date") for r in reports}
    out = [
        {"date": d, "fragment_count": n}
        for d, n in counts.items() if d and d not in covered
    ]
    out.sort(key=lambda x: x["date"], reverse=True)
    return out[:limit]


# ============================================================= 周报 / 月报
def period_range(period_type: str, anchor: Optional[str] = None) -> tuple[str, str]:
    """返回上一个完整周期的 [start, end]（YYYY-MM-DD）。

    weekly：上周一 ~ 上周日；monthly：上月 1 日 ~ 上月最后一天。
    """
    from datetime import date as _date, timedelta

    if anchor:
        try:
            d = _date.fromisoformat(str(anchor)[:10])
        except ValueError:
            d = _date.today()
    else:
        d = _date.today()

    if period_type == "weekly":
        end = d - timedelta(days=d.weekday() + 1)
        start = end - timedelta(days=6)
    else:
        first_this_month = d.replace(day=1)
        end = first_this_month - timedelta(days=1)
        start = end.replace(day=1)
    return start.isoformat(), end.isoformat()


def _report_digest(report: dict) -> str:
    """日报摘要：优先取「今日摘要」行，否则取正文前 100 字。"""
    summary = str(report.get("summary") or "")
    for line in summary.splitlines():
        if "今日摘要" in line:
            return _short(line.replace(">", "").strip(), 100)
    body = [ln.strip() for ln in summary.splitlines()
            if ln.strip() and not ln.startswith("#") and not ln.startswith(">")]
    return _short(body[0] if body else "", 100)


def _period_markdown(period_type: str, start: str, end: str, user_id: str,
                     frags: list[dict], reports: list[dict],
                     narrative: Optional[PeriodNarrative] = None,
                     llm_meta: Optional[dict] = None) -> str:
    label = "周报" if period_type == "weekly" else "月报"
    pnames = _project_names(frags)
    counts = Counter(f.get("bucket") or "other" for f in frags)
    topics = Counter(_topic(f) for f in frags)
    projects = Counter(pnames.get(f.get("project_id") or "", f.get("project_id") or "未归项目")
                       for f in frags)
    derived: list[str] = []
    for f in frags:
        cid = f.get("derived_experience")
        if cid and cid not in derived:
            derived.append(cid)
    for r in reports:
        for cid in (r.get("derived_experiences") or []):
            if cid and cid not in derived:
                derived.append(cid)
    llm_meta = llm_meta or {}
    use_llm = _narrative_ready(narrative)

    lines = [f"# {label} · {start} ~ {end}", ""]
    if use_llm:
        headline = _clean_inline(
            narrative.headline
            or f"{len(frags)} 条碎片，覆盖 {len(topics)} 个主题、{len(projects)} 个项目",
            110)
        lines.append(f"> **周期概览**：{headline}")
        lines.append("")
        lines.append(
            f"> LLM 归纳 · 基于 {len(frags)} 条碎片、{len(reports)} 份日报；"
            "日报索引与证据清单见文末。")
        lines.append("")
    else:
        lines.append(f"> **周期概览**：{len(frags)} 条碎片，覆盖 {len(topics)} 个主题、"
                     f"{len(projects)} 个项目，生成 {len(reports)} 份日报。")
        if llm_meta and not llm_meta.get("llm_available"):
            lines.append("> LLM 未配置，以下为规则汇总。")
        elif llm_meta:
            lines.append("> LLM 归纳暂不可用，以下为规则汇总。")
        lines.append("")

    lines.append(f"- 用户：{user_id}")
    lines.append("- 周期：" + f"{start} ~ {end}")
    lines.append("- 素材：" + (" · ".join(
        f"{_BUCKET_LABEL.get(k, k)} {counts[k]}" for k in _BUCKET_ORDER if counts.get(k)) or "无"))
    if projects:
        lines.append("- 项目：" + "、".join(f"{k}（{v}）" for k, v in projects.most_common(8)))
    theme_names = narrative.themes if use_llm and narrative.themes else \
        [f"{k}（{v}）" for k, v in topics.most_common(8)]
    if theme_names:
        lines.append("- 主题：" + "、".join(theme_names))
    lines.append("")

    if use_llm:
        if narrative.overview:
            lines.append("## 周期主线")
            lines.append("")
            lines.append(_clean_paragraph(narrative.overview))
            lines.append("")
        if narrative.outcomes:
            lines.append("## 关键成果")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.outcomes if _clean_bullet(x))
            lines.append("")
        if narrative.decisions:
            lines.append("## 决策演进")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.decisions if _clean_bullet(x))
            lines.append("")
        if narrative.risks:
            lines.append("## 风险与遗留")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.risks if _clean_bullet(x))
            lines.append("")
        if narrative.next_steps:
            lines.append("## 下阶段建议")
            lines.extend(f"- {_clean_bullet(x)}" for x in narrative.next_steps if _clean_bullet(x))
            lines.append("")
    else:
        by_bucket: dict[str, list[dict]] = {}
        for f in frags:
            by_bucket.setdefault(f.get("bucket") or "other", []).append(f)
        for bucket in _BUCKET_ORDER:
            items = by_bucket.get(bucket)
            if not items:
                continue
            lines.append(f"## {_BUCKET_LABEL[bucket]}")
            for f in items[:20]:
                lines.append(f"- **{_topic(f)}** · {_line(f)}")
            if len(items) > 20:
                lines.append(f"- …另有 {len(items) - 20} 条")
            lines.append("")

        by_pid: dict[str, list[dict]] = {}
        for f in frags:
            pid = f.get("project_id") or ""
            if pid:
                by_pid.setdefault(pid, []).append(f)
        if by_pid:
            lines.append("## 按项目")
            for pid, items in sorted(by_pid.items(), key=lambda kv: -len(kv[1]))[:8]:
                lines.append(f"### {pnames.get(pid) or '未命名项目'}")
                highlights = [f for f in items if (f.get("bucket") or "") in ("progress", "decision")]
                for f in (highlights or items)[:3]:
                    lines.append(f"- {_short(_line(f), 90)}")
                lines.append("")

    if reports:
        lines.append("## 日报索引")
        for r in reports:
            lines.append(f"- {r.get('date') or ''} · {_report_digest(r)}")
        lines.append("")

    if derived:
        lines.append("## 产出卡片")
        lines.extend(f"- {_card_title(cid)}" for cid in derived[:50])
        if len(derived) > 50:
            lines.append(f"- …另有 {len(derived) - 50} 张")
        lines.append("")

    todos: list[str] = []
    for f in frags:
        for t in (f.get("action_items") or []):
            t = str(t).strip()
            if t and t not in todos:
                todos.append(t)
    if todos:
        lines.append("## 待办清单")
        lines.extend(f"- {t}" for t in todos[:12])
        if len(todos) > 12:
            lines.append(f"- …另有 {len(todos) - 12} 条")
        lines.append("")

    if frags:
        lines.append("## 证据")
        for i, f in enumerate(frags[:80], 1):
            lines.append(f"- 记录 {i} · {_topic(f)}")
        if len(frags) > 80:
            lines.append(f"- …另有 {len(frags) - 80} 条")
        lines.append("")
    return "\n".join(lines)


def generate_period_report(user_id: str, period_type: str,
                           anchor: Optional[str] = None) -> dict:
    """生成上一个完整周期的周报 / 月报（幂等：同周期复用并刷新正文）。

    LLM 优先做跨周期归纳，失败时退回碎片与日报的确定性聚合；生成后按设置自动推送
    相关公开经验。
    """
    if period_type not in ("weekly", "monthly"):
        return {"ok": False, "reason": "bad_period_type", "period_type": period_type}
    t0 = time.perf_counter()
    start, end = period_range(period_type, anchor)
    fs = fragment_store.get_fragment_store()
    drs = daily_report_store.get_daily_report_store()
    frags = fs.list_by_window(user_id=user_id, date_from=start, date_to=end, limit=5000)
    reports = drs.list_by_window(user_id, date_from=start, date_to=end,
                                 report_type="daily", limit=1000)
    t_load = time.perf_counter()
    if not frags and not reports:
        return {"ok": False, "reason": "no_fragments",
                "period_type": period_type, "start": start, "end": end,
                "message": f"{start} ~ {end} 没有可汇总的碎片或日报"}

    narrative, llm_meta = _period_narrative(
        period_type, start, end, user_id, frags, reports)
    t_llm = time.perf_counter()
    summary = _period_markdown(period_type, start, end, user_id, frags, reports,
                               narrative=narrative, llm_meta=llm_meta)
    t_render = time.perf_counter()
    existing = drs.get_by_date(user_id, end, period_type)
    created = False
    if existing:
        report_id = existing["report_id"]
        drs.update_summary(report_id, summary)
        drs.set_fragments(report_id, [f["fragment_id"] for f in frags])
    else:
        report_id, created = drs.create_draft(
            user_id, end, fragments=[f["fragment_id"] for f in frags],
            summary=summary, report_type=period_type)
        drs.update_summary(report_id, summary)

    for f in frags:
        cid = f.get("derived_experience")
        if cid:
            try:
                drs.add_derived(report_id, cid)
            except Exception:  # noqa: BLE001
                pass

    t_save = time.perf_counter()
    push = _auto_push(report_id)
    t_end = time.perf_counter()
    logger.warning(
        "period_report timing type=%s user=%s total=%.2fs load=%.2fs llm=%.2fs "
        "render=%.2fs save=%.2fs push=%.2fs frags=%d reports=%d",
        period_type, user_id, t_end - t0, t_load - t0, t_llm - t_load,
        t_render - t_llm, t_save - t_render, t_end - t_save,
        len(frags), len(reports),
    )
    return {
        "ok": True,
        "report_id": report_id,
        "report_type": period_type,
        "start": start,
        "end": end,
        "created": created,
        "fragment_count": len(frags),
        "daily_report_count": len(reports),
        "summary": summary,
        "llm_used": _narrative_ready(narrative),
        "llm": llm_meta,
        "pushed_count": push.get("count", 0),
        "pushed": push.get("pushed") or [],
        "push_skipped": push.get("skipped"),
    }
