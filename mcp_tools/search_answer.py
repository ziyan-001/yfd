# -*- coding: utf-8 -*-
"""基于检索结果的强约束问答（opt-in，默认关闭）。

守住《个人回顾与检索消费方案》§4.4 的默认契约：knowledge_search 只返卡片、不生成答案。
本模块是独立的可选能力——用户/Agent 明确需要"一句话回答"时才调用，且：
  1. 先检索 top-k 卡片，把卡片整理成可引用的上下文块再注入（不是加长 system prompt）。
  2. 字段级约束：只能用卡片内字段，缺失写"未提供"，禁止用卡片外知识编造。
  3. 引用锚点：回答引用必须用 [card_id] 标注；返回前校验引用是否都来自本次检索到的卡片，
     剔除幻觉引用，保证归因可追溯。
  4. 无证据拒答：检索为空 → 明确说明"现有经验未覆盖该问题"，不硬答。
  5. LLM 不可用 → 降级返回卡片列表，不阻塞。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

from mcp_tools.search import knowledge_search_ex
from mcp_tools.search_config import SearchConfig, get_config
from mcp_tools.visibility import filter_by_classification

if TYPE_CHECKING:
    from storage import KnowledgeStore

_CITE_RE = re.compile(r"\[([A-Za-z0-9_\-]+)\]")

_SYSTEM = (
    "你是企业知识库问答助手，只能依据下方提供的经验卡片回答用户问题。\n"
    "硬性规则：\n"
    "1. 只允许使用卡片中给出的字段内容，不得使用卡片之外的任何知识或常识进行补全。\n"
    "2. 回答中引用的每条经验必须用 [card_id] 标注（card_id 为卡片块开头方括号内的标识）。\n"
    "3. 若卡片不足以回答问题，必须明确写出「现有经验未覆盖该问题」，不得编造。\n"
    "4. 卡片中缺失的字段统一写「未提供」，不要推测。\n"
    "5. 若多条卡片结论冲突，分别列出并标注各自 [card_id]，不要自行选边。\n"
    "6. 回答简洁，先给结论，再附引用。"
)


def _build_context(cards: list[dict], max_chars_per_card: int = 900) -> str:
    blocks = []
    for c in cards:
        sol = c.get("solution") or ""
        if len(sol) > max_chars_per_card:
            sol = sol[:max_chars_per_card] + "…"
        blocks.append(
            f"[{c.get('card_id')}] 问题: {c.get('question')}\n"
            f"解答: {sol}\n"
            f"来源: {c.get('source_name') or '未提供'} | 域: {c.get('domain') or '未提供'} | "
            f"置信: {c.get('confidence')} | 冲突: {'是' if c.get('disputed') else '否'}"
        )
    return "\n\n".join(blocks)


def knowledge_answer(
    query: str,
    k: Optional[int] = None,
    store: "KnowledgeStore | None" = None,
    config: Optional[SearchConfig] = None,
    max_classification: str = "L4",
    caller_id: str = "",
    include_personal: bool = True,
    domain: str = "",
) -> dict:
    """检索 + 强约束生成回答。

    Returns:
      dict: {answer, grounded, citations:[{card_id, question, similarity}],
             cards:[...], meta:{...}}
      - 检索为空：answer 说明未覆盖，grounded=False，citations=[]。
      - LLM 不可用：answer=None，cards 仍返回（调用方可直接展示卡片）。
    """
    if store is None:
        from storage import get_store
        store = get_store()
    cfg = config or get_config(store)
    top_k = k or cfg.answer_max_k or cfg.max_k

    cards, meta = knowledge_search_ex(
        query, k=top_k, config=cfg, store=store, domain=domain or None, return_meta=True)

    # 个人库隔离：跨库检索结果按贡献人过滤；include_personal=False 时整体排除个人卡
    try:
        personal_cards = store.list_cards(limit=50000, library="personal")
        caller = (caller_id or "").strip()
        if not include_personal:
            blocked = {getattr(c, "card_id", "") for c in personal_cards}
        elif caller:
            blocked = {getattr(c, "card_id", "") for c in personal_cards
                       if (getattr(c, "contributor_id", "") or "").strip()
                       and (getattr(c, "contributor_id", "") or "").strip() != caller}
        else:
            blocked = set()
        if blocked:
            cards = [c for c in cards if c.get("card_id") not in blocked]
    except Exception:  # noqa: BLE001
        pass
    # 密级上限过滤（默认 L4 等价于不过滤）
    cards = filter_by_classification(cards, max_classification)
    meta["max_classification"] = max_classification
    meta["domain"] = domain or ""

    valid_ids = {c["card_id"] for c in cards}
    result: dict = {
        "query": query,
        "answer": None,
        "grounded": False,
        "citations": [],
        "cards": cards,
        "meta": meta,
    }
    if not cards:
        result["answer"] = "现有经验未覆盖该问题，未检索到相关经验卡片。"
        return result

    try:
        import llm_client
        if not llm_client.is_configured():
            result["answer"] = None
            return result
        context = _build_context(cards)
        prompt = (
            f"经验卡片上下文：\n{context}\n\n"
            f"用户问题：{query}\n\n"
            "请依据上述卡片回答，严格遵守规则。"
        )
        res = llm_client.call_llm(
            prompt, system=_SYSTEM, temperature=0.1, scene="aux")
        if not res.get("available"):
            return result
        answer = str(res.get("data") or "").strip()
        # 引用校验：只保留本次检索到的 card_id，剔除幻觉引用
        cited = [cid for cid in _CITE_RE.findall(answer) if cid in valid_ids]
        # 去重保序
        seen = set()
        uniq_cited = []
        for cid in cited:
            if cid not in seen:
                seen.add(cid)
                uniq_cited.append(cid)
        card_by_id = {c["card_id"]: c for c in cards}
        result["citations"] = [
            {"card_id": cid,
             "question": card_by_id[cid].get("question"),
             "similarity": card_by_id[cid].get("similarity")}
            for cid in uniq_cited
        ]
        result["answer"] = answer
        # 有合法引用或明确声明未覆盖 → 视为有据
        result["grounded"] = bool(uniq_cited) or ("未覆盖" in answer)
        return result
    except Exception:
        return result
