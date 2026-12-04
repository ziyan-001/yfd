# -*- coding: utf-8 -*-
"""飞书联动：把个人日报以 Markdown 消息发送到飞书（lark-cli）。

默认以机器人身份发送（稳定、无需用户额外授权），可用 KB_FEISHU_AS=user 切换为用户身份。
默认发给自己（whoami 的 openId），可用环境变量 KB_FEISHU_RECEIVE_ID 指定 open_id(ou_)/chat_id(oc_)。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time


def _cli_path() -> str:
    for name in ("lark-cli", "lark-cli.exe", "lark-cli.cmd"):
        p = shutil.which(name)
        if p:
            return p
    return ""


def _run(args: list[str], stdin_text: str = "", timeout: int = 60):
    cli = _cli_path()
    if not cli:
        return None, "lark_cli_missing", ""
    try:
        proc = subprocess.run(
            [cli, *args],
            input=stdin_text.encode("utf-8") if stdin_text else b"",
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, "lark_timeout", "飞书接口超时"
    except Exception as e:  # noqa: BLE001
        return None, "lark_error", str(e)
    out = (proc.stdout or b"").decode("utf-8", "ignore")
    err = (proc.stderr or b"").decode("utf-8", "ignore")
    if proc.returncode != 0:
        return None, "lark_error", (err or out or f"exit {proc.returncode}")[:400]
    return out, "", err


def run_cli(args: list[str], stdin_text: str = "", timeout: int = 60):
    """供其它飞书能力复用：执行 lark-cli，返回 (stdout, reason, detail)。"""
    return _run(args, stdin_text=stdin_text, timeout=timeout)


def _receiver() -> tuple[str, str]:
    """返回 (receive_id, receive_type)，类型为 user / chat。"""
    rid = (os.environ.get("KB_FEISHU_RECEIVE_ID") or "").strip()
    if rid:
        return rid, ("chat" if rid.startswith("oc_") else "user")
    out, err, _ = _run(["whoami"], timeout=30)
    if out:
        try:
            data = json.loads(out)
            open_id = (((data or {}).get("onBehalfOf") or {}).get("openId") or "").strip()
            if open_id:
                return open_id, "user"
        except Exception:  # noqa: BLE001
            pass
    return "", "user"


def _extract_message_id(raw: str) -> str:
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(data, dict):
        if data.get("message_id"):
            return str(data["message_id"])
        payload = data.get("data")
        if isinstance(payload, dict) and payload.get("message_id"):
            return str(payload["message_id"])
    return ""


def compose_markdown(report: dict) -> str:
    date = report.get("date") or report.get("report_id") or ""
    status = "已确认" if report.get("confirmed_at") else "草稿"
    frags = report.get("fragments") or []
    summary = (report.get("summary") or "（暂无正文）").strip()
    return (
        f"**{date} 工作日报**（{status}）\n\n"
        f"{summary}\n\n"
        f"---\n素材 {len(frags)} 条 · 来自个人经验知识库"
    )


def send_report(report_id: str) -> dict:
    """发送日报到飞书。返回 {ok, message_id, receiver, reason, detail}。"""
    from daily_report_store import get_daily_report_store

    report = get_daily_report_store().get(report_id)
    if not report:
        return {"ok": False, "reason": "report_not_found"}

    receiver, rtype = _receiver()
    if not receiver:
        return {"ok": False, "reason": "feishu_receiver_missing",
                "detail": "未找到飞书接收人，请先登录 lark-cli 或设置 KB_FEISHU_RECEIVE_ID"}

    flag = "--chat-id" if rtype == "chat" else "--user-id"
    key = f"report-{report_id}-{int(time.time())}"[:50]
    identity = (os.environ.get("KB_FEISHU_AS") or "bot").strip() or "bot"
    out, reason, detail = _run([
        "im", "+messages-send", "--as", identity, flag, receiver,
        "--markdown", "-", "--format", "json", "--idempotency-key", key,
    ], stdin_text=compose_markdown(report), timeout=90)
    if out is None:
        return {"ok": False, "reason": reason, "detail": detail}

    return {
        "ok": True,
        "message_id": _extract_message_id(out),
        "receiver": receiver,
        "receiver_type": rtype,
        "report_id": report_id,
    }
