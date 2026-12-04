# -*- coding: utf-8 -*-
"""经验前置定时任务：每周摘要（周一 09:00 默认，可配置）。

与 gap_scheduler / report_scheduler 同构：单例守护线程，幂等 start/stop。
每周摘要对每个有画像的用户生成一次推荐，写站内通知（payload 带 card_id），
卡片曝光统一写 user_card_exposure(trigger_type=preplace_weekly) 防重复打扰。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_DIR = Path(__file__).resolve().parent.parent  # knowledge/
_FRAGMENTS_DB = Path(os.environ.get("FRAGMENT_DB_PATH", _DIR / "fragments.db"))
_interval = int(os.environ.get("PREPLACE_CHECK_INTERVAL_SEC", "1800") or 1800)

_stop = threading.Event()
_thread: threading.Thread | None = None
_last_digest_day = ""


def _active_users() -> list[str]:
    try:
        conn = sqlite3.connect(str(_FRAGMENTS_DB), timeout=5)
        rows = conn.execute(
            "SELECT user_id FROM user_profiles WHERE user_id<>''").fetchall()
        conn.close()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def _run_weekly_digest(now: datetime) -> None:
    global _last_digest_day
    try:
        from preplace_store import get_preplace_config

        cfg = get_preplace_config()
    except Exception:
        return
    if not (cfg.preplace_enable and cfg.preplace_weekly_digest):
        return
    if now.weekday() != int(cfg.preplace_weekly_weekday):
        return
    if now.hour != int(cfg.preplace_weekly_hour):
        return
    day = now.strftime("%Y-%m-%d")
    if _last_digest_day == day:
        return
    _last_digest_day = day

    from mcp_tools.preplace import weekly_digest
    from notification_store import notify

    sent = 0
    for uid in _active_users():
        try:
            items = weekly_digest(uid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("weekly digest failed for %s: %s", uid, exc)
            continue
        if not items:
            continue
        try:
            notify(uid, "preplace_weekly", "本周经验摘要",
                   f"为你汇总了 {len(items)} 条相关经验",
                   {"kind": "card", "card_id": items[0].get("card_id")})
            sent += 1
        except Exception:  # noqa: BLE001
            pass
    logger.info("preplace weekly digest done: %s users", sent)


def _loop() -> None:
    if _stop.wait(15):
        return
    while not _stop.is_set():
        _run_weekly_digest(datetime.now())
        if _stop.wait(max(60, _interval)):
            return


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="preplace-scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)
