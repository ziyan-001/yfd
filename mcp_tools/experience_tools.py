# -*- coding: utf-8 -*-
"""经历总结 Agent 的查询/生成类工具（纯函数层）。

P0 地基：
  - project_timeline：某人某项目的经历时间线（store 层已有，此处包装为工具入参）
  - period_report_generate：任意 start~end 期间报告草稿（零 LLM 确定性渲染 + 可选 LLM 润色）

P2/P3：
  - growth_trajectory：某人某 topic 的成长轨迹（按周聚合指标）
  - decision_recall：提取 decisions 字段做决策回忆录
  - period_diff：两份期间报告的增量差异

所有函数无状态、可被 mcp_server.py 用 @mcp.tool() 注册，也可被 Agent 编排直接调用。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
sys.path.insert(0, str(_KNOWLEDGE_DIR / "mcp_tools"))

import project_store  # noqa: E402
import fragment_store  # noqa: E402
import daily_report_store  # noqa: E402
import llm_client  # noqa: E402

# 与日报 Agent（daily-report-agent BUCKETS）完全一致的分桶口径
_DEFAULT_BUCKETS = ["progress", "decision", "blocker", "learning", "other"]
# L2 未回填 bucket 时的兜底映射：experience_type → 最接近的业务桶（保证与日报同口径）
_EXP_TYPE_TO_BUCKET = {
    "decision": "decision",
    "pitfall": "blocker",
    "result": "progress",
    "reflection": "learning",
}


# ============================================================= P0
def project_timeline(user_id: str, project_id: str) -> Optional[dict]:
    """某人某项目的经历时间线：项目窗口内该 user 的碎片 + 日报。

    返回 {project, fragments, reports}；project 不存在返回 None。
    碎片同时返回 project_id 匹配与窗口内未回填的（避免漏数据）。
    """
    return project_store.get_project_store().timeline(user_id, project_id)


def _bucket_of(f: dict) -> str:
    b = (f.get("bucket") or "").strip()
    if b in _DEFAULT_BUCKETS:
        return b
    et = (f.get("experience_type") or "").strip()
    return _EXP_TYPE_TO_BUCKET.get(et, "other")


def _evidence_valid(f: dict) -> dict:
    """仅保留绑定了 capture_id 的断言；无则返回空 dict。"""
    ev = f.get("evidence")
    valid: dict = {}
    if isinstance(ev, dict):
        for claim, cap_ids in ev.items():
            if isinstance(cap_ids, list) and cap_ids:
                valid[claim] = cap_ids
    return valid


def period_report_generate(
    user_id: str,
    start: str,
    end: str,
    with_llm: bool = False,
) -> dict:
    """任意期间报告草稿：start~end（YYYY-MM-DD）。

    零 LLM 确定性渲染（分桶 + 证据校验 + markdown）；with_llm=True 时追加一段
    LLM 生成的期间摘要（LLM 不可用则降级，不影响草稿主体）。
    """
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(user_id=user_id, date_from=start, date_to=end, limit=2000)
    if not frags:
        return {
            "user_id": user_id, "start": start, "end": end,
            "fragments": 0, "markdown": f"（{start} ~ {end} 内无碎片）",
        }

    # 分桶
    buckets: dict[str, list[dict]] = {}
    for f in frags:
        buckets.setdefault(_bucket_of(f), []).append(f)
    # 证据校验（裁剪无 capture 的断言，碎片本身保留）
    cleaned: dict[str, list[dict]] = {}
    for b, items in buckets.items():
        cleaned[b] = []
        for f in items:
            f2 = dict(f)
            f2["evidence_valid"] = _evidence_valid(f2)
            cleaned[b].append(f2)

    n_total = len(frags)
    n_with_evidence = sum(1 for f in frags if _evidence_valid(f))
    n_sensitive = sum(1 for f in frags if f.get("contains_sensitive"))

    # 渲染 markdown
    lines: list[str] = [
        f"# 期间经历报告 {start} ~ {end}", "",
        f"- 归属：{user_id}",
        f"- 碎片总数：{n_total}",
        f"- 有证据断言：{n_with_evidence}",
        f"- 含敏感标记：{n_sensitive}",
        f"- 分桶：{ {b: len(v) for b, v in cleaned.items()} }",
        "",
    ]
    for b in [x for x in _DEFAULT_BUCKETS if x in cleaned] + [x for x in cleaned if x not in _DEFAULT_BUCKETS]:
        items = cleaned[b]
        lines.append(f"## {b}（{len(items)}）")
        for f in items:
            date = f.get("date") or "?"
            topic = f.get("topic") or (f.get("summary") or "")[:30]
            lines.append(f"- [{date}] {topic}")
            ev = f.get("evidence_valid") or {}
            if ev:
                for claim, cap_ids in ev.items():
                    lines.append(f"  - {claim}  _(evidence: {', '.join(cap_ids[:3])})_")
            elif f.get("derived_experience"):
                lines.append(f"  - 提炼：{str(f['derived_experience'])[:80]}")
            else:
                lines.append(f"  - _（待 L2 抽取）_ {str(f.get('summary') or '')[:60]}")
        lines.append("")

    # 可选 LLM 摘要
    llm_summary = None
    if with_llm:
        snippet = "\n".join(
            f"- [{f.get('date')}] {f.get('topic') or ''}: {str(f.get('summary') or '')[:50]}"
            for f in frags[:40]
        )
        prompt = (
            f"以下是用户 {user_id} 在 {start}~{end} 的 {n_total} 条经历碎片，"
            f"请用 3-5 句中文总结这段时间的核心工作、进展与亮点：\n\n{snippet}"
        )
        res = llm_client.call_llm(prompt)
        if res.get("available") and res.get("text"):
            llm_summary = res["text"].strip()

    md = "\n".join(lines)
    if llm_summary:
        md = f"# 期间经历报告 {start} ~ {end}\n\n## AI 摘要\n{llm_summary}\n\n" + md.split("\n", 1)[1]

    return {
        "user_id": user_id, "start": start, "end": end,
        "fragments": n_total, "buckets": {b: len(v) for b, v in cleaned.items()},
        "with_evidence": n_with_evidence, "sensitive": n_sensitive,
        "llm_summary": llm_summary, "markdown": md,
    }


# ============================================================= P2
def growth_trajectory(
    user_id: str,
    topic: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> dict:
    """成长轨迹：按周聚合某人的经历指标，返回时间序列。

    指标：每周碎片数、有证据数、含敏感数、涉及的 project/topic 集合。
    输出 markdown 表格 + 趋势观察（确定性，不调 LLM）。
    """
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(
        user_id=user_id, date_from=date_from, date_to=date_to, limit=5000,
    )
    if topic:
        frags = [f for f in frags if topic in (f.get("topic") or "") or topic in (f.get("summary") or "")]
    if not frags:
        return {"user_id": user_id, "topic": topic, "weeks": 0,
                "markdown": "（无数据）"}

    by_week: dict[str, list[dict]] = {}
    for f in frags:
        w = f.get("week") or f.get("date") or "?"
        by_week.setdefault(w, []).append(f)

    rows = []
    for w in sorted(by_week):
        items = by_week[w]
        rows.append({
            "week": w,
            "count": len(items),
            "with_evidence": sum(1 for f in items if _evidence_valid(f)),
            "sensitive": sum(1 for f in items if f.get("contains_sensitive")),
            "projects": sorted({f.get("project_id") for f in items if f.get("project_id")}),
            "topics": sorted({f.get("topic") for f in items if f.get("topic")})[:5],
        })

    lines = [f"# 成长轨迹 {user_id}" + (f" / topic={topic}" if topic else ""), "",
             "| 周 | 碎片数 | 有证据 | 敏感 | 涉及项目 | 主题 |",
             "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['week']} | {r['count']} | {r['with_evidence']} | "
                     f"{r['sensitive']} | {','.join(r['projects']) or '-'} | "
                     f"{','.join(r['topics']) or '-'} |")
    # 趋势观察
    counts = [r["count"] for r in rows]
    if len(counts) >= 2:
        trend = "上升" if counts[-1] > counts[0] else ("下降" if counts[-1] < counts[0] else "平稳")
        lines += ["", f"- 共 {len(rows)} 周，碎片数趋势：{trend}（首周 {counts[0]} → 末周 {counts[-1]}）"]
        lines.append(f"- 累计有证据比例：{sum(r['with_evidence'] for r in rows)/sum(counts):.0%}")
    return {"user_id": user_id, "topic": topic, "weeks": len(rows),
            "rows": rows, "markdown": "\n".join(lines)}


# ============================================================= P3
def decision_recall(user_id: str, date_from: Optional[str] = None,
                    date_to: Optional[str] = None) -> dict:
    """决策回忆录：提取窗口内碎片的 decisions 字段，按时间排列。"""
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(user_id=user_id, date_from=date_from, date_to=date_to, limit=5000)
    decisions = []
    for f in frags:
        dec = f.get("decisions")
        items = dec if isinstance(dec, list) else []
        for d in items:
            decisions.append({"date": f.get("date"), "fragment_id": f.get("fragment_id"),
                              "project_id": f.get("project_id"), "decision": d})
    lines = [f"# 决策回忆录 {user_id}", "", f"- 决策数：{len(decisions)}", ""]
    for d in decisions:
        lines.append(f"- [{d['date']}] {d['decision']}  _(来源 {d['fragment_id']})_")
    return {"user_id": user_id, "decisions": decisions, "count": len(decisions),
            "markdown": "\n".join(lines) if decisions else "（无决策记录）"}


def period_diff(user_id: str, start_a: str, end_a: str, start_b: str, end_b: str) -> dict:
    """两份期间报告的增量差异：B 相对 A 新增/消失的 topic 与碎片数。"""
    a = period_report_generate(user_id, start_a, end_a)
    b = period_report_generate(user_id, start_b, end_b)
    def _topic_set(report):
        fs = fragment_store.get_fragment_store()
        frags = fs.list_by_window(user_id=user_id, date_from=report["start"],
                                   date_to=report["end"], limit=5000)
        return {f.get("topic") for f in frags if f.get("topic")}
    ta, tb = _topic_set(a), _topic_set(b)
    return {
        "user_id": user_id,
        "period_a": f"{start_a}~{end_a}", "fragments_a": a["fragments"],
        "period_b": f"{start_b}~{end_b}", "fragments_b": b["fragments"],
        "new_topics": sorted(tb - ta),
        "disappeared_topics": sorted(ta - tb),
        "markdown": (
            f"# 期间差异 {user_id}\n\n"
            f"- A({start_a}~{end_a})：{a['fragments']} 碎片\n"
            f"- B({start_b}~{end_b})：{b['fragments']} 碎片\n\n"
            f"## B 新增主题\n" + "\n".join(f"- {t}" for t in sorted(tb - ta)) +
            f"\n\n## A 有 B 无\n" + "\n".join(f"- {t}" for t in sorted(ta - tb))
        ),
    }
