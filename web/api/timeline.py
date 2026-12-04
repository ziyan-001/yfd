# -*- coding: utf-8 -*-
"""我的回顾时间轴 + 个人流入库触发（断点 9 / 10）。

GET  /api/timeline                 碎片 / 日报 / personal 卡按天聚合
POST /api/fragments/{id}/extract   碎片一键提炼成卡（extractable_judge → review）—— 断点 9
POST /api/reports/{id}/confirm     确认日报发布（daily_report_store.confirm）—— 断点 10
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from models import EntryType, RawItem
from orchestrator import review as run_review
from web import deps

router = APIRouter()
_KNOW = Path(__file__).resolve().parent.parent.parent


class GenerateReportIn(BaseModel):
    date: str
    user_id: Optional[str] = None
    include_feishu: bool = True
    include_docs: Optional[bool] = None
    auto_extract: bool = False


class AutoSendIn(BaseModel):
    date: Optional[str] = None
    user_id: Optional[str] = None


class PeriodGenerateIn(BaseModel):
    period: str = "week"          # week / month
    anchor: Optional[str] = None  # 参考日期，默认今天；生成其上一个完整周期
    user_id: Optional[str] = None


def _day_of(ts) -> str:
    """epoch(float/int) 或 ISO 字符串 → YYYY-MM-DD；失败返回 ''。"""
    if ts is None:
        return ""
    if isinstance(ts, (int, float)):
        try:
            return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
        except Exception:
            return ""
    s = str(ts)
    return s[:10] if len(s) >= 10 else s


def _frag_title(f: dict) -> str:
    return (f.get("topic") or f.get("summary") or f.get("raw_content")
            or f.get("source") or "碎片")


def _card_day(card) -> tuple[str, float]:
    ts = getattr(card, "created_at", None)
    day = _day_of(ts)
    sort_ts = float(ts) if isinstance(ts, (int, float)) else 0.0
    return day, sort_ts


def _report_uid(user_id: Optional[str]) -> str:
    """日报类接口的统一归属校验：只允许操作本人日报。"""
    raw = (user_id or "").strip()
    caller = (deps.get_caller_id() or "").strip()
    if raw and caller and raw != caller:
        raise HTTPException(403, detail={"ok": False, "reason": "forbidden_user"})
    uid = raw or caller
    if not uid:
        raise HTTPException(400, detail={"ok": False, "reason": "caller_not_configured"})
    return uid


def _notify(user_id: str, type: str, title: str, body: str = "", payload=None) -> None:
    """站内消息写入（失败不阻断主流程）。"""
    try:
        from notification_store import notify
        notify(user_id, type, title, body, payload)
    except Exception:
        pass


@router.get("/api/timeline")
def api_timeline(days: int = 30):
    """按天聚合最近的碎片 / 日报 / personal 卡片。"""
    from fragment_store import get_fragment_store
    from daily_report_store import get_daily_report_store

    store = deps.get_store_dep()
    caller = deps.get_caller_id()

    buckets: dict[str, list] = {}
    stats = {"fragments": 0, "reports": 0, "cards": 0}

    # 碎片
    try:
        frags = get_fragment_store().list_fragments(limit=300)
    except Exception:
        frags = []
    for f in frags:
        if caller and f.get("user_id") not in (caller, "self"):
            continue  # personal 隔离；兼容本机采集写入的 self
        day = f.get("date") or _day_of(f.get("captured_epoch"))
        if not day:
            continue
        buckets.setdefault(day, []).append({
            "type": "fragment",
            "id": f.get("fragment_id"),
            "title": _frag_title(f)[:80],
            "summary": (f.get("summary") or "")[:120],
            # 初始内容：优先原文；mock/旧碎片无原文时用摘要兜底
            "raw_content": (f.get("raw_content") or f.get("summary") or "")[:1200],
            "ocr_text": (f.get("ocr_text") or "")[:1200],
            "source": f.get("source") or "",
            "source_type": f.get("source_type") or "",
            "note": ((f.get("meta") or {}).get("note") or "") if isinstance(f.get("meta"), dict) else "",
            "image_path": f.get("image_path") or "",
            "ts": f.get("captured_epoch") or 0,
            "status": f.get("status"),
            "clean_status": f.get("clean_status"),
            "derived": bool(f.get("derived_experience")),
            "classification": f.get("classification"),
        })
        stats["fragments"] += 1

    # 日报
    try:
        reports = get_daily_report_store().list_reports(limit=200)
    except Exception:
        reports = []
    # 推送引用有效性：批量查 card_locations，避免逐卡 get_card（200 份日报不放大成 N 次查询）
    all_refs: set[str] = set()
    for r in reports:
        all_refs.update(r.get("pushed_public_refs") or [])
    pushed_valid: set[str] = set()
    if all_refs:
        try:
            ph = ",".join("?" * len(all_refs))
            rows = store.meta.execute(
                f"SELECT card_id FROM card_locations WHERE card_id IN ({ph})",
                list(all_refs),
            ).fetchall()
            pushed_valid = {x[0] for x in rows}
        except Exception:
            pushed_valid = set()

    for r in reports:
        if caller and r.get("user_id") and r.get("user_id") != caller:
            continue  # 日报按 caller 隔离
        day = r.get("date") or _day_of(r.get("created_at"))
        if not day:
            continue
        refs = r.get("pushed_public_refs") or []
        valid_refs = [c for c in refs if c in pushed_valid]
        buckets.setdefault(day, []).append({
            "type": "report",
            "id": r.get("report_id"),
            "title": (r.get("summary") or "日报草稿")[:80],
            "ts": 0,
            "status": r.get("status"),
            "confirmed": bool(r.get("confirmed_at")),
            "pushed_count": len(valid_refs),
            "pushed_refs": valid_refs,
            "pushed_missing": len(refs) - len(valid_refs),
        })
        stats["reports"] += 1

    # personal 卡片
    try:
        cards = store.list_cards(library="personal", limit=300)
    except Exception:
        cards = []
    max_rank = deps.class_rank(deps.get_user_max_classification())
    for c in cards:
        if caller and getattr(c, "contributor_id", None) and c.contributor_id != caller:
            continue  # personal 卡按 contributor 隔离
        if deps.class_rank(getattr(c, "classification", None)) > max_rank:
            continue  # 密级裁剪与 /api/search 一致
        day, sort_ts = _card_day(c)
        if not day:
            continue
        q = (getattr(c, "question", "") or "").strip() or c.card_id
        buckets.setdefault(day, []).append({
            "type": "card",
            "id": c.card_id,
            "title": q[:80],
            "ts": sort_ts,
            "classification": getattr(c, "classification", None),
            "confidence": getattr(c, "posterior_mean", None) or getattr(c, "confidence", None),
        })
        stats["cards"] += 1

    # 组装：按天倒序，每天内按 ts 倒序
    day_list = []
    for day in sorted(buckets.keys(), reverse=True)[:days]:
        items = sorted(buckets[day], key=lambda x: x.get("ts") or 0, reverse=True)
        day_list.append({"date": day, "count": len(items), "items": items})

    return {"days": day_list, "stats": stats}


@router.get("/api/reports/unreported")
def api_unreported_dates(user_id: Optional[str] = None, limit: int = 60):
    """有碎片但还没有日报的日期（用于「未汇总提示」）。"""
    from web.report_service import unreported_dates

    uid = _report_uid(user_id)
    items = unreported_dates(uid, limit=limit)
    return {"ok": True, "items": items, "count": len(items)}


@router.post("/api/reports/generate")
def api_generate_report(body: GenerateReportIn):
    """按日期主动聚合碎片生成日报草稿（幂等；已存在则刷新正文）。"""
    from notification_store import notify
    from web.report_service import generate_report

    uid = _report_uid(body.user_id)
    date = (body.date or "").strip()
    if len(date) != 10:
        raise HTTPException(400, detail={"ok": False, "reason": "bad_date"})
    result = generate_report(uid, date, include_feishu=body.include_feishu,
                             include_docs=body.include_docs,
                             auto_extract=body.auto_extract)
    if not result.get("ok"):
        return {**result, "status": "empty"}
    todo_count = result.get("todo_count", 0)
    pushed = result.get("pushed_count", 0)
    extra = f"，已自动推送 {pushed} 条相关经验" if pushed else ""
    notify(
        uid, "report", "日报已生成",
        f"{date} · {result.get('fragment_count', 0)} 条碎片 · {todo_count} 条待办"
        f"（含飞书待办 {((result.get('feishu') or {}).get('todo_count', 0))} 条）{extra}",
        {"kind": "report", "report_id": result.get("report_id"), "date": date},
    )
    return {**result, "status": "ok"}


@router.get("/api/reports/auto-status")
def api_report_auto_status(user_id: Optional[str] = None):
    """飞书日报定时发送状态（供工作台/设置展示）。"""
    from web.report_scheduler import status

    return {"ok": True, **status((user_id or deps.get_caller_id() or "").strip())}


@router.post("/api/reports/period/generate")
def api_generate_period(body: PeriodGenerateIn):
    """手动生成上一个完整周期的周报 / 月报（幂等，同周期刷新正文）。"""
    from notification_store import notify
    from web.report_service import generate_period_report

    period_type = {"week": "weekly", "month": "monthly"}.get((body.period or "").lower())
    if not period_type:
        raise HTTPException(400, detail={"ok": False, "reason": "bad_period"})
    uid = _report_uid(body.user_id)
    result = generate_period_report(uid, period_type, anchor=body.anchor)
    if not result.get("ok"):
        return {**result, "status": "empty"}
    label = "周报" if period_type == "weekly" else "月报"
    notify(uid, "report", f"{label}已生成",
           f"{result.get('start')} ~ {result.get('end')} · "
           f"{result.get('fragment_count', 0)} 条碎片，"
           f"推荐 {result.get('pushed_count', 0)} 条相关经验",
           {"kind": "report", "report_id": result.get("report_id"),
            "period": period_type})
    return {**result, "status": "ok"}


@router.get("/api/reports/period")
def api_list_period_reports(report_type: str = "weekly",
                            limit: int = 20,
                            user_id: Optional[str] = None):
    """列出已生成的周报 / 月报（按周期末日期倒序）。"""
    from daily_report_store import get_daily_report_store

    if report_type not in ("weekly", "monthly"):
        raise HTTPException(400, detail={"ok": False, "reason": "bad_report_type"})
    uid = _report_uid(user_id)
    rows = get_daily_report_store().list_by_window(
        uid, report_type=report_type, limit=max(1, min(int(limit), 100)))
    rows.sort(key=lambda r: r.get("date") or "", reverse=True)
    items = []
    for r in rows:
        summary = str(r.get("summary") or "")
        digest = ""
        for line in summary.splitlines():
            if "周期概览" in line:
                digest = line.replace(">", "").strip()
                break
        end = r.get("date") or ""
        start = ""
        try:
            from datetime import date as _date, timedelta

            d = _date.fromisoformat(end[:10])
            start = (d - timedelta(days=6)).isoformat() if report_type == "weekly" \
                else d.replace(day=1).isoformat()
        except ValueError:
            pass
        items.append({
            "report_id": r.get("report_id"),
            "report_type": r.get("report_type") or report_type,
            "start": start,
            "end": end,
            "date": end,
            "status": r.get("status") or "draft",
            "fragment_count": len(r.get("fragments") or []),
            "pushed_count": len(r.get("pushed_public_refs") or []),
            "derived_count": len(r.get("derived_experiences") or []),
            "digest": digest,
            "created_at": r.get("created_at") or "",
            "confirmed_at": r.get("confirmed_at") or "",
        })
    return {"ok": True, "type": report_type, "items": items, "count": len(items)}


@router.post("/api/reports/auto-send")
def api_report_auto_send(body: Optional[AutoSendIn] = None):
    """立即生成当日日报并发送飞书（工作台「立即发送」按钮）。"""
    from web.report_scheduler import run_now

    uid = _report_uid(body.user_id if body else None)
    date = ((body.date if body else None) or "").strip() or time.strftime("%Y-%m-%d")
    return run_now(uid, date)


@router.post("/api/fragments/{frag_id}/extract")
def api_extract_fragment(frag_id: str):
    """碎片一键提炼：先 extractable_judge 判定，可提炼则走 review 落库（断点 9）。"""
    from web.fragment_service import extract_fragment

    res = extract_fragment(frag_id)
    if not res.get("ok"):
        if res.get("reason") == "fragment_not_found":
            raise HTTPException(404, detail={"ok": False, "reason": "fragment_not_found"})
        raise HTTPException(400, detail={"ok": False, "reason": res.get("reason")})
    return res


@router.get("/api/reports/{report_id}")
def api_report_detail(report_id: str):
    """日报详情（时间轴点击卡片的抽屉数据源，按 caller 隔离）。"""
    from daily_report_store import get_daily_report_store

    report = get_daily_report_store().get(report_id)
    if report is None:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    caller = deps.get_caller_id()
    if caller and report.get("user_id") and report.get("user_id") != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    # 关联产出只返回卡片标题，避免前端直接显示内部 card_id
    derived_cards = []
    for cid in (report.get("derived_experiences") or []):
        title = ""
        try:
            from storage import get_store

            card = get_store().get_card(cid)
            if card is not None:
                title = (getattr(card, "question", "") or getattr(card, "title", "") or "").strip()
        except Exception:
            title = ""
        derived_cards.append({"card_id": cid, "title": title})
    return {"ok": True, "report": report, "derived_cards": derived_cards}


@router.post("/api/reports/{report_id}/feishu")
def api_send_report_feishu(report_id: str):
    """把日报以 Markdown 发送到飞书（lark-cli 用户身份，默认发给自己）。"""
    from daily_report_store import get_daily_report_store
    from web.feishu_service import send_report

    r = get_daily_report_store().get(report_id)
    if not r:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    caller = (deps.get_caller_id() or "").strip()
    if caller and r.get("user_id") and r["user_id"] != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})

    res = send_report(report_id)
    if not res.get("ok"):
        reason = res.get("reason")
        if reason == "lark_cli_missing":
            raise HTTPException(503, detail={"ok": False, "reason": reason,
                                             "message": "未检测到 lark-cli，请先安装并登录飞书 CLI"})
        if reason == "feishu_receiver_missing":
            raise HTTPException(400, detail={"ok": False, **res})
        raise HTTPException(502, detail={"ok": False, **res})
    _notify(deps.get_caller_id(), "report", "日报已发送到飞书",
            f"{r.get('date') or report_id} · {res.get('receiver_type')}",
            {"kind": "report", "report_id": report_id})
    return res


@router.delete("/api/reports/{report_id}")
def api_delete_report(report_id: str):
    """删除日报（仅本人日报可删）。"""
    from daily_report_store import get_daily_report_store

    store = get_daily_report_store()
    r = store.get(report_id)
    if not r:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    caller = (deps.get_caller_id() or "").strip()
    if caller and r.get("user_id") and r["user_id"] != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    store.delete(report_id)
    try:
        from todo_store import get_todo_store

        get_todo_store().delete_by_report(report_id)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "report_id": report_id}


@router.post("/api/reports/{report_id}/confirm")
def api_confirm_report(report_id: str):
    """确认日报发布（断点 10）→ 确认后自动推送相关经验（日报推送方案 §4.5）。"""
    from daily_report_store import get_daily_report_store
    from mcp_tools.push_experience import push_relevant_cards

    drs = get_daily_report_store()
    report = drs.get(report_id)
    if report is None:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    caller = deps.get_caller_id()
    if caller and report.get("user_id") and report.get("user_id") != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    drs.confirm(report_id)
    # 日报确认后，若引用了项目碎片，则触发对应项目资产包刷新（只生成草稿）
    try:
        from web.project_pack_service import mark_dirty_for_report

        mark_dirty_for_report(report_id, "report")
    except Exception:  # noqa: BLE001
        pass
    push = push_relevant_cards(
        report_id, store=deps.get_store_dep(),
        max_classification=deps.get_user_max_classification(),
    )
    call_uid = (caller or report.get("user_id") or "").strip()
    pushed = push.get("pushed") or []
    if pushed:
        body = "；".join((p.get("question") or p.get("card_id") or "")[:40] for p in pushed[:3])
        _notify(call_uid, "recommend", f"日报已确认，推荐 {len(pushed)} 条相关经验", body,
                {"kind": "report", "report_id": report_id,
                 "refs": [{"card_id": p.get("card_id"), "question": p.get("question"),
                           "confidence": p.get("confidence")} for p in pushed]})
    else:
        _notify(call_uid, "report", "日报已确认发布",
                report.get("date") or report_id,
                {"kind": "report", "report_id": report_id})
    return {"ok": True, "confirmed": True, "report_id": report_id,
            "pushed_count": push.get("count", 0),
            "pushed": pushed,
            "note": "L4 提炼由 daily-report-agent Skill 异步触发，不在 Web 进程内执行"}


@router.get("/api/reports/{report_id}/pushed")
def api_report_pushed(report_id: str):
    """取日报已推送的公开经验卡片详情（供前端「相关经验推荐」区渲染）。"""
    from daily_report_store import get_daily_report_store
    from mcp_tools.search import get_card_detail

    drs = get_daily_report_store()
    report = drs.get(report_id)
    if report is None:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    caller = deps.get_caller_id()
    if caller and report.get("user_id") and report.get("user_id") != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "report_not_found"})
    max_rank = deps.class_rank(deps.get_user_max_classification())
    items = []
    missing = []
    for cid in report.get("pushed_public_refs") or []:
        card = get_card_detail(cid, store=deps.get_store_dep())
        if card is None:
            missing.append(cid)  # 卡片不存在（如 mock 的 crawl:xxx）
            continue
        if deps.class_rank(card.get("classification")) > max_rank:
            missing.append(cid)  # 超密级：按不可见处理，不泄露内容
            continue
        items.append({
            "card_id": card["card_id"],
            "question": card.get("question"),
            "source_name": card.get("source_name"),
            "source_url": card.get("source_url"),
            "domain": card.get("domain"),
            "confidence": card.get("confidence"),
            "disputed": card.get("disputed"),
            "verify_count": card.get("verify_count"),
            "solved": card.get("solved"),
            "authority_level": card.get("authority_level"),
        })
    return {"ok": True, "report_id": report_id, "count": len(items),
            "items": items, "missing": missing}
