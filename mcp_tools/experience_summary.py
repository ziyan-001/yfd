# -*- coding: utf-8 -*-
"""经历总结 Agent 的 LLM 总结类工具（纯函数层，全部可降级）。

P1 差异化：
  - evidence_grounded_summary：证据可溯源总结（LLM 结构化输出，每条论断绑 capture/fragment id；
    LLM 不可用或无 evidence 时降级为确定性拼接，绝不编造来源）
  - quality_aware_summary / experience_trust_report：质量感知总结（反馈闭环全 0 时降级标注「待验证」）

P2：
  - summary_with_redaction：密级感知汇总（对总结文本做 PII 正则脱敏）

分层：PromptTemplate(文本) → LLMClient(调用) → 本模块纯函数编排。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
sys.path.insert(0, str(_KNOWLEDGE_DIR / "mcp_tools"))

import llm_client  # noqa: E402
import fragment_store  # noqa: E402
import experience_search  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402


# ------------------------------------------------------- Pydantic 输出契约
class EvidenceClaim(BaseModel):
    claim: str
    fragment_ids: list[str] = Field(default_factory=list)
    capture_ids: list[str] = Field(default_factory=list)
    confidence: float = 1.0  # 0~1


class EvidenceSummary(BaseModel):
    summary: str
    claims: list[EvidenceClaim] = Field(default_factory=list)
    unverified: list[str] = Field(default_factory=list)  # 无证据/引用越界的论断


# ------------------------------------------------------- 辅助
def _collect_fragments(fragment_ids: Optional[list[str]] = None,
                       query: str = "", k: int = 15,
                       user_id: Optional[str] = None,
                       project_id: Optional[str] = None,
                       date_from: Optional[str] = None,
                       date_to: Optional[str] = None) -> list[dict]:
    """统一取碎片：给了 ids 就按 ids；否则 experience_search 召回。"""
    fs = fragment_store.get_fragment_store()
    if fragment_ids:
        return fs.list_by_ids(fragment_ids)
    res = experience_search.experience_search(
        query=query, k=k, user_id=user_id, project_id=project_id,
        date_from=date_from, date_to=date_to,
    )
    ids = [r["fragment_id"] for r in res["results"]]
    return fs.list_by_ids(ids)


def _evidence_map(frags: list[dict]) -> tuple[dict[str, list[str]], set[str], set[str]]:
    """返回 (fragment_id -> [capture_ids], 全部 capture_id 集合, 全部 fragment_id 集合)。"""
    ev_map: dict[str, list[str]] = {}
    all_caps: set[str] = set()
    all_fids: set[str] = set()
    for f in frags:
        fid = f.get("fragment_id")
        if not fid:
            continue
        all_fids.add(fid)
        cap_ids: list[str] = []
        if f.get("capture_id"):
            cap_ids.append(f["capture_id"])
            all_caps.add(f["capture_id"])
        ev = f.get("evidence")
        if isinstance(ev, dict):
            for _claim, cids in ev.items():
                if isinstance(cids, list):
                    for c in cids:
                        if c not in cap_ids:
                            cap_ids.append(c)
                        all_caps.add(c)
        ev_map[fid] = cap_ids
    return ev_map, all_caps, all_fids


def _card_quality(card_id: Optional[str]) -> Optional[dict]:
    """查 A 类卡质量信号（confidence/solved/verify_count/disputed）。找不到/异常返回 None。"""
    if not card_id:
        return None
    try:
        import feedback
        return feedback.get_card_quality(card_id)
    except Exception:
        return None


def _frag_card_tier(frag: dict) -> str:
    """碎片关联 A 类卡的验证分层：verified / disputed / pending / none。"""
    q = _card_quality(frag.get("derived_experience"))
    if q is None:
        return "none"
    if q.get("disputed"):
        return "disputed"
    if (q.get("verify_count") or 0) > 0 and (q.get("solved") or 0) > 0:
        return "verified"
    return "pending"


def _feedback_stats(user_id: Optional[str] = None) -> dict:
    """取真实反馈统计（quality_events）。异常时降级为空。"""
    try:
        import feedback
        return feedback.feedback_stats(user_id=user_id)
    except Exception:
        return {"total": 0, "by_type": {}, "recent": []}


def _project_name_map() -> dict[str, str]:
    """project_id → name 映射（供 L3+ 脱敏项目名用）。"""
    try:
        import project_store
        return {p["project_id"]: p["name"] for p in project_store.get_project_store().list_projects() or []}
    except Exception:
        return {}


def _fallback_summary(frags: list[dict], ev_map: dict[str, list[str]]) -> dict:
    """LLM 不可用时的确定性降级：拼接碎片，标注证据来源。绝不编造。"""
    claims = []
    unverified = []
    lines = [f"以下为 {len(frags)} 条经历碎片的原始拼接（LLM 不可用，未生成归纳总结）：", ""]
    for f in frags:
        fid = f.get("fragment_id")
        date = f.get("date") or "?"
        topic = f.get("topic") or "（无主题）"
        text = f.get("derived_experience") or f.get("summary") or ""
        caps = ev_map.get(fid, [])
        claim_text = f"[{date}] {topic}：{text[:100]}"
        lines.append(f"- {claim_text}")
        entry = {"claim": claim_text, "fragment_ids": [fid] if fid else [],
                 "capture_ids": caps, "confidence": 0.5}
        if caps:
            claims.append(entry)
            lines.append(f"  _evidence: {', '.join(caps[:3])}_")
        else:
            unverified.append(claim_text)
            lines.append(f"  _（无 evidence，待 L2 抽取）_")
    return {
        "summary": "\n".join(lines),
        "claims": claims,
        "unverified": unverified,
        "degraded": True,
        "llm_available": False,
    }


# ============================================================= P1
def evidence_grounded_summary(
    query: str = "",
    fragment_ids: Optional[list[str]] = None,
    k: int = 15,
    user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> dict:
    """证据可溯源总结：召回碎片 → LLM 结构化归纳 → 校验引用不越界（防幻觉）→ 降级兜底。

    输出 {summary, claims:[{claim,fragment_ids,capture_ids,confidence}],
          unverified, degraded, llm_available, fragment_count}。
    """
    frags = _collect_fragments(fragment_ids, query, k, user_id, project_id, date_from, date_to)
    ev_map, all_caps, all_fids = _evidence_map(frags)
    if not frags:
        return {"summary": "（无碎片）", "claims": [], "unverified": [],
                "degraded": False, "llm_available": False, "fragment_count": 0}

    # 构造 prompt：只给 LLM 碎片文本 + 已知 id 集合，要求引用不得超出
    snippet_lines = []
    for f in frags:
        fid = f.get("fragment_id")
        caps = ev_map.get(fid, [])
        text = f.get("derived_experience") or f.get("summary") or f.get("topic") or ""
        snippet_lines.append(
            f"- fragment_id={fid} | capture_ids={caps} | [{f.get('date')}] "
            f"{f.get('topic') or ''}: {text[:150]}"
        )
    snippet = "\n".join(snippet_lines)
    prompt = (
        "你是个人经历总结助手。请基于以下碎片生成中文总结。\n"
        "规则：\n"
        "1. summary 为 2-4 句整体概述。\n"
        "2. claims 为关键论断列表，每条必须引用上述碎片中真实存在的 fragment_id "
        "（可多个）和 capture_id（若该碎片有）。严禁编造不存在的 id。\n"
        "3. confidence 为你对该论断的把握 0~1。\n"
        "4. 无法找到证据支撑的内容放入 unverified。\n\n"
        f"可用 fragment_id 集合：{sorted(all_fids)}\n"
        f"可用 capture_id 集合：{sorted(all_caps)}\n\n"
        f"碎片：\n{snippet}"
    )

    parsed = llm_client.call_structured(prompt, EvidenceSummary,
                                         system="你只输出 JSON，严格遵守引用规则。",
                                         scene="experience")
    if parsed is None:
        fb = _fallback_summary(frags, ev_map)
        fb["fragment_count"] = len(frags)
        return fb

    # 幻觉校验：LLM 引用的 id 必须在已知集合里，越界的移入 unverified
    valid_claims = []
    unverified = list(parsed.unverified or [])
    for c in parsed.claims or []:
        bad_fids = [x for x in (c.fragment_ids or []) if x not in all_fids]
        bad_caps = [x for x in (c.capture_ids or []) if x not in all_caps]
        if bad_fids or bad_caps:
            unverified.append(f"{c.claim}（引用越界：fragment={bad_fids}, capture={bad_caps}）")
            continue
        valid_claims.append({
            "claim": c.claim,
            "fragment_ids": list(c.fragment_ids or []),
            "capture_ids": list(c.capture_ids or []),
            "confidence": float(c.confidence or 1.0),
        })
    return {
        "summary": parsed.summary or "",
        "claims": valid_claims,
        "unverified": unverified,
        "degraded": False,
        "llm_available": True,
        "fragment_count": len(frags),
    }


def quality_aware_summary(
    query: str = "", fragment_ids: Optional[list[str]] = None,
    k: int = 15, user_id: Optional[str] = None, **kw
) -> dict:
    """质量感知总结：先 evidence_grounded_summary，再叠加碎片质量分 + 关联 A 类卡验证分层 + 真实反馈统计。

    A 类卡分层：verified（已验证有用）/ disputed（有争议）/ pending（待验证）/ none（未提炼）。
    反馈统计来自 quality_events（submit_feedback 写入即反映），全 0 时降级标注但不阻断。
    """
    base = evidence_grounded_summary(query=query, fragment_ids=fragment_ids, k=k, user_id=user_id, **kw)
    fs = fragment_store.get_fragment_store()
    fids = [c["fragment_ids"] for c in base.get("claims", [])]
    flat = list(dict.fromkeys(x for sub in fids for x in sub))  # 去重：多 claim 可引同一碎片
    frags = fs.list_by_ids(flat) if flat else []
    # 碎片侧质量分
    scored = [f for f in frags if f.get("quality_score") is not None]
    # A 类卡验证分层
    tiers = {"verified": 0, "disputed": 0, "pending": 0, "none": 0}
    card_samples = []
    for f in frags:
        tier = _frag_card_tier(f)
        tiers[tier] += 1
        cid = f.get("derived_experience")
        if cid and len(card_samples) < 5:
            q = _card_quality(cid)
            if q:
                card_samples.append({"card_id": cid, "tier": tier,
                                     "confidence": q["confidence"],
                                     "verify_count": q["verify_count"]})
    # 真实反馈统计
    fb = _feedback_stats(user_id=user_id)
    fb_total = fb.get("total", 0)
    note = ""
    if fb_total == 0:
        note = "暂无反馈事件，A 类卡验证状态以 mock 种子分层为准；提交 submit_feedback 后实时反映。"
    base["quality"] = {
        "scored_fragments": len(scored),
        "avg_quality": round(sum(f["quality_score"] for f in scored) / len(scored), 3) if scored else None,
        "a_card_tiers": tiers,
        "a_card_samples": card_samples,
        "feedback_total": fb_total,
        "feedback_by_type": fb.get("by_type", {}),
        "note": note,
    }
    return base


def experience_trust_report(user_id: Optional[str] = None, limit: int = 200) -> dict:
    """经历信任报告：统计证据覆盖、敏感占比、B→A 提炼卡验证分层、真实反馈事件。"""
    fs = fragment_store.get_fragment_store()
    frags = fs.list_by_window(user_id=user_id, limit=limit) if user_id else fs.list_fragments(status=None, clean_status=None, limit=limit)
    n = len(frags)
    if n == 0:
        return {"total": 0, "markdown": "（无数据）"}
    with_ev = sum(1 for f in frags if _evidence_map([f])[0].get(f["fragment_id"]))
    sensitive = sum(1 for f in frags if f.get("contains_sensitive"))
    scored = [f for f in frags if f.get("quality_score") is not None]
    # B→A 提炼卡验证分层
    linked = sum(1 for f in frags if f.get("derived_experience"))
    tiers = {"verified": 0, "disputed": 0, "pending": 0, "none": 0}
    for f in frags:
        tiers[_frag_card_tier(f)] += 1
    # 真实反馈统计
    fb = _feedback_stats(user_id=user_id)
    fb_total = fb.get("total", 0)
    fb_by_type = fb.get("by_type", {})
    lines = [
        f"# 经历信任报告", "",
        f"- 样本碎片：{n}" + (f"（用户 {user_id}）" if user_id else ""),
        f"- 有 evidence 覆盖：{with_ev}（{with_ev / n:.0%}）",
        f"- 含敏感标记：{sensitive}（{sensitive / n:.0%}）",
        f"- 有质量评分：{len(scored)}",
        f"- B→A 提炼 A 类卡：{linked} 张（已验证 {tiers['verified']} / 有争议 {tiers['disputed']} / 待验证 {tiers['pending']} / 未提炼 {tiers['none']}）",
        f"- 反馈事件：{fb_total}（{fb_by_type or '暂无'}）",
        "",
        "> 信任评分 = 证据覆盖率与 A 类卡置信度融合；反馈事件由 submit_feedback 写入，实时反映。",
    ]
    return {"total": n, "with_evidence": with_ev, "sensitive": sensitive,
            "scored": len(scored), "a_card_linked": linked, "a_card_tiers": tiers,
            "feedback_total": fb_total, "feedback_by_type": fb_by_type,
            "markdown": "\n".join(lines)}


# ============================================================= P2
# 长模式优先（身份证/银行卡先替换，避免被手机号子串误匹配）；数字边界防子串
_PII_PATTERNS = [
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "身份证"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "银行卡"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "手机号"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "邮箱"),
]


_CLS_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}


def summary_with_redaction(
    query: str = "", fragment_ids: Optional[list[str]] = None,
    k: int = 15, user_id: Optional[str] = None, **kw
) -> dict:
    """密级感知汇总：按碎片最高密级分级脱敏，返回脱敏前后 + 替换清单。

    所有密级：PII 正则脱敏（身份证/银行卡/手机号/邮箱）。
    L3 及以上：额外脱敏项目名（项目代号不外泄）。
    """
    base = evidence_grounded_summary(query=query, fragment_ids=fragment_ids, k=k, user_id=user_id, **kw)
    text = base.get("summary", "")
    # 取涉及碎片的最高密级（从 claims 的 fragment_ids 反查，避免重复 search）
    fids = [x for c in base.get("claims", []) for x in c.get("fragment_ids", [])]
    frags = fragment_store.get_fragment_store().list_by_ids(fids) if fids else []
    classes = [f.get("classification") or "L1" for f in frags] or ["L1"]
    max_cls = max(classes, key=lambda c: _CLS_ORDER.get(c, 1))

    masked = text
    replacements = []
    # 1) PII 脱敏（全密级）
    for pat, label in _PII_PATTERNS:
        def _repl(m, _label=label):
            replacements.append({"category": _label, "original": m.group(0)})
            return "[REDACTED]"
        masked = pat.sub(_repl, masked)
    # 2) L3+：项目名脱敏
    if _CLS_ORDER.get(max_cls, 1) >= 3:
        for pname in _project_name_map().values():
            if pname and pname in masked:
                masked = masked.replace(pname, "[项目名]")
                replacements.append({"category": "项目名", "original": pname})
    base["redacted"] = {
        "original": text, "masked": masked,
        "replacements": replacements, "redacted_count": len(replacements),
        "classification_used": max_cls,
    }
    base["summary"] = masked  # 对外输出脱敏版
    return base
