# -*- coding: utf-8 -*-
"""capture 代理：前端同源调用，后端用 mcp streamable-http 客户端转发到本地 capture 服务。

capture 未启动时（端口 8766 不通）所有端点优雅返回 available:false / 503，前端据此置灰提示。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from datetime import date as _date, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web import deps

router = APIRouter()
CAPTURE_URL = "http://127.0.0.1:8766/mcp"


def capture_port_open(timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8766), timeout=timeout):
            return True
    except OSError:
        return False


async def _call_tool(name: str, args: Optional[dict] = None, timeout: float = 12.0):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client(CAPTURE_URL) as streams:
        # 兼容不同 mcp 版本：新版本 yield (read, write, get_session_id) 三元组
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await asyncio.wait_for(session.call_tool(name, args or {}), timeout=timeout)
            out = []
            for c in res.content:
                t = getattr(c, "text", None)
                if t is None:
                    continue
                try:
                    out.append(json.loads(t))
                except Exception:
                    out.append(t)
            return out[0] if len(out) == 1 else out


@router.get("/api/capture/status")
async def capture_status():
    if not capture_port_open():
        return {"available": False, "reason": "capture 服务未启动（:8766）"}
    try:
        return {"available": True, "status": await _call_tool("get_status", {})}
    except Exception as e:
        return {"available": False, "reason": str(e)}


def _require_up():
    if not capture_port_open():
        raise HTTPException(503, detail={"available": False, "reason": "capture 服务未启动（:8766）"})


def _launch_feishu() -> dict:
    """尝试启动飞书客户端；找不到时返回可读提示，不抛异常。"""
    candidates = [
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\飞书.lnk"),
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Feishu.lnk"),
        os.path.expandvars(r"%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs\飞书.lnk"),
        os.path.expandvars(r"%LOCALAPPDATA%\ByteDance\Feishu\Feishu.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Feishu\Feishu.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Lark\Lark.exe"),
        r"C:\Program Files\Feishu\Feishu.exe",
        r"C:\Program Files (x86)\Feishu\Feishu.exe",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                os.startfile(path)  # noqa: S606
                return {"ok": True, "launched": True, "method": "startfile", "path": path}
            except OSError:
                continue
    try:
        os.startfile("feishu://")  # noqa: S606
        return {"ok": True, "launched": True, "method": "protocol"}
    except OSError:
        return {"ok": False, "launched": False, "reason": "feishu_not_found",
                "message": "未检测到飞书客户端，请手动打开飞书后复制消息"}


_MSG_HEADER = re.compile(
    r"^\s*(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}\s+\d{1,2}:\d{2}|今天|昨天|前天)")


def _split_chat_messages(text: str) -> list[str]:
    """把复制的聊天文本切成消息块：优先空行，其次日期/时间开头的行。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if len(blocks) > 1:
        return blocks
    out: list[str] = []
    cur: list[str] = []
    for line in text.split("\n"):
        if _MSG_HEADER.match(line) and cur:
            out.append("\n".join(cur).strip())
            cur = [line]
        else:
            cur.append(line)
    if cur:
        out.append("\n".join(cur).strip())
    return [b for b in out if b]


def _parse_message_date(block: str, today: _date) -> Optional[_date]:
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", block)
    if m:
        try:
            return _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"(?<!\d)(\d{1,2})[-/.](\d{1,2})(?!\d)", block)
    if m:
        try:
            return _date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    if "今天" in block:
        return today
    if "昨天" in block:
        return today - timedelta(days=1)
    if "前天" in block:
        return today - timedelta(days=2)
    return None


def _trim_chat_text(text: str, days: int = 2, max_messages: int = 30,
                    max_chars: int = 8000) -> str:
    """只保留最近 days 天、最多 max_messages 条消息；无日期信息时保留最后若干条。"""
    blocks = _split_chat_messages(text)
    if not blocks:
        return ""
    today = _date.today()
    floor = today - timedelta(days=max(0, days - 1))
    kept: list[str] = []
    for b in blocks:
        d = _parse_message_date(b, today)
        if d is None or d >= floor:
            kept.append(b)
    if not kept:
        kept = blocks
    kept = kept[-max(1, max_messages):]
    return "\n\n".join(kept)[:max_chars]


async def _capture_and_ingest(tool: str, timeout: float) -> dict:
    """Web 触发采集：按采集时选择的去向，直接落碎片（可选继续提炼经验）并写消息。"""
    from notification_store import notify
    from web.fragment_service import process_capture

    cap = await _call_tool(tool, {"show_intent": False}, timeout=timeout)
    uid = deps.get_caller_id()
    result = None
    if cap and cap.get("capture_id"):
        dest = ((cap.get("raw_meta") or {}).get("destination") or "fragment")
        try:
            result = process_capture(cap, uid, dest)
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "ingest": {"ok": False, "reason": str(e)},
                      "destination": dest, "extract": None}
        if result and result.get("ok"):
            preview = (cap.get("ocr_text") or cap.get("raw_content") or "截图")[:60]
            ext = result.get("extract") or {}
            card_id = ext.get("persisted_card_id") or ext.get("reused_card_id")
            if dest == "extract" and card_id:
                notify(uid, "capture", "已采集并提炼为经验卡", f"{preview} → {card_id}",
                       {"kind": "card", "card_id": card_id,
                        "fragment_id": result["ingest"].get("fragment_id")})
            elif dest == "extract":
                notify(uid, "capture", "已采集并加入碎片库（提炼暂未入库）", preview,
                       {"kind": "fragment", "fragment_id": result["ingest"].get("fragment_id")})
            else:
                notify(uid, "capture", "采集成功，已加入碎片库", preview,
                       {"kind": "fragment", "fragment_id": result["ingest"].get("fragment_id")})
    return {"available": True, "capture": cap, "result": result,
            "ingest": (result or {}).get("ingest"), "extract": (result or {}).get("extract")}


@router.post("/api/capture/screenshot")
async def capture_screenshot():
    _require_up()
    try:
        return await _capture_and_ingest("screenshot_and_capture", timeout=120)
    except Exception as e:
        raise HTTPException(502, detail={"available": False, "reason": str(e)})


@router.post("/api/capture/capture_text")
async def capture_text():
    _require_up()
    try:
        return await _capture_and_ingest("capture_selected_text", timeout=60)
    except Exception as e:
        raise HTTPException(502, detail={"available": False, "reason": str(e)})


@router.post("/api/capture/open-feishu")
def open_feishu():
    """打开飞书客户端，供用户多选最近两天的聊天消息。"""
    return _launch_feishu()


@router.post("/api/capture/chat")
async def capture_chat():
    """读取剪贴板中的飞书聊天内容，裁剪为近两天、最多 30 条后入库。"""
    _require_up()
    from web.fragment_service import process_capture

    try:
        cap = await _call_tool("clipboard_peek", {}, timeout=20)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, detail={"available": False, "reason": str(e)})
    if not cap:
        raise HTTPException(400, detail={
            "ok": False, "reason": "clipboard_empty",
            "message": "剪贴板没有新内容，请先在飞书多选消息并复制",
        })
    text = (cap.get("raw_content") or cap.get("ocr_text") or "").strip()
    if not text:
        raise HTTPException(400, detail={
            "ok": False, "reason": "clipboard_empty",
            "message": "剪贴板没有可提取的文字",
        })
    trimmed = _trim_chat_text(text)
    cap["raw_content"] = trimmed
    cap["ocr_text"] = trimmed
    cap["source_type"] = cap.get("source_type") or "clipboard_text"
    result = process_capture(cap, deps.get_caller_id(), "fragment")
    return {
        "ok": bool(result.get("ok")),
        "capture": cap,
        "result": result,
        "ingest": result.get("ingest"),
        "extract": result.get("extract"),
        "message_count": len(_split_chat_messages(trimmed)),
    }


@router.get("/api/capture/list")
async def capture_list(limit: int = 20):
    _require_up()
    try:
        return {"available": True, "captures": await _call_tool("list_captures", {"limit": limit})}
    except Exception as e:
        raise HTTPException(502, detail={"available": False, "reason": str(e)})


@router.get("/api/capture/hotkeys")
async def get_hotkeys():
    _require_up()
    try:
        return {"available": True, "hotkeys": await _call_tool("get_hotkeys", {})}
    except Exception as e:
        raise HTTPException(502, detail={"available": False, "reason": str(e)})


class HotkeyIn(BaseModel):
    action: str
    combo: str


@router.post("/api/capture/hotkeys")
async def set_hotkey(body: HotkeyIn):
    _require_up()
    try:
        return {"available": True,
                "result": await _call_tool("set_hotkey", {"action": body.action, "combo": body.combo})}
    except Exception as e:
        raise HTTPException(502, detail={"available": False, "reason": str(e)})
