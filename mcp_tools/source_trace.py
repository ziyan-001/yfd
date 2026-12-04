# -*- coding: utf-8 -*-
"""原始证据回源（创新 3）：card_id → 定位原始爬取 markdown → 提取命中段落 → 高亮命中句。

对应《公开经验对话Agent设计方案》§五.3。卡片无 source_ref 字段，但 doc_id 即原始文件的
question_id、source_name 即原始目录，故 raw 路径可推导为：
    crawler_qa/raw/{source_name}/{doc_id}.md

降级策略（§九.3）：原始文件不存在 / 卡片为个人提炼（无 doc_id）时返回 available=False，
仅展示 source_url，不阻塞对话主流程。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = _KNOWLEDGE_DIR / "crawler_qa" / "raw"

_SENT_SPLIT = re.compile(r"(?<=[。！？；!?;\n])")


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text or "") if s.strip()]


def _keywords(text: str) -> set[str]:
    """提取匹配关键词：英文/数字整词（小写）+ 中文 2-gram。
    中文按 bigram 切，避免把整句当成一个 token 导致永远匹配不上。"""
    toks = re.findall(r"[\u4e00-\u9fa5]+|[A-Za-z0-9_]+", text or "")
    kws: set[str] = set()
    for t in toks:
        if re.fullmatch(r"[A-Za-z0-9_]+", t):
            if len(t) >= 2:
                kws.add(t.lower())
        elif len(t) <= 3:
            kws.add(t)
        else:
            for i in range(len(t) - 1):
                kws.add(t[i:i + 2])
    return kws


def _highlight(query: str, question: str, answer: str, top_n: int = 3) -> tuple[str, list[str]]:
    """在 answer 中找出与 query+question 最相关的句子，用【】包裹高亮。
    用关键词子串命中数打分（中文 bigram + 英文整词），容忍术语变体。"""
    keywords = _keywords(f"{query} {question}")
    if not keywords:
        return answer or "", []
    sents = _split_sentences(answer)
    if not sents:
        return answer or "", []
    scored = []
    for s in sents:
        sl = s.lower()
        overlap = sum(1 for kw in keywords if kw in sl)
        if overlap > 0:
            scored.append((overlap, s))
    scored.sort(key=lambda x: -x[0])
    top = {s for _, s in scored[:top_n]}
    highlighted = []
    out_parts = []
    for s in sents:
        if s in top:
            out_parts.append(f"【{s}】")
            highlighted.append(s)
        else:
            out_parts.append(s)
    return "".join(out_parts), highlighted


def _parse_raw_md(text: str) -> dict:
    """从爬虫产出的 markdown 提取 question / answer（## 问题 / ## 答案 分段）。"""
    # 去掉 frontmatter
    body = text
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            body = body[end + 4:]
    sections: dict[str, str] = {}
    current = "preamble"
    buf: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            sections[current] = "\n".join(buf).strip()
            current = m.group(1).strip()
            buf = []
        else:
            buf.append(line)
    sections[current] = "\n".join(buf).strip()
    question = sections.get("问题") or sections.get("question") or ""
    answer = sections.get("答案") or sections.get("回答") or sections.get("answer") or ""
    if not answer:
        # 退化：取 frontmatter 之后的全部正文
        answer = body.strip()
    return {"question": question, "answer": answer}


def get_card_source(card_id: str, query: str = "",
                    store=None) -> dict:
    """回源：取卡片对应的原始爬取内容，高亮与 query/问题相关的句子。

    Returns:
      dict: {available, card_id, source_name, source_url, source_type,
             file_path, raw_question, excerpt, highlighted_sentences}
      available=False 时仅含 source_url/source_name，调用方降级展示。
    """
    from mcp_tools.search import get_card_detail
    card = get_card_detail(card_id, store=store)
    base = {
        "available": False,
        "card_id": card_id,
        "source_name": (card or {}).get("source_name", ""),
        "source_url": (card or {}).get("source_url", ""),
        "source_type": (card or {}).get("source_type", ""),
        "file_path": "",
        "raw_question": "",
        "excerpt": "",
        "highlighted_sentences": [],
    }
    if not card:
        return base
    source_name = card.get("source_name") or ""
    doc_id = card.get("doc_id") or ""
    question = card.get("question") or ""

    if not source_name or not doc_id:
        return base  # 个人提炼卡 / mock 卡：无原始文件

    candidates = [
        RAW_DIR / source_name / f"{doc_id}.md",
    ]
    raw_path = next((p for p in candidates if p.exists()), None)
    if raw_path is None:
        return base

    try:
        text = raw_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return base

    parsed = _parse_raw_md(text)
    raw_q = parsed["question"] or question
    answer = parsed["answer"]
    excerpt, highlighted = _highlight(query or question, raw_q, answer)

    base.update({
        "available": True,
        "file_path": str(raw_path.relative_to(_KNOWLEDGE_DIR)) if raw_path.is_relative_to(_KNOWLEDGE_DIR) else str(raw_path),
        "raw_question": raw_q,
        "excerpt": excerpt[:3000],
        "highlighted_sentences": highlighted,
    })
    return base
