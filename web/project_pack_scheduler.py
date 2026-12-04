# -*- coding: utf-8 -*-
"""项目资产包自动触发调度器（30 秒轮询）。

- 事件去抖：写操作入队，超过 debounce 分钟后合并生成一份草稿；
- 每晚签名检查：项目知识源变化只把已发布包标记为 stale 并通知负责人；
- 每周兜底：周一为仍未生成或待刷新的项目补草稿；
- 自动生成永不自动发布，发布始终由负责人确认。
"""
from __future__ import annotations

import asyncio
import sys

_task: "asyncio.Task | None" = None


def _log(msg: str) -> None:
    print(f"[project_pack_scheduler] {msg}", file=sys.stderr)


async def _loop() -> None:
    from web import project_pack_service as svc

    while True:
        try:
            await asyncio.to_thread(svc.auto_tick)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _log(f"tick 失败：{e}")
        await asyncio.sleep(30)


def start() -> None:
    global _task
    if _task and not _task.done():
        return
    try:
        loop = asyncio.get_running_loop()
        _task = loop.create_task(_loop())
    except RuntimeError:
        _log("无可用事件循环，跳过资产包调度器启动")


def stop() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
    _task = None


async def run_once() -> dict:
    from web import project_pack_service as svc

    return await asyncio.to_thread(svc.auto_tick)


def status() -> dict:
    from web import project_pack_service as svc

    return {"ok": True, "running": bool(_task and not _task.done()), **svc.scheduler_status()}
