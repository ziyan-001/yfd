# -*- coding: utf-8 -*-
"""日报定时自动发送到飞书 + 站内提醒。

启动时由 web.app lifespan 拉起一个 30 秒轮询的协程：
  - 读取设置中的开关与发送时间（默认 18:30）；
  - 到点后只为当前登录工号生成当天日报（含飞书聊天/文档待办）并发送飞书；
  - 写入站内消息（消息中心 + 页面轮询提醒），每天只自动发送一次（状态落盘）。
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

_STATE_PATH = Path(__file__).resolve().parent.parent / ".report_auto_state.json"
_task: asyncio.Task | None = None


def _load_state() -> dict:
    try:
        data = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(data: dict) -> None:
    try:
        _STATE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _update_state(patch: dict) -> None:
    st = _load_state()
    st.update(patch)
    _save_state(st)


def _settings() -> dict:
    try:
        from web import config_store

        return config_store.load_settings()
    except Exception:  # noqa: BLE001
        return {}


def _now() -> datetime:
    return datetime.now()


def run_now(user_id: str, date: str | None = None) -> dict:
    """立即生成当日日报并发送飞书（手动按钮与定时任务共用）。"""
    from notification_store import notify
    from web.feishu_service import send_report
    from web.report_service import generate_report

    date = date or _now().strftime("%Y-%m-%d")
    gen = generate_report(user_id, date, include_feishu=True, auto_extract=False)
    if not gen.get("ok"):
        message = gen.get("message") or "今日暂无可汇总内容"
        notify(user_id, "feishu", "日报未发送", f"{date} · {message}",
               {"kind": "report", "date": date})
        return {"ok": False, "date": date, "reason": gen.get("reason"),
                "message": message, "generate": gen}

    send = send_report(gen["report_id"])
    if send.get("ok"):
        pushed = gen.get("pushed_count", 0)
        notify(user_id, "feishu", "日报已自动发送到飞书",
               f"{date} · 待办 {gen.get('todo_count', 0)} 条"
               + (f" · 推荐 {pushed} 条相关经验" if pushed else ""),
               {"kind": "report", "report_id": gen["report_id"]})
    else:
        notify(user_id, "feishu", "日报自动发送失败",
               f"{date} · {send.get('reason') or '未知错误'}",
               {"kind": "report", "report_id": gen["report_id"]})
    return {"ok": bool(send.get("ok")), "date": date,
            "generate": gen, "send": send}


def status(user_id: str = "") -> dict:
    s = _settings()
    st = _load_state()
    today = _now().strftime("%Y-%m-%d")
    return {
        "enabled": bool(s.get("feishu_auto_send")),
        "send_time": s.get("feishu_send_time") or "18:30",
        "include_docs": bool(s.get("feishu_include_docs", True)),
        "today": today,
        "today_sent": st.get("last_date") == today and bool(st.get("last_ok")),
        "last_date": st.get("last_date") or "",
        "last_at": st.get("last_at") or "",
        "last_result": st.get("last_result") or "",
        "last_message": st.get("last_message") or "",
        "report_auto_push": bool(s.get("report_auto_push", True)),
        "weekly": {
            "enabled": bool(s.get("weekly_report_enabled", True)),
            "time": s.get("weekly_report_time") or "19:00",
            "last_period": st.get("weekly_last") or "",
            "last_at": st.get("weekly_at") or "",
        },
        "monthly": {
            "enabled": bool(s.get("monthly_report_enabled", True)),
            "time": s.get("monthly_report_time") or "19:00",
            "last_period": st.get("monthly_last") or "",
            "last_at": st.get("monthly_at") or "",
        },
        "user_id": user_id,
    }


async def _tick() -> None:
    from notification_store import notify

    s = _settings()
    uid = (s.get("caller_id") or "").strip()
    if not uid:
        return
    now = _now()
    today = now.strftime("%Y-%m-%d")
    hhmm = now.strftime("%H:%M")
    st = _load_state()

    # 1) 日报 + 飞书推送（原有逻辑）
    if (s.get("feishu_auto_send")
            and hhmm >= (s.get("feishu_send_time") or "18:30")
            and st.get("last_date") != today):
        res = await asyncio.to_thread(run_now, uid, today)
        send = res.get("send") or {}
        _update_state({
            "last_date": today,
            "last_at": now.isoformat(timespec="seconds"),
            "last_ok": bool(res.get("ok")),
            "last_result": "sent" if res.get("ok") else (res.get("reason") or "failed"),
            "last_message": send.get("detail") or res.get("message") or "",
        })
        st = _load_state()

    # 2) 周报：每次只生成「上一个完整自然周」
    if (s.get("weekly_report_enabled", True)
            and hhmm >= (s.get("weekly_report_time") or "19:00")):
        from web.report_service import generate_period_report, period_range

        _, end = period_range("weekly")
        if st.get("weekly_last") != end:
            res = await asyncio.to_thread(generate_period_report, uid, "weekly")
            if res.get("ok"):
                notify(uid, "report", "上周周报已自动生成",
                       f"{res.get('start')} ~ {res.get('end')} · "
                       f"{res.get('fragment_count', 0)} 条碎片，"
                       f"推荐 {res.get('pushed_count', 0)} 条相关经验",
                       {"kind": "report", "report_id": res.get("report_id"),
                        "period": "weekly"})
            _update_state({"weekly_last": end,
                           "weekly_at": now.isoformat(timespec="seconds"),
                           "weekly_ok": bool(res.get("ok"))})
            st = _load_state()

    # 3) 月报：每次只生成「上一个完整自然月」
    if (s.get("monthly_report_enabled", True)
            and hhmm >= (s.get("monthly_report_time") or "19:00")):
        from web.report_service import generate_period_report, period_range

        _, end = period_range("monthly")
        if st.get("monthly_last") != end:
            res = await asyncio.to_thread(generate_period_report, uid, "monthly")
            if res.get("ok"):
                notify(uid, "report", "上月月报已自动生成",
                       f"{res.get('start')} ~ {res.get('end')} · "
                       f"{res.get('fragment_count', 0)} 条碎片，"
                       f"推荐 {res.get('pushed_count', 0)} 条相关经验",
                       {"kind": "report", "report_id": res.get("report_id"),
                        "period": "monthly"})
            _update_state({"monthly_last": end,
                           "monthly_at": now.isoformat(timespec="seconds"),
                           "monthly_ok": bool(res.get("ok"))})
            st = _load_state()


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except Exception as e:  # noqa: BLE001
            print(f"[report_scheduler] {e}", file=sys.stderr)
        await asyncio.sleep(30)


def start() -> None:
    global _task
    if _task and not _task.done():
        return
    try:
        _task = asyncio.get_running_loop().create_task(_loop())
    except RuntimeError:
        _task = None


def stop() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None
