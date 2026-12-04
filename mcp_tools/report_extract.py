# -*- coding: utf-8 -*-
"""日报 → 经验卡提炼（B→A 链路）。

输入员工的一批日报（按其主题聚合），调用 LLM 归纳出 0~1 张可复用经验卡，
经要点质检后双写个人库 + 共享库，并把个人卡回填到代表日报的
derived_experiences，打通「日报 → 经验卡」链路。

设计要点：
  - 只依据日报原文归纳，不补充日报没有的信息；
  - 要点统一走 template_extract.assess_key_points 质检，2~6 条为合格；
  - 纯事务性日报允许 should_extract=false，不强行凑卡；
  - 默认 dry-run，只打印候选卡；--apply 才写库（写前自动备份）；
  - 幂等：同 contribute_id + question 已存在则跳过，重复执行不产生重复卡。

用法（在 knowledge 目录）：
  python -m mcp_tools.report_extract                      # 全部 mock 员工，dry-run
  python -m mcp_tools.report_extract --user emp_006       # 只处理一名员工
  python -m mcp_tools.report_extract --report DR_emp006_20261021
  python -m mcp_tools.report_extract --apply              # 写库
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
sys.path.insert(0, str(_KNOWLEDGE_DIR / "mcp_tools"))

import llm_client  # noqa: E402
import storage  # noqa: E402
import taxonomy  # noqa: E402
import daily_report_store  # noqa: E402
import fragment_store  # noqa: E402
import project_store  # noqa: E402
import user_profile_store  # noqa: E402
from mcp_tools.template_extract import assess_key_points  # noqa: E402
from mcp_tools.dedup import _exact_hash  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

SOURCE_TYPE = "report_refined"
MAX_REPORTS_PER_PROMPT = 8
_SUMMARY_MAX = 260

# 投资域主题（顺序即并列时的优先级）。命中数最多者胜，全不命中归「综合经验」。
TOPIC_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("回测框架与平台", ("回测框架", "回测平台", "选型", "平台底座", "研究平台")),
    ("因子研究与有效性检验", ("因子", "ic", "显著性", "分层收益", "有效因子")),
    ("过拟合防范与样本外验证", ("过拟合", "样本外", "稳健性", "滚动窗口")),
    ("研究流程与规范", ("流程规范", "标准流程", "执行口径", "规范")),
    ("策略归因与业绩复盘", ("归因", "业绩", "超额收益", "风格暴露")),
    ("择时策略框架", ("择时",)),
    ("仓位管理", ("仓位", "降仓", "波动率加权")),
    ("交易成本与执行", ("滑点", "冲击成本", "交易成本", "费率", "成交")),
    ("风控与合规", ("风控", "合规", "集中度", "杠杆", "换手率")),
    ("监控与告警", ("监控", "告警", "看板")),
    ("多策略组合", ("多策略", "相关性", "组合", "分散")),
    ("数据清洗与质量校验", ("清洗", "质量校验", "脏数据", "异常值", "复权")),
    ("数据对齐与时间戳", ("对齐", "时间戳", "时区", "撮合时间")),
    ("数据管线与性能", ("管线", "吞吐", "并行", "调度", "回灌")),
    ("数据血缘与数据治理", ("血缘", "数据目录", "授权", "许可", "资产盘点")),
    ("月度复盘", ("月度", "月报", "复盘")),
]
DEFAULT_TOPIC = "综合经验"

_SYSTEM = (
    "你是量化投研团队的知识编辑，负责把员工的日报归纳成一条可复用的经验卡。"
    "只依据日报明确写出的内容，不补充日报没有的信息，不编造数字与结论。"
    "输出必须是中文；不要输出代码、SQL、命令、Markdown 标题或链接。"
    "如果这段日报只是事务性安排、没有可复用经验，should_extract 置为 false。"
)

_PROMPT = (
    "以下是员工 {uid} 在主题「{topic}」下的一段连续日报（每行：日期 + 三段式摘要）。\n"
    "请把它们归纳成一条经验卡：\n"
    "1. question：12~30 字的中文主题或问题式标题，能被人检索到。\n"
    "2. solution：80~220 字的中文做法与结论，说明关键判断、执行步骤与效果；"
    "不写「今日」「明天」这类时间语，改写为可迁移的通用表述。\n"
    "3. key_points：3~6 条要点，每条 10~60 字，是具体可复用的结论、步骤或注意事项；"
    "不要编号、不要代码、不要链接。\n"
    "4. applicable_scene：一句话说明适用场景，不超过 40 字。\n"
    "5. tags：3~6 个中文标签，每个不超过 8 字。\n"
    "6. 若这段日报缺乏可复用经验，should_extract=false，并在 reason 说明。\n\n"
    "日报：\n{reports}"
)


class ReportCardDraft(BaseModel):
    """LLM 输出契约：0~1 张经验卡。"""

    should_extract: bool = Field(default=False, description="这段日报是否值得提炼成卡")
    reason: str = Field(default="", description="不提炼或提炼依据的简短说明")
    question: str = Field(default="", description="12~30 字的中文标题")
    solution: str = Field(default="", description="80~220 字的中文做法与结论")
    key_points: list[str] = Field(default_factory=list, description="3~6 条要点，每条 10~60 字")
    applicable_scene: str = Field(default="", description="适用场景，不超过 40 字")
    tags: list[str] = Field(default_factory=list, description="3~6 个中文标签")


# ------------------------------------------------------------- 项目经验卡（team）
_PROJECT_SYSTEM = (
    "你是研发团队的项目经验编辑，负责把项目负责人的项目过程记录归纳成一条团队可复用的"
    "项目经验卡。只依据给出的记录，不补充记录没有的信息，不编造数字与结论。"
    "输出必须是中文；不要输出代码、SQL、命令、Markdown 标题或链接。"
    "重点沉淀开发时需要规避的问题、上线注意事项与已知坑；"
    "如果这段记录只是例行事务、没有可复用经验，should_extract 置为 false。"
)

_PROJECT_PROMPT = (
    "以下是项目「{project}」（负责人 {owner}，域 {domain}）在主题「{topic}」下的一段过程记录"
    "（每行：日期｜记录）。\n"
    "请把它们归纳成一条**项目经验卡**，供项目成员在开发/上线时复用：\n"
    "1. question：12~30 字的中文主题或问题式标题，能被人检索到。\n"
    "2. solution：80~220 字的中文做法与结论，说明关键判断、执行步骤与效果；"
    "不写「今日」「明天」这类时间语，改写为可迁移的通用表述。\n"
    "3. key_points：3~6 条要点，每条 10~60 字，优先写开发规避点、上线注意事项、已知坑；"
    "不要编号、不要代码、不要链接。\n"
    "4. applicable_scene：一句话说明适用场景，不超过 40 字。\n"
    "5. tags：3~6 个中文标签，每个不超过 8 字。\n"
    "6. 若这段记录缺乏可复用经验，should_extract=false，并在 reason 说明。\n\n"
    "过程记录：\n{records}"
)


# ------------------------------------------------------------------ 主题聚合
def classify_topic(text: str) -> str:
    """按关键词命中数给日报归主题；并列取规则表靠前者，全不命中归「综合经验」。"""
    hay = (text or "").lower()
    best, best_n = DEFAULT_TOPIC, 0
    for topic, kws in TOPIC_RULES:
        n = sum(1 for kw in kws if kw.lower() in hay)
        if n > best_n:
            best, best_n = topic, n
    return best


def group_by_topic(reports: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for r in sorted(reports, key=lambda x: str(x.get("date") or "")):
        text = f"{r.get('summary') or ''}"
        topic = classify_topic(text)
        groups.setdefault(topic, []).append(r)
    return groups


# ------------------------------------------------------------------ 读取
def load_reports(user_ids: Optional[list[str]] = None,
                 report_ids: Optional[list[str]] = None) -> list[dict]:
    store = daily_report_store.get_daily_report_store()
    rows = store.conn.execute("SELECT * FROM daily_reports ORDER BY user_id, date").fetchall()
    out = []
    for row in rows:
        d = dict(row)
        if report_ids and d["report_id"] not in report_ids:
            continue
        if user_ids and d["user_id"] not in user_ids:
            continue
        # 只提炼已确认且非敏感的日报：草稿未定稿，敏感内容不得进入公开经验库
        if (d.get("report_type") or "daily") != "daily":
            continue
        if (d.get("status") or "draft") != "confirmed":
            continue
        if d.get("contains_sensitive"):
            continue
        if not (d.get("summary") or "").strip():
            continue
        out.append(d)
    return out


def employee_domain(user_id: str) -> str:
    prof = user_profile_store.get_user_profile_store().get(user_id) or {}
    return str(prof.get("domain") or taxonomy.DEFAULT_DOMAIN)


# ------------------------------------------------------------------ 提炼
def _build_reports_text(reports: list[dict]) -> str:
    lines = []
    for r in reports[:MAX_REPORTS_PER_PROMPT]:
        summary = " ".join(str(r.get("summary") or "").split())
        lines.append(f"- {r.get('date')}｜{summary[:_SUMMARY_MAX]}")
    return "\n".join(lines)


def _clean_tags(tags: list[str]) -> list[str]:
    out, seen = [], set()
    for t in tags or []:
        s = str(t).strip().strip("#")
        if not s or len(s) > 8 or s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= 6:
            break
    return out


def extract_group(topic: str, reports: list[dict], uid: str, domain: str) -> dict:
    """对一组同主题日报调用 LLM 提炼 0~1 张卡，返回 {status, card?, reason}。"""
    prompt = _PROMPT.format(uid=uid, topic=topic, reports=_build_reports_text(reports))
    res = llm_client.call_llm(prompt, response_schema=ReportCardDraft,
                              system=_SYSTEM, temperature=0.2, scene="report")
    if not res.get("available"):
        return {"status": "llm_unavailable", "reason": str(res.get("status") or "")}

    draft: ReportCardDraft = res["data"]
    if not draft.should_extract:
        return {"status": "skipped", "reason": draft.reason or "无可复用经验"}

    question = (draft.question or "").strip()
    solution = (draft.solution or "").strip()
    if not question or not (6 <= len(question) <= 40):
        return {"status": "rejected", "reason": f"question 不合规({len(question)})"}
    if not solution or len(solution) < 40 or "```" in solution:
        return {"status": "rejected", "reason": "solution 过短或含代码块"}
    if not any("\u4e00" <= ch <= "\u9fa5" for ch in question + solution):
        return {"status": "rejected", "reason": "缺少中文内容"}

    assessed = assess_key_points(draft.key_points[:6])
    points = assessed["clean_points"]
    if len(points) < 2 or len(points) > 6:
        reasons = ",".join(d["reason"] for d in assessed["defects"][:3]) or "empty"
        return {"status": "rejected", "reason": f"key_points 不合格:{reasons}"}

    rep = reports[-1]
    return {
        "status": "ok",
        "card": {
            "question": question,
            "solution": solution,
            "key_points": points,
            "applicable_scene": (draft.applicable_scene or "").strip(),
            "tags": _clean_tags(draft.tags),
            "topic": topic,
            "domain": domain,
            "user_id": uid,
            "report_id": rep.get("report_id"),
            "date": str(rep.get("date") or ""),
        },
        "reason": draft.reason or "",
    }


# ------------------------------------------------------------------ 写卡
_PERSONAL = storage.LIBRARY_PERSONAL
_SHARED = storage.LIBRARY_SHARED


def _existing_card(store: storage.KnowledgeStore, uid: str, question: str) -> Optional[str]:
    """幂等检查：同一贡献者下同题卡已存在则返回其 card_id。"""
    for lib in (_PERSONAL, _SHARED):
        row = store._card_conn(lib).execute(  # noqa: SLF001 同包内复用连接
            "SELECT card_id FROM cards WHERE contributor_id=? AND question=? LIMIT 1",
            (uid, question),
        ).fetchone()
        if row:
            return row[0]
    return None


def card_category(question: str, solution: str, domain: str) -> str:
    text = f"{question} {solution}"
    best = taxonomy.classify_by_keywords(text, domain) or \
        taxonomy.classify_by_keywords_best(text, domain)
    return best[0] if best else taxonomy.CATEGORY_OTHER


def write_card(store: storage.KnowledgeStore, card: dict) -> tuple[str, str]:
    """个人库 + 共享库双写，返回 (personal_id, shared_id)。"""
    category = card_category(card["question"], card["solution"], card["domain"])
    ids = []
    for lib, visibility in ((_PERSONAL, "personal"), (_SHARED, "public")):
        cid = store.add_card(
            question=card["question"],
            solution=card["solution"],
            key_points=card["key_points"],
            source_name="日报提炼",
            source_type=SOURCE_TYPE,
            contributor_id=card["user_id"],
            contributed_date=card["date"],
            origin_report_id=card["report_id"] or "",
            tags=card["tags"],
            quality_score=0.7,
            status="published",
            normalized_text=card["question"],
            library=lib,
            domain=card["domain"],
            category=category,
            category_method="keyword",
            classification="L1",
            authority_level="L3",
            confidence=0.5,
            posterior_mean=0.5,
            alpha=1.0,
            beta=1.0,
            visibility=visibility,
        )
        store.update_card_fields(
            cid,
            {
                "key_points_source": "llm",
                "key_points_model": llm_client.model_name(),
                "key_points_updated_at": time.time(),
            },
            library=lib,
        )
        ids.append(cid)
    return ids[0], ids[1]


# ------------------------------------------------------------- 项目经验卡（team）
_PROJECT_SOURCE_TYPE = "project_refined"
_TEAM = storage.LIBRARY_TEAM


def load_project_fragments(project_id: str, limit: int = 800) -> list[dict]:
    """取项目名下全部碎片（含成员贡献），按时间正序。"""
    fs = fragment_store.get_fragment_store()
    return fs.list_by_window(project_id=project_id, limit=limit)


def _project_cluster(project_id: str, topic: str) -> str:
    """项目卡去重簇：project_id + 主题（确定性，主题由碎片规则分类得到）。"""
    return _exact_hash(f"{project_id}:{topic}")[:8]


def _existing_project_card(store: storage.KnowledgeStore, project_id: str,
                           problem_cluster_id: str, question: str) -> Optional[str]:
    """幂等检查：同项目同簇卡已存在则返回 card_id（去重键 project_id + problem_cluster）。"""
    conn = store._card_conn(_TEAM)  # noqa: SLF001 同包内复用连接
    row = conn.execute(
        "SELECT card_id FROM cards WHERE project_id=? AND problem_cluster_id=? LIMIT 1",
        (project_id, problem_cluster_id),
    ).fetchone()
    if row:
        return row[0]
    row = conn.execute(
        "SELECT card_id FROM cards WHERE project_id=? AND question=? LIMIT 1",
        (project_id, question),
    ).fetchone()
    return row[0] if row else None


def extract_project_group(topic: str, frags: list[dict], project: dict) -> dict:
    """对一组同主题项目碎片调用 LLM 提炼 0~1 张项目经验卡。"""
    owner = project.get("owner_id") or ""
    domain = project.get("domain") or taxonomy.DEFAULT_DOMAIN
    prompt = _PROJECT_PROMPT.format(
        project=project.get("name") or project.get("project_id"),
        owner=owner, domain=domain, topic=topic,
        records=_build_reports_text(frags),
    )
    res = llm_client.call_llm(prompt, response_schema=ReportCardDraft,
                              system=_PROJECT_SYSTEM, temperature=0.2, scene="report")
    if not res.get("available"):
        return {"status": "llm_unavailable", "reason": str(res.get("status") or "")}

    draft: ReportCardDraft = res["data"]
    if not draft.should_extract:
        return {"status": "skipped", "reason": draft.reason or "无可复用经验"}

    question = (draft.question or "").strip()
    solution = (draft.solution or "").strip()
    if not question or not (6 <= len(question) <= 40):
        return {"status": "rejected", "reason": f"question 不合规({len(question)})"}
    if not solution or len(solution) < 40 or "```" in solution:
        return {"status": "rejected", "reason": "solution 过短或含代码块"}
    if not any("\u4e00" <= ch <= "\u9fa5" for ch in question + solution):
        return {"status": "rejected", "reason": "缺少中文内容"}

    assessed = assess_key_points(draft.key_points[:6])
    points = assessed["clean_points"]
    if len(points) < 2 or len(points) > 6:
        reasons = ",".join(d["reason"] for d in assessed["defects"][:3]) or "empty"
        return {"status": "rejected", "reason": f"key_points 不合格:{reasons}"}

    rep = frags[-1]
    return {
        "status": "ok",
        "card": {
            "question": question,
            "solution": solution,
            "key_points": points,
            "applicable_scene": (draft.applicable_scene or "").strip(),
            "tags": _clean_tags(draft.tags),
            "topic": topic,
            "domain": domain,
            "owner_id": owner,
            "project_id": project.get("project_id") or "",
            "project_name": project.get("name") or "",
            "problem_cluster_id": _project_cluster(
                project.get("project_id") or "", topic),
            "date": str(rep.get("date") or ""),
        },
        "reason": draft.reason or "",
    }


def write_project_card(store: storage.KnowledgeStore, card: dict) -> str:
    """项目经验卡写入团队库：library=team / visibility=team / contributor=负责人。"""
    category = card_category(card["question"], card["solution"], card["domain"])
    cid = store.add_card(
        question=card["question"],
        solution=card["solution"],
        key_points=card["key_points"],
        source_name=f"项目经验·{card['project_name']}",
        source_type=_PROJECT_SOURCE_TYPE,
        contributor_id=card["owner_id"],
        contributed_date=card["date"],
        tags=card["tags"],
        quality_score=0.7,
        status="published",
        normalized_text=card["question"],
        library=_TEAM,
        project_id=card["project_id"],
        problem_cluster_id=card["problem_cluster_id"],
        solution_cluster_id=card["problem_cluster_id"],
        domain=card["domain"],
        category=category,
        category_method="keyword",
        classification="L1",
        authority_level="L3",
        confidence=0.5,
        posterior_mean=0.5,
        alpha=1.0,
        beta=1.0,
        visibility="team",
    )
    store.update_card_fields(
        cid,
        {
            "key_points_source": "llm",
            "key_points_model": llm_client.model_name(),
            "key_points_updated_at": time.time(),
        },
        library=_TEAM,
    )
    return cid


def run_projects(project_ids: Optional[list[str]] = None, apply: bool = False,
                 top: int = 0, show: int = 10) -> dict:
    """为项目（默认全部）提炼团队项目经验卡。top>0 时每项目只取碎片最多的前 N 个主题。"""
    ps = project_store.get_project_store()
    if project_ids:
        projects = [ps.get(pid) for pid in project_ids]
    else:
        projects = ps.list_projects(limit=200)
    projects = [p for p in projects if p]
    if not projects:
        print("（无可用项目）")
        return {"status": "no_projects"}

    store = storage.get_store()
    stats = Counter()
    planned: list[dict] = []
    written = []
    backup = _backup_dbs() if apply else []

    for project in projects:
        pid = project["project_id"]
        frags = load_project_fragments(pid)
        if not frags:
            print(f"\n== {pid} {project.get('name')}：无碎片，跳过")
            continue
        groups = group_by_topic(frags)
        items = sorted(groups.items(), key=lambda kv: len(kv[1]), reverse=True)
        if top > 0:
            items = items[:top]
        print(f"\n== {pid} {project.get('name')}：{len(frags)} 条碎片 → "
              f"{len(items)} 个主题（提炼 {len(items)}）")
        for topic, group in items:
            stats["groups"] += 1
            result = extract_project_group(topic, group, project)
            status = result["status"]
            stats[status] += 1
            if status != "ok":
                print(f"  [{status}] {topic}：{result.get('reason', '')[:60]}")
                continue
            card = result["card"]
            exists = _existing_project_card(
                store, pid, card["problem_cluster_id"], card["question"])
            if exists:
                stats["duplicate"] += 1
                print(f"  [duplicate] {topic}：{card['question']}（{exists}）")
                continue
            planned.append(card)
            print(f"  [ok] {topic}（{len(group)} 条碎片，代表 {card['date']}）")
            if len(planned) <= show:
                _print_card(card)
            if apply:
                cid = write_project_card(store, card)
                written.append({"project_id": pid, "topic": topic,
                                "card_id": cid, "question": card["question"]})
                stats["written"] += 1

    summary = {
        "mode": "apply" if apply else "dry-run",
        "totals": {
            "projects": len(projects),
            "cards_planned": len(planned),
            "cards_written": len(written),
        },
        "stats": dict(stats),
        "backup": backup,
        "written": written,
    }
    print("\n" + "=" * 72)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def _backup_dbs() -> list[str]:
    suffix = time.strftime("%Y%m%d_%H%M%S")
    names = []
    for path in (storage.DB_PERSONAL, storage.DB_SHARED, storage.DB_TEAM):
        if Path(path).exists():
            dst = Path(path).with_name(f"{Path(path).name}.bak_report_{suffix}")
            shutil.copy2(path, dst)
            names.append(dst.name)
    return names


# ------------------------------------------------------------------ 主流程
def _print_card(card: dict) -> None:
    print(f"  标题：{card['question']}")
    print(f"  方案：{card['solution']}")
    print("  要点：")
    for p in card["key_points"]:
        print(f"    - {p}")
    print(f"  场景：{card['applicable_scene']}｜标签：{'、'.join(card['tags'])}")


def run(user_ids: Optional[list[str]] = None, report_ids: Optional[list[str]] = None,
        apply: bool = False, limit: int = 0, show: int = 10) -> dict:
    reports = load_reports(user_ids, report_ids)
    if not reports:
        print("（无可用日报）")
        return {"status": "no_reports"}

    by_user: dict[str, list[dict]] = {}
    for r in reports:
        by_user.setdefault(r["user_id"], []).append(r)

    store = storage.get_store()
    stats = Counter()
    planned: list[dict] = []
    written = []
    backup = _backup_dbs() if apply else []

    for uid, user_reports in sorted(by_user.items()):
        domain = employee_domain(uid)
        groups = group_by_topic(user_reports)
        print(f"\n== {uid}（{domain}）：{len(user_reports)} 份日报 → {len(groups)} 个主题")
        for topic, group in groups.items():
            stats["groups"] += 1
            result = extract_group(topic, group, uid, domain)
            status = result["status"]
            stats[status] += 1
            if status != "ok":
                print(f"  [{status}] {topic}：{result.get('reason', '')[:60]}")
                continue
            card = result["card"]
            exists = _existing_card(store, uid, card["question"])
            if exists:
                stats["duplicate"] += 1
                print(f"  [duplicate] {topic}：{card['question']}（{exists}）")
                continue
            planned.append(card)
            print(f"  [ok] {topic}（{len(group)} 份日报，代表 {card['report_id']}）")
            if len(planned) <= show:
                _print_card(card)

            if apply:
                personal_id, shared_id = write_card(store, card)
                daily_report_store.get_daily_report_store().add_derived(
                    card["report_id"], personal_id)
                written.append({"topic": topic, "personal": personal_id,
                                "shared": shared_id, "question": card["question"]})
                stats["written"] += 1

    summary = {
        "mode": "apply" if apply else "dry-run",
        "totals": {
            "reports": len(reports),
            "users": len(by_user),
            "cards_planned": len(planned),
            "cards_written": len(written),
        },
        "stats": dict(stats),
        "backup": backup,
        "written": written,
    }
    print("\n" + "=" * 72)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="日报/项目提炼经验卡（默认 dry-run）")
    ap.add_argument("--user", action="append", default=[], help="只处理指定员工，可重复")
    ap.add_argument("--report", action="append", default=[], help="只处理指定日报，可重复")
    ap.add_argument("--project", action="append", default=[], help="只处理指定项目，可重复")
    ap.add_argument("--project-top", type=int, default=0,
                    help="每个项目最多提炼多少个主题（0=全部）")
    ap.add_argument("--apply", action="store_true", help="写库（自动备份）")
    ap.add_argument("--show", type=int, default=10, help="预览多少张卡")
    args = ap.parse_args()
    if args.project:
        run_projects(project_ids=args.project, apply=args.apply,
                     top=args.project_top, show=args.show)
        return
    run(user_ids=args.user or None, report_ids=args.report or None,
        apply=args.apply, show=args.show)


if __name__ == "__main__":
    main()
