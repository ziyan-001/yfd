# -*- coding: utf-8 -*-
"""缺口闭环定时任务：准实时聚类 + 夜间清理。

- 每 GAP_CLUSTER_INTERVAL_SEC（默认 600 秒）跑一次 cluster_and_promote；
- 每天本地 03:00 跑一次 cleanup（超时缺口 dismiss / 邀请轮转）；
- 启动 10 秒后先跑一次，便于服务重启后立即消费积压事件。

与 report_scheduler / project_pack_scheduler 同构：单例守护线程，幂等 start/stop。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

_interval = int(os.environ.get("GAP_CLUSTER_INTERVAL_SEC", "600") or 600)
_stop = threading.Event()
_thread: threading.Thread | None = None
_last_cleanup_day = ""


def _run_cluster() -> None:
    try:
        from gap_service import cluster_and_promote

        cluster_and_promote()
    except Exception as exc:  # noqa: BLE001
        logger.warning("gap cluster failed: %s", exc)


def _maybe_cleanup(now: datetime) -> None:
    global _last_cleanup_day
    day = now.strftime("%Y-%m-%d")
    if now.hour != 3 or _last_cleanup_day == day:
        return
    try:
        from gap_service import cleanup

        res = cleanup()
        _last_cleanup_day = day
        logger.info("gap cleanup done: %s", res)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gap cleanup failed: %s", exc)


def _loop() -> None:
    if _stop.wait(10):
        return
    while not _stop.is_set():
        _run_cluster()
        _maybe_cleanup(datetime.now())
        if _stop.wait(max(30, _interval)):
            return


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="gap-scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)
