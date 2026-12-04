# -*- coding: utf-8 -*-
"""capture-mcp 采集核心：截图 / 选中文字 / 剪贴板 → OCR → PII 预扫 → 入队 → 弹交互窗。

复用现有模块：
  - ocr_service.recognize        截图 OCR（RapidOCR，来自审核链路）
  - mcp_tools.guardrail.guardrail_scan  PII 预扫标记 contains_sensitive（最终以 ingest L1③ 为准）
  - capture.store                本地队列落盘
  - capture.interact             Tk 选区 / 浮窗 / 剪贴板 / 热键
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional

# 确保 knowledge 根目录在 sys.path，以便 import ocr_service / mcp_tools（审核链路模块）
_KNOWLEDGE_DIR = str(Path(__file__).resolve().parent.parent)
if _KNOWLEDGE_DIR not in sys.path:
    sys.path.insert(0, _KNOWLEDGE_DIR)

from .interact import (
    capture_region_overlay, choose_destination, clipboard_monitor, get_foreground_app,
    hotkey_manager, read_clipboard_image, read_clipboard_text, select_region, send_ctrl_c,
    show_intent_window, tk_runner,
)
from .models import Capture, SourceType, UserIntent, new_capture_id
from .store import IMG_DIR, CaptureStore, get_store

_last_peek_seq = 0


# ---------------------------------------------------------------------------
# 复用审核链路的 PII 扫描
# ---------------------------------------------------------------------------
def _prescan_pii(text: str) -> bool:
    """采集时预扫 PII（手机号/身份证/邮箱），仅作 contains_sensitive 预览标记。"""
    if not text or not text.strip():
        return False
    try:
        from mcp_tools import guardrail
        hits = guardrail.guardrail_scan(text)
        # contains_sensitive 仅标记确定性 PII（手机/身份证/邮箱/银行卡），
        # 不含密钥/注入/内网——guardrail 的 PII 分类统一以 pii_ 前缀命名。
        return any(
            getattr(h.level, "value", str(h.level)) in ("high", "medium")
            and getattr(h, "category", "").startswith("pii")
            for h in hits
        )
    except Exception:  # noqa: BLE001
        return False


def _save_image(img, capture_id: str) -> str:
    path = IMG_DIR / f"{capture_id}.png"
    img.save(str(path))
    return str(path)


def _current_uid() -> str:
    """本机登录工号（Web 登录会写入设置），未登录回退 self。"""
    try:
        from web.config_store import load_settings
        uid = str(load_settings().get("caller_id") or "").strip()
        return uid or "self"
    except Exception:  # noqa: BLE001
        return "self"


def _native_finalize(cap: Capture, destination: str) -> None:
    """本机热键采集：按去向直接落碎片库，必要时继续提炼经验卡。"""
    try:
        from web.fragment_service import process_capture
        from .interact import notify

        try:
            from web.config_store import apply_to_env
            apply_to_env()  # 提炼需要 LLM 配置
        except Exception:  # noqa: BLE001
            pass
        res = process_capture(cap.model_dump(), _current_uid(), destination)
        if not res.get("ok"):
            reason = (res.get("ingest") or {}).get("reason") or "入库失败"
            notify("采集未入库", str(reason)[:80])
            return
        ext = res.get("extract") or {}
        card_id = ext.get("persisted_card_id") or ext.get("reused_card_id")
        if destination == "extract" and card_id:
            notify("已提炼为经验卡", str(card_id))
        else:
            notify("已加入碎片库", (cap.raw_content or cap.ocr_text or "截图")[:60])
    except Exception as e:  # noqa: BLE001
        try:
            from .interact import notify
            notify("采集入库失败", str(e)[:80])
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------
def do_screenshot(region: Optional[list[int]] = None, store: Optional[CaptureStore] = None,
                  show_intent: bool = True) -> Optional[Capture]:
    """触发截图：全屏冻结画面内框选，工具条上选比例/缩小/去向，仅保存图片入队。

    截图时不立即 OCR：图片先入碎片，等提取日报时后台识别（减少采集等待与打扰）。
    show_intent=True（本机热键）：按所选去向直接落碎片或提炼经验；
    show_intent=False（Web）：去向写入 raw_meta，由 Web 代理落库。
    Returns: Capture；用户取消返回 None。
    """
    store = store or get_store()
    app = get_foreground_app()  # 选区浮窗前取，避免拿到浮窗自己
    if store.is_blacklisted(app):
        return None

    from PIL import ImageGrab
    try:
        full = ImageGrab.grab()  # 截图前冻结整屏，供蒙层内框选
    except Exception as e:  # noqa: BLE001
        return store.add_capture(
            SourceType.CLIPBOARD_IMAGE, source_app=app, source_ref="screenshot", error=str(e)
        )

    initial = region if region and len(region) == 4 else None
    try:
        edited = tk_runner.submit(
            lambda: capture_region_overlay(full, initial_bbox=initial, ask_destination=True)
        )
    except Exception:  # noqa: BLE001
        edited = None
    if not edited:
        return None  # 用户取消
    img, edit_meta = edited
    destination = (edit_meta or {}).get("destination") or "fragment"

    cap = store.add_capture(
        SourceType.CLIPBOARD_IMAGE,
        source_app=app,
        source_ref=f"screenshot@{int(time.time())}",
        raw_meta=dict(edit_meta or {}),
    )
    img_path = _save_image(img, cap.capture_id)
    cap = store.update_fields(
        cap.capture_id,
        image_path=img_path,
        ocr_text="",
        contains_sensitive=False,
        raw_content="",
    )
    # 标记待 OCR：图片先入碎片，提取日报时由后台补齐文本
    cap.raw_meta = {**(cap.raw_meta or {}), "pending_ocr": True, "ocr_conf": 0.0, "ocr_kind": ""}
    if show_intent:
        _native_finalize(cap, destination)
    return cap


# ---------------------------------------------------------------------------
# 选中文字采集（热键 Ctrl+Alt+C：模拟 Ctrl+C 后读剪贴板）
# ---------------------------------------------------------------------------
def do_capture_selection(store: Optional[CaptureStore] = None,
                         show_intent: bool = True) -> Optional[Capture]:
    store = store or get_store()
    app = get_foreground_app()
    if store.is_blacklisted(app):
        return None

    before = read_clipboard_text()
    send_ctrl_c()
    time.sleep(0.2)
    text = read_clipboard_text()

    if text.strip() and text != before:
        sensitive = _prescan_pii(text)
        cap = store.add_capture(
            SourceType.CLIPBOARD_TEXT,
            raw_content=text,
            source_app=app,
            source_ref=f"selection@{app or 'unknown'}",
            contains_sensitive=sensitive,
        )
        try:
            choice = tk_runner.submit(lambda: choose_destination(cap))
        except Exception:  # noqa: BLE001
            choice = None
        if choice is None:
            store.confirm_capture(cap.capture_id, UserIntent.DISCARD)
            return None
        cap = store.update_fields(
            cap.capture_id,
            raw_meta={**(cap.raw_meta or {}), "destination": choice},
        )
        if show_intent:
            _native_finalize(cap, choice)
        return cap

    # 无新文本，尝试剪贴板图片
    img = read_clipboard_image()
    if img is not None:
        return _enqueue_image(img, app, source_ref=f"clipboard_image@{app or 'unknown'}",
                              store=store, show_intent=show_intent, ask_destination=True)
    return None


# ---------------------------------------------------------------------------
# 剪贴板 peek（手动检查一次）与监听回调
# ---------------------------------------------------------------------------
def capture_from_clipboard(app: Optional[str] = None, store: Optional[CaptureStore] = None) -> Optional[Capture]:
    """读取当前剪贴板内容（文本优先，其次图片），入队并弹选项窗。"""
    store = store or get_store()
    app = app if app is not None else get_foreground_app()
    if store.is_blacklisted(app):
        return None

    text = read_clipboard_text()
    if text.strip():
        sensitive = _prescan_pii(text)
        cap = store.add_capture(
            SourceType.CLIPBOARD_TEXT,
            raw_content=text,
            source_app=app,
            source_ref=f"clipboard@{app or 'unknown'}",
            contains_sensitive=sensitive,
        )
        tk_runner.submit_async(lambda: show_intent_window(cap))
        return cap

    img = read_clipboard_image()
    if img is not None:
        return _enqueue_image(img, app, source_ref=f"clipboard@{app or 'unknown'}", store=store)
    return None


def do_clipboard_peek(store: Optional[CaptureStore] = None) -> Optional[Capture]:
    """手动触发一次剪贴板检查：仅当剪贴板自上次 peek 后有变化才采集。"""
    global _last_peek_seq
    from .interact import clipboard_seq
    seq = clipboard_seq()
    if seq and seq == _last_peek_seq:
        return None
    _last_peek_seq = seq
    return capture_from_clipboard(store=store)


def _enqueue_image(img, app: str, source_ref: str, store: CaptureStore,
                   show_intent: bool = True, ask_destination: bool = False) -> Optional[Capture]:
    cap = store.add_capture(
        SourceType.CLIPBOARD_IMAGE, source_app=app, source_ref=source_ref
    )
    img_path = _save_image(img, cap.capture_id)
    cap = store.update_fields(
        cap.capture_id,
        image_path=img_path,
        ocr_text="",
        contains_sensitive=False,
        raw_content="",
    )
    # 标记待 OCR：图片先入碎片，提取日报时由后台补齐文本
    cap.raw_meta = {**(cap.raw_meta or {}), "pending_ocr": True, "ocr_conf": 0.0, "ocr_kind": ""}
    if ask_destination:
        try:
            choice = tk_runner.submit(lambda: choose_destination(cap))
        except Exception:  # noqa: BLE001
            choice = None
        if choice is None:
            store.confirm_capture(cap.capture_id, UserIntent.DISCARD)
            return None
        cap = store.update_fields(
            cap.capture_id,
            raw_meta={**(cap.raw_meta or {}), "destination": choice},
        )
        if show_intent:
            _native_finalize(cap, choice)
    elif show_intent:
        tk_runner.submit_async(lambda: show_intent_window(cap))
    return cap


# ---------------------------------------------------------------------------
# 服务启动：注册热键回调 + 可选剪贴板监听
# ---------------------------------------------------------------------------
def start_service(store: Optional[CaptureStore] = None) -> dict:
    """启动热键监听（按配置绑定）与可选剪贴板监听。返回当前状态。"""
    store = store or get_store()
    hotkey_manager.set_callback("screenshot", lambda: do_screenshot(store=store))
    hotkey_manager.set_callback("capture_selection", lambda: do_capture_selection(store=store))
    hotkey_manager.bind("screenshot", store.get_setting("hotkey.screenshot", "ctrl+alt+k"))
    hotkey_manager.bind("capture_selection", store.get_setting("hotkey.capture_selection", "ctrl+alt+c"))
    hotkey_manager.start()

    if store.get_setting("monitor.clipboard.enabled", False):
        clipboard_monitor.set_callback(lambda: capture_from_clipboard(store=store))
        clipboard_monitor.start()

    return get_service_status(store)


def get_service_status(store: Optional[CaptureStore] = None) -> dict:
    store = store or get_store()
    return {
        "hotkey_running": hotkey_manager._running,
        "hotkeys": hotkey_manager.get_binds(),
        "clipboard_monitor": clipboard_monitor.is_running,
        "data_dir": str(store.db_path.parent),
        "db_path": str(store.db_path),
        "counts": {
            "raw": store.count("raw"),
            "processed": store.count("processed"),
            "discarded": store.count("discarded"),
            "total": store.count(),
        },
    }
