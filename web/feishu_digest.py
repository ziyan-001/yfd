# -*- coding: utf-8 -*-
"""飞书上下文 → 日报待办。

从飞书聊天（含聊天文件）与飞书文档中抽取当天的行动项，供日报生成时写入 todo。
全部走本机 lark-cli；任何一步失败都降级为空列表，不阻断日报生成。

- 聊天：`lark-cli im +messages-search`（按日期时间范围，无需额外授权）。
- 文档：默认读取聊天消息里出现的飞书文档/知识库链接，以及 `KB_FEISHU_DOCS`
  显式指定的文档 URL/token，统一用 `docs +fetch` 读取正文（现有授权即可）。
  设置中可选开启「自动搜索当日编辑文档」：开启后调用 `drive +search`
  按编辑时间（当天）检索并合并到上述文档；该能力需要 `search:docs:read`
  权限，未开通时自动跳过并写入 notes，不影响日报生成。
- 抽取：确定性启发式（动作词 + 句子切分），零 LLM，保证日报生成稳定可预期。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from web.feishu_service import run_cli

# 聊天里的行动词（命中任一词的句子视为候选待办；只保留强动作词，减少问答噪声）
_ACTION_CUES = (
    "待办", "todo", "需要", "记得", "明天", "后天", "下周", "尽快",
    "跟进", "安排", "准备", "提交", "整理", "补充", "输出", "对接",
    "评估", "上线", "修复", "排查", "回复", "截止", "负责", "开会",
    "讨论", "同步", "处理", "推进", "落实",
)
_QUESTION = re.compile(r"[?？]\s*$|(吗|呢|呀|嘛|么)\s*[。！!]?\s*$|想问|问下|请问")
_PAST = re.compile(r"刚刚|刚才|之前|已经|本来|原来|已创建|已完成|已提交|已处理")
# 文档里的待办区标题/行内标记（比聊天更严格，避免把正文当待办）
_DOC_SECTION_CUES = ("待办", "todo", "下一步", "行动项", "待完成", "尚未完成")
_NOISE = ("工作日报", "联调测试", "来自个人经验知识库", "素材 ")
# 聊天里出现的飞书文档/知识库链接（不依赖文档搜索权限）
_DOC_URL_RE = re.compile(
    r"https?://[^\s\"'<>]+(?:feishu\.cn|larksuite\.com)/(?:docx|docs|wiki|sheets|base)/[^\s\"'<>)]+",
    re.I,
)


def _loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def _flatten(obj: Any) -> str:
    parts: list[str] = []
    if isinstance(obj, dict):
        for v in obj.values():
            parts.append(_flatten(v))
    elif isinstance(obj, list):
        for v in obj:
            parts.append(_flatten(v))
    elif isinstance(obj, str):
        parts.append(obj)
    return " ".join(p for p in parts if p).strip()


def _clean_text(raw: str, msg_type: str) -> tuple[str, bool]:
    """返回 (清理后的文本, 是否文件消息)。"""
    raw = (raw or "").strip()
    if msg_type == "file":
        m = re.search(r'name="([^"]+)"', raw)
        return (m.group(1) if m else "未命名文件"), True
    if raw.startswith("<") and raw.endswith("/>"):
        return "", False  # 图片/表情等非文本消息
    if raw.startswith("{") or raw.startswith("["):
        obj = _loads(raw)
        if obj is not None:
            return _flatten(obj), False
    return re.sub(r"\s+", " ", raw), False


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[。！？!?；;\n]+", text or "") if s.strip()]


def _clauses(text: str) -> list[str]:
    """按句号/换行/逗号切成短句，避免把整段闲聊当成一条待办。"""
    out: list[str] = []
    for sent in _sentences(text):
        out.extend(s.strip() for s in re.split(r"[，,]+", sent) if s.strip())
    return out


def _is_noise(text: str) -> bool:
    low = text.lower()
    return any(n.lower() in low for n in _NOISE)


def _actionable(text: str) -> bool:
    """过滤“提问”和“回顾性叙述”，避免把聊天问答当待办。"""
    if _QUESTION.search(text):
        return False
    if _PAST.search(text) and not any(
        c in text for c in ("明天", "后天", "下周", "尽快", "待办", "todo")
    ):
        return False
    return True


def _doc_action_lines(content: str) -> list[str]:
    """只从文档的「待办 / TODO / 下一步 / 行动项」区提取列表项或复选框行。"""
    out: list[str] = []
    in_section = False
    for raw in (content or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("|"):
            continue
        if re.match(r"^#{1,6}\s", s):
            in_section = any(c in s.lower() for c in _DOC_SECTION_CUES)
            continue
        checkbox = re.match(r"^[-*+]\s*\[[ xX]\]\s*(.+)$", s)
        if checkbox:
            val = _clean_doc_line(checkbox.group(1))
            if _doc_line_ok(val):
                out.append(val)
            continue
        prefixed = re.match(r"^(?:待办|TODO|下一步|行动项|Action)\s*[:：]\s*(.+)$", s, re.I)
        if prefixed:
            val = _clean_doc_line(prefixed.group(1))
            if _doc_line_ok(val):
                out.append(val)
            continue
        if in_section:
            item = re.match(r"^(?:[-*+]|\d+[.)、])\s+(.+)$", s)
            if item:
                val = _clean_doc_line(item.group(1))
                if _doc_line_ok(val):
                    out.append(val)
    return out


def _clean_doc_line(text: str) -> str:
    text = re.sub(r"\*\*|__|`", "", text or "")
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return text.strip()


def _doc_line_ok(text: str) -> bool:
    if not (4 <= len(text) <= 160):
        return False
    # 跳过描述现状/已完成状态的句子，避免把说明文字当待办
    return not any(w in text for w in ("已有", "已完成", "当前", "现状", "包括", "说明", "如下"))


def _reason_text(reason: str, detail: str) -> str:
    text = (detail or "").strip()
    low = text.lower()
    if "scope" in low or "authorization" in low or "unauthorized" in low or "forbidden" in low:
        return "无权读取该飞书文档（请确认当前账号有文档访问权限）"
    return text or reason or "未知错误"


def fetch_messages(date: str, max_messages: int = 200) -> dict:
    """拉取某天全部聊天消息（跳过机器人/应用消息，避免把本系统日报当待办）。"""
    start = f"{date}T00:00:00+08:00"
    end = f"{date}T23:59:59+08:00"
    out, reason, detail = run_cli(
        [
            "im", "+messages-search",
            "--start", start, "--end", end,
            "--page-size", "50", "--page-all", "--format", "json",
        ],
        timeout=90,
    )
    if out is None:
        return {"items": [], "reason": reason, "detail": detail}

    data = _loads(out) or {}
    messages = ((data.get("data") or {}).get("messages") or [])[:max_messages]
    items: list[dict] = []
    for m in messages:
        if not isinstance(m, dict) or m.get("deleted"):
            continue
        sender = m.get("sender") or {}
        if (sender.get("sender_type") or "") in ("app", "bot"):
            continue
        text, is_file = _clean_text(m.get("content") or "", m.get("msg_type") or "")
        if not text:
            continue
        items.append({
            "chat_id": m.get("chat_id") or "",
            "sender": sender.get("name") or "",
            "sender_type": sender.get("sender_type") or "",
            "time": m.get("create_time") or "",
            "msg_type": m.get("msg_type") or "",
            "content": text,
            "is_file": is_file,
        })
    return {"items": items, "reason": "", "detail": ""}


def _extract_doc_text(obj: Any) -> str:
    if isinstance(obj, dict):
        for key in ("content", "text", "plain_text", "body", "markdown"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val
        return _flatten(obj)
    if isinstance(obj, str):
        return obj
    return ""


def _doc_payload(data: dict) -> dict:
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    doc = payload.get("document") if isinstance(payload.get("document"), dict) else payload
    return doc if isinstance(doc, dict) else {}


def fetch_doc(ref: str, title: str = "") -> dict:
    """读取单篇飞书文档正文（现有授权即可，无需文档搜索权限）。"""
    out, reason, detail = run_cli(
        ["docs", "+fetch", "--doc", ref, "--doc-format", "markdown", "--scope", "full"],
        timeout=90,
    )
    if out is None:
        return {"ok": False, "reason": reason, "detail": detail, "title": title}

    data = _loads(out)
    if isinstance(data, dict):
        doc = _doc_payload(data)
        content = _extract_doc_text(doc) or _flatten(doc) or out
        title = title or str(doc.get("title") or doc.get("name") or "")
        if not title:
            m = re.search(r"<title>(.*?)</title>", content, re.S)
            if m:
                title = m.group(1).strip()
    else:
        content = out
    return {"ok": True, "title": title or "未命名文档",
            "content": content[:20000], "ref": ref}


def _doc_links_from_messages(messages: list[dict]) -> list[str]:
    """从聊天消息中提取飞书文档/知识库链接（替代文档搜索权限）。"""
    links: list[str] = []
    for m in messages:
        for url in _DOC_URL_RE.findall(m.get("content") or ""):
            url = url.rstrip(".,;，。；")
            if url not in links:
                links.append(url)
    return links


def _configured_docs() -> list[str]:
    """KB_FEISHU_DOCS + 设置中的「飞书文档链接」，逗号/换行分隔的 URL 或 token。"""
    sources = [os.environ.get("KB_FEISHU_DOCS") or ""]
    try:
        from web import config_store

        sources.append(config_store.load_settings().get("feishu_docs") or "")
    except Exception:  # noqa: BLE001
        pass
    out: list[str] = []
    for raw in sources:
        for x in re.split(r"[,\n]+", raw or ""):
            x = x.strip()
            if x and x not in out:
                out.append(x)
    return out


def _doc_search_enabled() -> bool:
    """设置中的「自动搜索当日编辑文档」开关（默认关闭）。"""
    try:
        from web import config_store

        return bool(config_store.load_settings().get("feishu_doc_search"))
    except Exception:  # noqa: BLE001
        return False


def _iter_doc_entities(obj: Any):
    """递归提取搜索结果中的文档实体（兼容 docs_token/token 等字段命名）。"""
    if isinstance(obj, dict):
        token = (obj.get("docs_token") or obj.get("token")
                 or obj.get("obj_token") or obj.get("docsToken") or "")
        title = obj.get("title") or obj.get("name") or ""
        if isinstance(token, str) and token.strip() and isinstance(title, str):
            yield {
                "token": token.strip(),
                "title": title.strip(),
                "doc_type": str(obj.get("docs_type") or obj.get("type") or ""),
            }
        for v in obj.values():
            yield from _iter_doc_entities(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_doc_entities(v)


def search_edited_docs(date: str, limit: int = 10) -> dict:
    """搜索「我当天编辑过」的飞书文档（需要 search:docs:read 权限）。

    无权限时 run_cli 返回错误，调用方降级为显式链接与聊天链接，不阻断日报。
    """
    page_size = str(max(1, min(20, int(limit))))
    out, reason, detail = run_cli(
        [
            "drive", "+search",
            "--edited-since", date,
            "--edited-until", date,
            "--sort", "edit_time",
            "--doc-types", "docx,doc,sheet,wiki,slides",
            "--page-size", page_size,
            "--format", "json",
        ],
        timeout=90,
    )
    if out is None:
        return {"items": [], "reason": reason, "detail": detail}

    data = _loads(out)
    items: list[dict] = []
    seen: set[str] = set()
    for ent in _iter_doc_entities(data):
        token = ent["token"]
        if token in seen:
            continue
        seen.add(token)
        items.append(ent)
        if len(items) >= limit:
            break
    return {"items": items, "reason": "", "detail": ""}


def extract_todos(messages: list[dict], docs: list[dict], limit: int = 10) -> list[dict]:
    """从聊天与文档中抽取待办，返回 [{text, source}]。"""
    out: list[dict] = []
    seen: set[str] = set()

    def add(text: str, source: str) -> None:
        text = re.sub(r"^@\S+\s*", "", text or "")
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"\s+", " ", text).strip(" -·*")
        if not (4 <= len(text) <= 160) or _is_noise(text) or not _actionable(text):
            return
        key = text[:60]
        if key in seen:
            return
        seen.add(key)
        out.append({"text": text, "source": source})

    for m in messages:
        if len(out) >= limit:
            break
        if m.get("is_file"):
            add(f"查收并处理聊天文件：{m.get('content')}",
                f"聊天文件·{m.get('sender') or '飞书'}")
            continue
        for s in _clauses(m.get("content") or ""):
            if not (6 <= len(s) <= 120):
                continue
            if any(c in s.lower() for c in _ACTION_CUES) and _actionable(s):
                add(s, f"聊天·{m.get('sender') or '飞书'}")
            if len(out) >= limit:
                break

    for d in docs:
        if len(out) >= limit:
            break
        title = d.get("title") or "飞书文档"
        for s in _doc_action_lines(d.get("content") or ""):
            add(s, f"文档·{title}")
            if len(out) >= limit:
                break

    return out[:limit]


def collect(date: str, include_docs: bool = True) -> dict:
    """汇总某天的飞书上下文与待办。失败项写入 notes，不影响返回结构。"""
    msg_res = fetch_messages(date)
    notes: list[str] = []
    if msg_res.get("reason"):
        notes.append(f"聊天读取失败：{msg_res['reason']}")

    messages = msg_res.get("items") or []
    docs: list[dict] = []
    if include_docs:
        # 显式配置 + 聊天中出现的链接，总是读取（现有授权即可）。
        refs: list[tuple[str, bool]] = [(r, True) for r in _configured_docs()]
        refs += [(u, False) for u in _doc_links_from_messages(messages)]
        max_docs = 5

        # 可选：自动搜索「我当天编辑过」的文档并并入上述列表。
        # 未开通 search:docs:read 时只记录提示，不影响显式/聊天文档。
        if _doc_search_enabled():
            sr = search_edited_docs(date, limit=10)
            if sr.get("reason"):
                notes.append(
                    "文档搜索已开启但本次未取到结果：需要 search:docs:read 权限，"
                    "或搜索接口暂不可用（已跳过，不影响其它文档）"
                )
            else:
                for ent in sr.get("items") or []:
                    refs.append((ent["token"], False))
                if sr.get("items"):
                    max_docs = 8

        seen: set[str] = set()
        doc_seen: set[str] = set()
        doc_notes: list[str] = []
        for ref, explicit in refs:
            key = ref.strip()
            if not key or key in seen:
                continue
            seen.add(key)
            d = fetch_doc(key)
            if d.get("ok"):
                content = d.get("content") or ""
                dkey = f"{d.get('title') or ''}|{content[:80]}"
                if dkey in doc_seen or (not content and not explicit):
                    continue
                doc_seen.add(dkey)
                d["explicit"] = explicit
                docs.append(d)
            else:
                doc_notes.append(
                    f"文档读取失败：{_reason_text(d.get('reason'), d.get('detail'))}"
                )
            if len(docs) >= max_docs:
                break
        notes.extend(doc_notes)

    return {
        "ok": True,
        "messages": messages,
        "docs": docs,
        "todos": extract_todos(messages, docs),
        "notes": notes,
    }
