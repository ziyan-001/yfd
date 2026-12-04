# -*- coding: utf-8 -*-
"""capture-mcp：本地触发性采集 MCP 服务（《采集处理与日报生产Agent方案》§6.1）。

启动：
  python server.py            # stdio 传输（供 Trae / MCP 客户端接入）
  python server.py --http     # streamable-http 调试，默认 http://127.0.0.1:8766/mcp

启动后自动注册全局热键（默认 Ctrl+Alt+K 截图、Ctrl+Alt+C 采集选中文字），
可通过 set_hotkey 改键；截图/复制完成后弹本地多选项浮窗，点击即落盘到 capture_queue。
审核脱敏（guardrail/rule_mask）与归一化（normalize_content）不在这里，由 capture-ingest
skill 消费队列后调用 knowledge-review MCP 完成——本服务只负责采集 + 交互 + 队列。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

# 确保 knowledge 根目录在 sys.path（复用 ocr_service / mcp_tools）
_KNOWLEDGE_DIR = str(Path(__file__).resolve().parent.parent)
if _KNOWLEDGE_DIR not in sys.path:
    sys.path.insert(0, _KNOWLEDGE_DIR)

from mcp.server.fastmcp import FastMCP

# 用绝对导入，确保本文件既能 `python -m capture.server` 也能
# `python <绝对路径>/capture/server.py` 从任意 cwd 启动（Trae mcp.json 不支持 cwd 字段）。
from capture import screen
from capture.interact import clipboard_monitor, hotkey_manager, notify as _notify
from capture.models import Capture, CaptureStatus, UserIntent
from capture.store import get_store

mcp = FastMCP("capture", host="127.0.0.1", port=8766, streamable_http_path="/mcp")


def _dump(cap: Optional[Capture]) -> Optional[dict]:
    return cap.model_dump(mode="json") if cap is not None else None


# ===========================================================================
# 采集触发
# ===========================================================================
@mcp.tool()
def screenshot_and_capture(region: Optional[list[int]] = None,
                           show_intent: bool = True) -> Optional[dict]:
    """触发一次截图采集（微信式：全屏冻结 + 框选 + 悬浮工具条）。

    Params:
      region: 可选初始截图区域 [left, top, right, bottom]（屏幕坐标）；为 None 时全屏框选。
      show_intent: True（本机热键）按工具条所选去向立即落库/提炼；
               False（Web）只记录去向，由 Web 代理落库。
    Returns:
      Capture dict（含 capture_id / ocr_text / image_path / contains_sensitive / raw_meta.destination）；
      用户取消选区或来源被黑名单忽略时返回 None。
    Errors:
      截图失败时返回带 error 字段的 Capture（不抛异常）。
    """
    return _dump(screen.do_screenshot(region, show_intent=show_intent))


@mcp.tool()
def capture_selected_text(show_intent: bool = True) -> Optional[dict]:
    """采集当前选中的文字：模拟 Ctrl+C → 读剪贴板 → 选择去向（提为经验/碎片库/忽略）。

    Params:
      show_intent: True（本机热键）按所选去向立即落库/提炼；False（Web）只记录去向。
    Returns:
      Capture dict；未检测到新复制内容（无选中）时返回 None。
    """
    return _dump(screen.do_capture_selection(show_intent=show_intent))


@mcp.tool()
def clipboard_peek() -> Optional[dict]:
    """手动检查一次剪贴板，若自上次 peek 后有新内容则采集并入队。

    Returns:
      Capture dict；无新内容时返回 None。
    """
    return _dump(screen.do_clipboard_peek())


# ===========================================================================
# 队列查询与确认（消费端 capture-ingest 用）
# ===========================================================================
@mcp.tool()
def list_captures(
    status: Optional[str] = None,
    source_type: Optional[str] = None,
    intent: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """查询 Capture 队列，按 captured_at 倒序。

    Params:
      status: 过滤状态 raw / processed / discarded。
      source_type: 过滤来源 clipboard_text / clipboard_image / manual 等。
      intent: 过滤用户意图 add_kb / add_todo / relate / save_image / discard / none。
      date_from / date_to: ISO 时间字符串（含日期即可，如 2026-01-01）。
      limit / offset: 分页。
    Returns:
      Capture dict 列表。
    """
    store = get_store()
    caps = store.list_captures(
        status=status, source_type=source_type, intent=intent,
        date_from=date_from, date_to=date_to, limit=limit, offset=offset,
    )
    return [c.model_dump(mode="json") for c in caps]


@mcp.tool()
def get_capture(capture_id: str) -> Optional[dict]:
    """按 capture_id 取单条 Capture。"""
    return _dump(get_store().get_capture(capture_id))


@mcp.tool()
def confirm_capture(
    capture_id: str,
    intent: str,
    topic: Optional[str] = None,
    experience_type: Optional[str] = None,
) -> Optional[dict]:
    """确认一条 Capture 的去向（消费端或浮窗写回）。

    Params:
      capture_id: 目标 Capture。
      intent: add_kb / add_todo / relate / save_image / discard。
      topic: 可选主题标签。
      experience_type: 可选 decision / pitfall / result / reflection。
    Returns:
      更新后的 Capture dict；不存在返回 None。
    Note:
      discard → status=discarded；save_image → status=processed（归档不进管道）；
      其余保持 raw，等待 capture-ingest 消费。
    """
    return _dump(get_store().confirm_capture(capture_id, intent, topic=topic, experience_type=experience_type))


@mcp.tool()
def discard_capture(capture_id: str, reason: str = "") -> Optional[dict]:
    """丢弃一条 Capture（等价 confirm_capture(intent=discard)）。"""
    return _dump(get_store().confirm_capture(capture_id, UserIntent.DISCARD))


@mcp.tool()
def delete_capture(capture_id: str) -> bool:
    """物理删除一条 Capture（不可恢复）。返回是否删除成功。"""
    return get_store().delete_capture(capture_id)


@mcp.tool()
def reprocess_capture(capture_id: str) -> Optional[dict]:
    """把一条 Capture 重置为 raw（清空 intent/error），供重新处理。"""
    return _dump(get_store().reprocess(capture_id))


# ===========================================================================
# 配置：热键 / 黑名单 / 剪贴板监听
# ===========================================================================
@mcp.tool()
def set_hotkey(action: str, combo: str) -> dict:
    """改绑全局热键并持久化。

    Params:
      action: screenshot 或 capture_selection。
      combo: 组合键字符串，如 "ctrl+alt+k"、"ctrl+shift+f2"、"win+c"。
             修饰键：ctrl / alt / shift / win；主键：字母数字或 f1-f12 / space / enter 等。
    Returns:
      {"ok": bool, "hotkeys": 当前全部绑定}；解析失败 ok=False。
    """
    store = get_store()
    if action not in ("screenshot", "capture_selection"):
        return {"ok": False, "error": "action 必须是 screenshot 或 capture_selection", "hotkeys": hotkey_manager.get_binds()}
    mods, vk = hotkey_manager._parse(combo)
    if vk is None:
        return {"ok": False, "error": f"无法解析主键: {combo}", "hotkeys": hotkey_manager.get_binds()}
    store.set_setting(f"hotkey.{action}", combo)
    hotkey_manager.bind(action, combo)
    return {"ok": True, "hotkeys": hotkey_manager.get_binds()}


@mcp.tool()
def get_hotkeys() -> dict:
    """返回当前热键绑定。"""
    return hotkey_manager.get_binds()


@mcp.tool()
def set_source_blacklist(app: str, enabled: bool = True) -> list[str]:
    """把来源应用加入 / 移出黑名单（持久化）。黑名单内的来源不采集、不弹窗。"""
    return get_store().set_blacklist_app(app, enabled)


@mcp.tool()
def get_source_blacklist() -> list[str]:
    """返回当前来源黑名单。"""
    return get_store().get_blacklist()


@mcp.tool()
def start_clipboard_monitor() -> dict:
    """开启剪贴板变化监听（默认关闭，隐私优先）。检测到新复制内容即采集并弹窗。"""
    store = get_store()
    store.set_setting("monitor.clipboard.enabled", True)
    clipboard_monitor.set_callback(lambda: screen.capture_from_clipboard(store=store))
    clipboard_monitor.start()
    return {"running": clipboard_monitor.is_running}


@mcp.tool()
def stop_clipboard_monitor() -> dict:
    """关闭剪贴板变化监听。"""
    store = get_store()
    store.set_setting("monitor.clipboard.enabled", False)
    clipboard_monitor.stop()
    return {"running": clipboard_monitor.is_running}


# ===========================================================================
# 通知（供后续日报 / 经验提炼调用）+ 维护
# ===========================================================================
@mcp.tool()
def notify(title: str, message: str, app_id: str = "capture-mcp") -> bool:
    """弹一个 Windows Toast 通知。截图/复制流程不用，留给下游日报生成等场景。

    Params:
      title: 通知标题。
      message: 通知正文。
      app_id: 通知来源标识（Windows 通知分组用）。
    Returns:
      是否成功弹出。
    """
    return _notify(title, message, app_id)


@mcp.tool()
def purge(retention_days: Optional[int] = None) -> int:
    """清理超过保留期的 processed / discarded 记录，返回删除行数。

    Params:
      retention_days: 保留天数；None 时用配置值（默认 7）。
    """
    return get_store().purge(retention_days)


@mcp.tool()
def get_status() -> dict:
    """返回 capture-mcp 运行状态：热键、监听、队列计数、数据目录。"""
    return screen.get_service_status()


@mcp.tool()
def start_service() -> dict:
    """（重新）启动热键监听与按配置的剪贴板监听。服务器启动时已自动调用一次。"""
    return screen.start_service()


# ===========================================================================
def main() -> None:
    # 启动时拉起热键监听（截图 Ctrl+Alt+K / 采集选中文字 Ctrl+Alt+C）
    screen.start_service()
    if "--http" in sys.argv:
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
