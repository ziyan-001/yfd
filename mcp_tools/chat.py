# -*- coding: utf-8 -*-
"""公开经验对话模式（knowledge_chat）—— LangGraph 编排。

对应《公开经验对话Agent设计方案》。与查证模式 knowledge_answer 并列、互不修改：
  - 查证模式：只用卡片、严格 grounded、无证据拒答（已实现，不动）
  - 对话模式：卡片 + 模型自身知识 + 个人碎片，可溯源、可长程对话，叠加 4 项创新

图结构（StateGraph，线性 DAG，分支逻辑由 state.branch 承载）：
  START → load_history → rewrite → retrieve → detect → generate → validate → persist → END

复用（零重写）：knowledge_search_ex / experience_search / llm_client / 引用校验正则。
新增：conversation_store 持久化 + source_trace 回源 + 三分支 + 冲突/置信度/跨库增强。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from mcp_tools.search import knowledge_search_ex
from mcp_tools.search_config import SearchConfig, get_config
from mcp_tools.experience_review import detect_intent, experience_review

logger = logging.getLogger(__name__)

_CITE_RE = re.compile(r"\[([A-Za-z0-9_\-]+)\]")
_CARD_PREFIXES = ("c_", "A_")
_FRAG_PREFIXES = ("frag_", "F_", "DR_")


# ============================================================= 状态
class ChatState(TypedDict, total=False):
    query: str
    session_id: str
    user_id: str
    model: str
    cfg: dict
    max_classification: str
    history: list[dict]
    history_summary: str
    lock: dict
    intent: str
    experience: dict
    needs_clarification: bool
    intent_message: str
    rewritten_query: str
    shared_cards: list[dict]
    fragments: list[dict]
    project_id: str
    project: dict
    domain: str
    top_similarity: float
    branch: str
    conflict: Optional[dict]
    project_conflict: Optional[dict]
    answer: str
    citations: list[dict]
    references: list[dict]
    degraded: bool
    llm_available: bool
    meta: dict
    error: str


# ============================================================= 创新 2：可信度标签
def confidence_label(card: dict) -> str:
    """把卡片质量信号渲染为人类可读标签（§5.2）。"""
    parts: list[str] = []
    disputed = bool(card.get("disputed"))
    verify = int(card.get("verify_count") or 0)
    solved = int(card.get("solved") or 0)
    if disputed:
        parts.append("⚡有冲突")
    if verify > 0 and solved > 0:
        parts.append(f"✅已验证{verify}次")
    elif verify > 0:
        parts.append(f"🔄验证{verify}次")
    else:
        parts.append("⚠️未验证")
    auth = (card.get("authority_level") or "").upper()
    auth_map = {"L0": "📜官方L0", "L1": "📜官方L1", "L2": "👥社区L2",
                "L3": "💡个人L3", "L4": "❓待确认L4"}
    if auth in auth_map:
        parts.append(auth_map[auth])
    return " ".join(parts)


def _reference_snapshot(card: dict) -> dict:
    return {
        "kind": "card",
        "card_id": card.get("card_id"),
        "question": card.get("question"),
        "similarity": round(float(card.get("similarity") or 0.0), 4),
        "confidence": round(float(card.get("confidence") or 0.0), 4),
        "authority_level": card.get("authority_level"),
        "disputed": bool(card.get("disputed")),
        "verify_count": int(card.get("verify_count") or 0),
        "solved": int(card.get("solved") or 0),
        "unsolved": int(card.get("unsolved") or 0),
        "source_url": card.get("source_url"),
        "source_name": card.get("source_name"),
        "problem_cluster_id": card.get("problem_cluster_id"),
        "solution_cluster_id": card.get("solution_cluster_id"),
        "visibility": card.get("visibility"),
        "project_id": card.get("project_id") or "",
        "owned": bool(card.get("_owned")) or card.get("visibility") == "personal",
        "confidence_label": confidence_label(card),
        "adaptation": card.get("adaptation") or {},
    }


def _fragment_snapshot(frag: dict) -> dict:
    meta = frag.get("meta") or {}
    return {
        "kind": "fragment",
        "fragment_id": frag.get("fragment_id"),
        "question": meta.get("topic") or (frag.get("text") or "")[:40],
        "similarity": round(float(frag.get("score") or 0.0), 4),
        "summary": meta.get("summary") or (frag.get("text") or "")[:120],
        "date": meta.get("date"),
        "project_id": meta.get("project_id"),
        "user_id": meta.get("user_id"),
        "confidence_label": "📝个人记录",
    }


# ============================================================= 创新 1：冲突检测
def detect_conflict(cards: list[dict], min_cards: int = 2) -> Optional[dict]:
    """检测候选卡片中的冲突：(a) 任一 disputed=1；(b) 同一 problem_cluster 下不同 solution_cluster。"""
    if not cards or len(cards) < min_cards:
        # 单张 disputed 卡也算冲突呈现（不选边，提示有争议）
        for c in cards:
            if bool(c.get("disputed")):
                return {"type": "disputed", "cards": [_reference_snapshot(c)],
                        "problem_cluster_id": c.get("problem_cluster_id") or ""}
        return None

    # (a) disputed
    disputed_cards = [c for c in cards if bool(c.get("disputed"))]
    if disputed_cards:
        return {"type": "disputed",
                "cards": [_reference_snapshot(c) for c in disputed_cards],
                "problem_cluster_id": disputed_cards[0].get("problem_cluster_id") or ""}

    # (b) 同 problem_cluster 不同 solution_cluster
    clusters: dict[str, list[dict]] = {}
    for c in cards:
        pc = c.get("problem_cluster_id") or ""
        if pc:
            clusters.setdefault(pc, []).append(c)
    for pc, group in clusters.items():
        sols = {c.get("solution_cluster_id") or "" for c in group}
        if len(group) >= min_cards and len(sols) >= 2:
            return {"type": "cluster", "problem_cluster_id": pc,
                    "cards": [_reference_snapshot(c) for c in group]}
    return None


# ============================================================= 上下文构建
def _build_card_context(cards: list[dict], with_labels: bool, max_chars: int = 700) -> str:
    blocks = []
    for c in cards:
        sol = (c.get("solution") or "")
        if len(sol) > max_chars:
            sol = sol[:max_chars] + "…"
        label = confidence_label(c) if with_labels else ""
        adapt = ""
        try:
            from mcp_tools.card_adapt import adaptation_hint

            adapt = adaptation_hint(c)
        except Exception:  # noqa: BLE001
            adapt = ""
        blocks.append(
            f"[{c.get('card_id')}] 问题: {c.get('question')}\n"
            f"解答: {sol}\n"
            f"来源: {c.get('source_name') or '未提供'} | 域: {c.get('domain') or '未提供'} | "
            f"置信: {c.get('confidence')} | 冲突: {'是' if c.get('disputed') else '否'}"
            + (f" | 可信度: {label}" if label else "")
            + (f" | 适用性: {adapt}" if adapt else "")
        )
    return "\n\n".join(blocks)


def _build_fragment_context(frags: list[dict], max_chars: int = 300) -> str:
    blocks = []
    for f in frags:
        meta = f.get("meta") or {}
        text = (f.get("text") or "")
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        blocks.append(
            f"[{f.get('fragment_id')}] 日期: {meta.get('date') or ''} | 主题: {meta.get('topic') or ''}\n"
            f"内容: {text}"
        )
    return "\n\n".join(blocks)


def _history_to_text(history: list[dict], summary: str, limit: int = 12) -> str:
    parts = []
    if summary:
        parts.append(f"[更早历史摘要] {summary}")
    for m in history[-limit:]:
        role = "用户" if m.get("role") == "user" else "助手"
        parts.append(f"[{role}] {m.get('content') or ''}")
    return "\n".join(parts)


# ============================================================= 多轮 query 改写（不动检索流水线的 rewrite）
_REWRITE_HINT_RE = re.compile(
    r"(这个|那个|刚才|上面|前面|上述|它|它们|这些|那些|该方案|该卡|继续|再说|还有|呢|这种情况|那种)")


def _needs_rewrite(query: str) -> bool:
    """只有带指代的追问才需要改写；短问题本身自包含，不额外调用模型。"""
    return bool(_REWRITE_HINT_RE.search(query or ""))


def _rewrite_with_history(query: str, history: list[dict], summary: str,
                          lock: dict, enabled: bool) -> str:
    original = (query or "").strip()
    if not original:
        return ""
    if not enabled or not history:
        return original
    # 指代不明显的追问不额外改写：一次改写调用在网关慢时就要多等数秒
    if not _needs_rewrite(original):
        return original
    try:
        import llm_client
        if not llm_client.is_configured():
            return original
        hist_text = _history_to_text(history, summary)
        lock_hint = ""
        if lock and lock.get("solution_cluster"):
            lock_hint = f"\n用户已锁定方案簇 solution_cluster={lock['solution_cluster']}，改写应围绕该方案。"
        prompt = (
            "结合对话历史，把用户当前问题改写为一个自包含、利于知识库检索的查询式。"
            "补全指代（如\"那这个呢\"\"刚才说的\"），保留关键技术名词。只输出改写后的文本，不要解释。\n"
            f"{lock_hint}\n\n对话历史：\n{hist_text[:2500]}\n\n当前问题：{original}"
        )
        res = llm_client.call_llm(prompt, system="你是检索查询改写助手，只输出改写后的查询文本。",
                                  temperature=0.1, scene="aux")
        if res.get("available"):
            out = str(res.get("data") or "").strip().strip("\"'“”‘’")
            if out:
                return out
    except Exception:
        pass
    return original


# ============================================================= 分支系统提示
def _system_prompt(branch: str, with_labels: bool, cross_library: bool,
                   project: Optional[dict] = None) -> str:
    base = (
        "你是企业经验对话助手。可以结合下方提供的经验卡片、个人记录，以及你自身的通用知识回答。\n"
        "引用规则：正文中引用某条经验论断时，句末标注 [id]（id 为卡片/碎片块开头方括号内的标识，如 [c_xxx] 或 [F_xxx]）。"
        "不要标注\"模型补充\"；模型自然融合的通用知识无需额外标记。\n"
    )
    if project:
        name = project.get("name") or project.get("project_id") or "该项目"
        base += (
            f"当前用户已选定项目「{name}」。只围绕该项目的经验卡回答问题，"
            "不要引入其他项目或公开卡片的内容。"
            "回答必须固定包含三部分小标题：「开发时需要规避的点」「上线注意事项」「已知坑」；"
            "有卡片依据的句末标 [card_id]，无依据的条目明确写\"项目经验未覆盖\"，不得编造。\n"
        )
    if branch == "A":
        return base + "当前检索为强命中，以卡片内容为主回答，可自然结合自身知识推理、展开、类比。"
    if branch == "B":
        return base + (
            "当前检索为弱命中：开头先说明\"找到若干相关经验卡片，但相关性一般，"
            "以下结合参考与通用知识回答\"，再正常作答。"
        )
    if branch == "C":
        hint = ""
        if cross_library:
            hint = "若你的个人记录中有相关内容，提示\"公开经验未覆盖，但在你的个人记录中找到相关内容\"。"
        return base + (
            "当前未检索到相关历史经验。必须先明确声明："
            "\"未检索到相关历史经验，以下回答基于模型通用知识，仅供参考，不代表公司既有经验。\""
            "声明之后再自由回答。" + hint
        )
    if branch == "experience":
        return base + (
            "当前是个人经历回顾。只能基于下方提供的结构化经历叙述，"
            "不得新增事实、项目、数据或卡片，不得编造 id。"
            "每条关键进展/决策/阻塞句末标 [fragment_id]，提到贡献卡时标 [card_id]。"
        )
    if branch == "mixed":
        return base + (
            "先基于结构化经历回答个人经历部分，再结合经验卡片补充公开经验。"
            "两边事实分别标注 [fragment_id] / [card_id]，不得混编、不得编造。"
        )
    # conflict
    return base + (
        "检测到该问题存在相悖经验。不要选边，并排呈现各自的依据、验证情况与来源权威。"
        "结构：先说明存在冲突；然后分方案 A / 方案 B 列出（每条标注 [card_id] + 可信度 + 来源权威 + 适用场景）；"
        "最后询问用户想按哪个方案的思路继续。"
    )


# ============================================================= 引用校验（复用 search_answer 逻辑）
def _validate_citations(answer: str, valid_card_ids: set[str],
                        valid_frag_ids: set[str]) -> tuple[str, list[dict], bool]:
    found = _CITE_RE.findall(answer or "")
    valid = valid_card_ids | valid_frag_ids
    legal = [cid for cid in found if cid in valid]
    illegal = [cid for cid in found if cid not in valid]
    degraded = False
    cleaned = answer
    # 幻觉引用占比过高 → 剔除所有角标，仅保留末尾真实参考列表
    if found and len(illegal) / max(1, len(found)) > 0.5:
        cleaned = _CITE_RE.sub("", answer or "")
        degraded = True
        legal = []
    # 去重保序
    seen: set[str] = set()
    uniq: list[str] = []
    for cid in legal:
        if cid not in seen:
            seen.add(cid)
            uniq.append(cid)
    return cleaned, uniq, degraded


# ============================================================= 节点
def node_load_history(state: ChatState) -> dict:
    import conversation_store
    store = conversation_store.get_conversation_store()
    cfg = state["cfg"]
    turns = int(cfg.get("chat_context_turns", 6))
    sess = store.get_or_create_session(state["session_id"], user_id=state.get("user_id", ""))
    ctx = store.get_context(sess["session_id"], turns=turns, allow_llm_summary=False)
    lock = {
        "problem_cluster": ctx["locked_problem_cluster"],
        "solution_cluster": ctx["locked_solution_cluster"],
    }
    return {
        "session_id": sess["session_id"],
        "history": ctx["recent"],
        "history_summary": ctx["summary"] or "",
        "lock": lock,
    }


def node_route_intent(state: ChatState) -> dict:
    """确定性意图路由：经历类问题先聚合结构化回顾，知识类走原检索链路。"""
    from mcp_tools.experience_review import detect_intent as _detect

    cfg = state["cfg"]
    # 项目模式：意图固定为知识问答，召回范围由 node_retrieve 限定到该项目
    if state.get("project_id"):
        return {"intent": "knowledge", "experience": {}, "needs_clarification": False,
                "intent_message": "",
                "meta": {**state.get("meta", {}), "intent_info": {"intent": "project"}}}
    user_id = state.get("user_id") or ""
    info = _detect(state.get("query") or "", user_id)
    intent = info.get("intent") or "knowledge"
    needs_clarification = intent == "clarify"
    review: dict = {}
    if intent in ("experience", "card_contribution", "mixed") and user_id:
        try:
            review = experience_review(
                user_id,
                date_from=info.get("date_from"),
                date_to=info.get("date_to"),
                project_id=info.get("project_id"),
                include_cards=bool(info.get("include_cards", True)),
                card_limit=int(cfg.get("chat_experience_card_limit", 10)),
                period_label=info.get("period_label"),
            )
        except Exception:
            intent = "knowledge"  # 聚合失败不阻断对话，退回原检索
            review = {}
    return {
        "intent": intent,
        "experience": review,
        "needs_clarification": needs_clarification,
        "intent_message": info.get("message") or "",
        "meta": {**state.get("meta", {}), "intent_info": info},
    }


def node_rewrite(state: ChatState) -> dict:
    cfg = state["cfg"]
    # 经历回顾不依赖检索改写，避免无谓 LLM 调用与语义漂移
    if state.get("intent") in ("experience", "card_contribution", "mixed"):
        return {"rewritten_query": state["query"]}
    q = _rewrite_with_history(
        state["query"], state.get("history") or [], state.get("history_summary") or "",
        state.get("lock") or {}, enabled=bool(cfg.get("chat_enable_rewrite", True)),
    )
    return {"rewritten_query": q}


def node_retrieve(state: ChatState) -> dict:
    _t0 = time.perf_counter()
    cfg = state["cfg"]
    q = state.get("rewritten_query") or state["query"]
    store = state["meta"].get("store") if state.get("meta") else None
    # 多轮改写已做 → 关闭检索流水线内部重复改写，省一次 LLM
    search_cfg = SearchConfig.from_dict(
        {**cfg, "search_rewrite_mode": "off", "enable_query_rewrite": False})
    max_cards = int(cfg.get("chat_max_cards", 5))

    intent = state.get("intent") or "knowledge"
    shared_cards: list[dict] = []
    meta_out: dict[str, Any] = {
        "query_used": q, "intent": intent, "domain": state.get("domain") or ""}
    project_id = state.get("project_id") or ""

    # 已选定项目：只召回该项目的团队项目经验卡，不混入公开/个人卡与碎片
    if project_id:
        try:
            shared_cards = _project_card_views(store, project_id, q)
        except Exception as e:  # noqa: BLE001
            meta_out["project_error"] = str(e)
            shared_cards = []
        meta_out["project_id"] = project_id
        meta_out["project_card_count"] = len(shared_cards)
        from mcp_tools.visibility import filter_by_classification

        shared_cards = filter_by_classification(
            shared_cards, state.get("max_classification") or "L4")
        top_sim = max([float(c.get("similarity") or 0.0) for c in shared_cards], default=0.0)
        meta_out["retrieve_ms"] = round((time.perf_counter() - _t0) * 1000)
        return {
            "shared_cards": shared_cards,
            "fragments": [],
            "project_conflict": _project_conflict_hint(
                q, state.get("domain") or "", store, shared_cards, search_cfg),
            "top_similarity": round(top_sim, 4),
            "meta": {**state.get("meta", {}), **meta_out},
        }

    # 纯经历 / 贡献卡：不检索公开卡片，避免答非所问
    if intent not in ("experience", "card_contribution"):
        try:
            cards, s_meta = knowledge_search_ex(
                q, k=max_cards, config=search_cfg, store=store,
                library="shared", domain=state.get("domain") or None, return_meta=True)
            shared_cards = list(cards)
            meta_out.update(s_meta)
        except Exception as e:  # noqa: BLE001
            meta_out["retrieve_error"] = str(e)
        # 个人卡片：仅保留当前 user_id 本人贡献的卡，避免跨用户泄露
        if state.get("user_id"):
            try:
                p_cards, _ = knowledge_search_ex(
                    q, k=max_cards, config=search_cfg, store=store,
                    library="personal", domain=state.get("domain") or None,
                    return_meta=True)
                owned: list[dict] = []
                for c in p_cards:
                    try:
                        card = store.get_card(c["card_id"]) if store else None
                    except Exception:
                        card = None
                    if card and getattr(card, "contributor_id", None) == state["user_id"]:
                        owned.append({**c, "_owned": True})
                seen = {c.get("card_id") for c in shared_cards}
                for c in owned:
                    if c.get("card_id") not in seen:
                        shared_cards.append(c)
                meta_out["personal_count"] = len(owned)
            except Exception as e:  # noqa: BLE001
                meta_out["personal_error"] = str(e)

    # 锁定方案簇：把同簇卡片排到最前
    lock = state.get("lock") or {}
    if lock.get("solution_cluster"):
        sol = lock["solution_cluster"]
        shared_cards.sort(
            key=lambda c: (0 if c.get("solution_cluster_id") == sol else 1,
                           -float(c.get("similarity") or 0)))

    fragments: list[dict] = []
    # mixed 已由 experience_review 提供个人碎片，无需重复检索
    if (cfg.get("chat_enable_cross_library", True) and state.get("user_id")
            and intent not in ("experience", "card_contribution", "mixed")):
        try:
            from mcp_tools import experience_search as _exp
            fres = _exp.experience_search(q, k=5, user_id=state["user_id"], min_score=0.2)
            fragments = list(fres.get("results") or [])
        except Exception as e:  # noqa: BLE001
            meta_out["fragment_error"] = str(e)

    # 统一密级口径：超密级卡片不得进入候选/上下文/引用（与 /api/search 一致）
    from mcp_tools.visibility import filter_by_classification

    shared_cards = filter_by_classification(
        shared_cards, state.get("max_classification") or "L4")
    shared_cards = _dedupe_cards(shared_cards, store)

    top_sim = max([float(c.get("similarity") or 0.0) for c in shared_cards], default=0.0)
    meta_out["retrieve_ms"] = round((time.perf_counter() - _t0) * 1000)
    return {
        "shared_cards": shared_cards,
        "fragments": fragments,
        "top_similarity": round(top_sim, 4),
        "meta": {**state.get("meta", {}), **meta_out},
    }


def node_adapt(state: ChatState) -> dict:
    """场景化答案适配：检索后判断卡片是否适用于当前项目/技术栈/用户。

    LLM 不可用或关闭时原样返回；判定结果写回 shared_cards 的 adaptation 字段，
    detect 与 generate 消费带适配信息的卡片；展示过的卡写曝光表（trigger_type=adapt）。
    """
    cfg = state["cfg"]
    if not cfg.get("chat_enable_adapt", True):
        return {}
    cards = state.get("shared_cards") or []
    if not cards:
        return {}
    # 通用问答不额外做场景适配，少一次模型调用；项目模式仍保留适用性判定
    if not state.get("project_id"):
        return {}
    try:
        from mcp_tools.card_adapt import adapt_cards_to_context
        from mcp_tools.context_collect import build_adapt_context

        store = (state.get("meta") or {}).get("store")
        context = build_adapt_context(
            state.get("user_id") or "", state.get("project") or {}, store)
        adapted = adapt_cards_to_context(
            cards, context,
            enabled=True,
            max_cards=int(cfg.get("chat_adapt_max_cards", 5)),
        )
    except Exception as exc:  # noqa: BLE001 适配失败不影响主链路
        logger.warning("场景适配失败，跳过: %s", exc)
        return {}

    # 曝光去重：适配涉及的卡都记一次，供后续前置/诊断排除
    try:
        from exposure_store import get_exposure_store

        get_exposure_store().record_exposure(
            state.get("user_id") or "",
            [c.get("card_id") for c in adapted if c.get("card_id")],
            "adapt",
        )
    except Exception:  # noqa: BLE001
        pass

    degraded = bool(state.get("degraded"))
    try:
        import llm_client

        if not llm_client.is_configured():
            degraded = True
    except Exception:  # noqa: BLE001
        pass
    return {"shared_cards": adapted, "degraded": degraded}


_TOPIC_STOP_RE = re.compile(
    r"(怎么处理|如何处理|怎么排查|如何排查|怎么|如何|怎样|处理|解决|排查|方法|方案|"
    r"是什么|为什么|哪些|可以|应该|一下|请问|帮我|看看|呢|吗|？|\?|，|,|。|\s)")
_TOPIC_REPLACE_RE = re.compile(r"[\s，,。？?！!；;：:]+")


def _topic_core(query: str) -> str:
    """去掉疑问/动作词，保留主题词，用于关键词命中判断。"""
    core = _TOPIC_STOP_RE.sub("", query or "")
    core = _TOPIC_REPLACE_RE.sub("", core)
    return core.strip()


def _topic_match(card: dict, query: str) -> bool:
    """主题词精确出现在问题或方案中 → 视为有效命中（不受 bge 噪声地板影响）。"""
    core = _topic_core(query)
    if len(core) < 2:
        return False
    text = (card.get("question") or "") + "\n" + (card.get("solution") or "")[:800]
    return core in text or core in _TOPIC_REPLACE_RE.sub("", text)


def _dedupe_cards(cards: list[dict], store) -> list[dict]:
    """合并同内容卡片。

    同一份经验可能同时以捕获卡与 A 类卡存在，标题与正文完全一致但 card_id 不同，
    对话参考列表与冲突面板会重复展示。按「标题 + 正文」指纹去重，保留排序靠前
    的一条；同题不同解正文不同，不会被合并，冲突展示不受影响。
    """
    seen: set[str] = set()
    out: list[dict] = []
    for c in cards:
        cid = c.get("card_id") or ""
        question = str(c.get("question") or "")
        solution = str(c.get("solution") or "")
        if cid and store is not None and (not question or not solution):
            try:
                card = store.get_card(cid)
                if card is not None:
                    question = question or (getattr(card, "question", "") or "")
                    solution = solution or (getattr(card, "solution", "") or "")
            except Exception:  # noqa: BLE001
                pass
        fp = hashlib.sha1(
            (re.sub(r"\s+", "", question) + "\x1f" + re.sub(r"\s+", "", solution))
            .encode("utf-8")).hexdigest()
        if fp in seen:
            continue
        seen.add(fp)
        out.append(c)
    return out


def _project_conflict_hint(query: str, domain: str, store, project_cards: list[dict],
                           search_cfg) -> Optional[dict]:
    """项目模式的相悖经验提示。

    项目问答仍只依据项目卡作答；当公开库存在与本次改造相关、但结论相悖的经验时，
    额外返回冲突快照用于并排提示，不把外部方案混入项目答案上下文。
    """
    try:
        hits, _ = knowledge_search_ex(
            query, k=5, config=search_cfg, store=store,
            library="shared", domain=domain or None, return_meta=True)
    except Exception:  # noqa: BLE001
        return None
    existing = {c.get("card_id") for c in project_cards}
    candidates = []
    for h in hits:
        cid = h.get("card_id")
        if not cid or cid in existing:
            continue
        if float(h.get("similarity") or 0.0) < 0.58 and not _topic_match(h, query):
            continue
        candidates.append(h)
    if not candidates:
        return None
    return detect_conflict(candidates, 2)


def _card_view(card, similarity: float) -> dict:
    """CardRecord → 对话链路可用的卡片视图（与检索结果字段对齐）。"""
    return {
        "card_id": card.card_id,
        "question": card.question,
        "solution": card.solution or "",
        "domain": card.domain,
        "category": card.category,
        "key_points": list(card.key_points or []),
        "similarity": round(float(similarity), 4),
        "confidence": card.posterior_mean,
        "disputed": bool(card.disputed),
        "authority_level": card.authority_level,
        "visibility": card.visibility,
        "verify_count": card.verify_count,
        "solved": card.solved,
        "unsolved": card.unsolved,
        "problem_cluster_id": card.problem_cluster_id,
        "solution_cluster_id": card.solution_cluster_id,
        "source_name": card.source_name or "项目经验",
        "source_url": card.source_url or "",
        "project_id": card.project_id or "",
    }


def _project_card_views(store, project_id: str, query: str, limit: int = 8) -> list[dict]:
    """项目模式召回：只取该项目 team 经验卡，按主题命中粗排。

    项目卡数量有限（单项目通常 2~10 张），用主题词命中即可排序，无需向量检索。
    """
    if store is None:
        return []
    cards = store.list_cards_by_project(project_id, library="team", limit=200)
    views = []
    for c in cards:
        if getattr(c, "status", "published") != "published":
            continue  # 只有已发布卡进入主检索与项目对话
        text = {"question": c.question, "solution": c.solution or ""}
        sim = 1.0 if _topic_match(text, query) else 0.6
        views.append(_card_view(c, sim))
    views.sort(key=lambda x: (-x["similarity"], -(x.get("confidence") or 0.0)))
    return views[:limit]


def node_detect(state: ChatState) -> dict:
    cfg = state["cfg"]
    low = float(cfg.get("chat_low_threshold", 0.62))
    high = float(cfg.get("chat_high_threshold", 0.75))
    all_cards = state.get("shared_cards") or []
    q = state.get("rewritten_query") or state.get("query") or ""
    # 项目模式：项目卡数量有限且已按项目授权过滤，全部保留
    if state.get("project_id") and all_cards:
        cards = all_cards
        topic_hit = True
    else:
        # 噪声地板：丢掉相似度 < low 的候选；但主题词精确命中的卡片保留（BM25 命中常低于语义地板）
        cards = [c for c in all_cards
                 if float(c.get("similarity") or 0.0) >= low or _topic_match(c, q)]
        topic_hit = any(_topic_match(c, q) for c in cards)
    intent = state.get("intent") or "knowledge"

    # 项目模式：直接围绕项目卡作答（固定输出规避点 / 上线注意 / 已知坑）
    if state.get("project_id"):
        return {"branch": "A" if cards else "C",
                "conflict": state.get("project_conflict"),
                "shared_cards": cards,
                "top_similarity": round(max(
                    [float(c.get("similarity") or 0.0) for c in cards], default=0.0), 4)}

    if state.get("needs_clarification"):
        return {"branch": "clarify", "conflict": None, "shared_cards": [],
                "top_similarity": 0.0}
    if intent in ("experience", "card_contribution"):
        return {"branch": "experience", "conflict": None, "shared_cards": [],
                "top_similarity": 0.0}
    if intent == "mixed":
        return {"branch": "mixed", "conflict": None, "shared_cards": cards,
                "top_similarity": round(max([float(c.get("similarity") or 0.0) for c in cards], default=0.0), 4)}
    conflict = None
    if cfg.get("chat_enable_conflict", True):
        conflict = detect_conflict(cards, int(cfg.get("chat_conflict_min_cards", 2)))
    if conflict:
        branch = "conflict"
    elif not cards:
        branch = "C"
    else:
        top = max(float(c.get("similarity") or 0.0) for c in cards)
        branch = "A" if (top >= high or topic_hit) else "B"
    # 生成/校验只看过滤后的有效卡片（噪声不进上下文、不进参考列表）
    return {"branch": branch, "conflict": conflict,
            "shared_cards": cards,
            "top_similarity": round(max([float(c.get("similarity") or 0.0) for c in cards], default=0.0), 4)}


_TIER_LABELS = {"verified": "✅已验证", "disputed": "⚡有争议", "pending": "⚠️待验证"}


def _build_experience_context(review: dict) -> str:
    """把 experience_review 结构化结果渲染为提示词上下文（只陈述事实与 id）。"""
    if not review:
        return "（无结构化经历）"
    period = review.get("period") or {}
    stats = review.get("stats") or {}
    lines = [
        f"期间：{period.get('from') or '不限'} ~ {period.get('to') or '不限'}"
        f"（{period.get('label') or '全部'}）",
        f"统计：碎片 {stats.get('fragments', 0)} 条，日报 {stats.get('reports', 0)} 篇，"
        f"贡献卡 {stats.get('cards', 0)} 张；分桶 {stats.get('by_bucket') or {}}",
    ]
    if review.get("empty"):
        lines.append("该期间暂无可回顾的经历记录。")
        return "\n".join(lines)
    projects = review.get("projects") or []
    if projects:
        lines.append("项目：" + "；".join(
            f"{p.get('name')}（{p.get('fragments')} 条）" for p in projects))
    if review.get("highlights"):
        lines.append("关键进展：")
        for h in review["highlights"]:
            fids = ",".join(h.get("fragment_ids") or [])
            caps = ",".join(h.get("evidence") or [])
            lines.append(f"- {h.get('text')} [{fids}]" + (f"（evidence: {caps}）" if caps else ""))
    if review.get("decisions"):
        lines.append("决策：")
        for d in review["decisions"]:
            lines.append(f"- [{d.get('date')}] {d.get('text')} [{d.get('fragment_id')}]")
    if review.get("blockers"):
        lines.append("阻塞：")
        for b in review["blockers"]:
            lines.append(f"- [{b.get('date')}] {b.get('text')} [{b.get('fragment_id')}]")
    if review.get("contributed_cards"):
        lines.append("贡献卡片：")
        for c in review["contributed_cards"]:
            lines.append(
                f"- [{c.get('card_id')}] {c.get('question')}"
                f"（{_TIER_LABELS.get(c.get('tier'), c.get('tier'))}，置信 {c.get('confidence')}）"
            )
    return "\n".join(lines)


def _render_experience(review: dict, intent: str = "experience") -> str:
    """LLM 不可用时的确定性渲染（零编造）。"""
    review = review or {}
    period = review.get("period") or {}
    stats = review.get("stats") or {}
    title = "【贡献经验卡】" if intent == "card_contribution" else "【经历回顾】"
    lines = [f"{title}{period.get('from') or '不限'} ~ {period.get('to') or '不限'}"
             f"（{period.get('label') or '全部'}）"]
    if review.get("empty"):
        lines.append(review.get("message") or "该期间暂无可回顾的经历记录。")
        return "\n".join(lines)
    lines.append(
        f"- 碎片 {stats.get('fragments', 0)} 条，日报 {stats.get('reports', 0)} 篇，"
        f"贡献卡 {stats.get('cards', 0)} 张"
    )
    if review.get("projects"):
        lines.append("- 项目：" + "；".join(
            f"{p.get('name')}（{p.get('fragments')} 条）" for p in review["projects"]))
    if review.get("highlights"):
        lines.append("关键进展：")
        for h in review["highlights"]:
            fids = ",".join(h.get("fragment_ids") or [])
            lines.append(f"- {h.get('text')} [{fids}]")
    if review.get("decisions"):
        lines.append("决策：")
        for d in review["decisions"]:
            lines.append(f"- [{d.get('date')}] {d.get('text')} [{d.get('fragment_id')}]")
    if review.get("blockers"):
        lines.append("阻塞：")
        for b in review["blockers"]:
            lines.append(f"- [{b.get('date')}] {b.get('text')} [{b.get('fragment_id')}]")
    cards = review.get("contributed_cards") or []
    if cards:
        lines.append("贡献卡片：")
        for c in cards:
            lines.append(
                f"- [{c.get('card_id')}] {c.get('question')}"
                f"（{_TIER_LABELS.get(c.get('tier'), c.get('tier'))}，"
                f"置信 {c.get('confidence')}，验证 {c.get('verify_count')} 次）"
            )
    lines.append("（LLM 未启用，以上为系统结构化记录，未做额外归纳。）")
    return "\n".join(lines)


def _experience_references(review: dict) -> list[dict]:
    """经历结果的参考列表：贡献卡 + 进展/决策/阻塞（均带真实 id）。"""
    refs: list[dict] = []
    seen: set[str] = set()
    for c in (review or {}).get("contributed_cards") or []:
        cid = c.get("card_id")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        refs.append({
            "kind": "card",
            "card_id": cid,
            "question": c.get("question"),
            "confidence": c.get("confidence"),
            "verify_count": c.get("verify_count"),
            "disputed": c.get("tier") == "disputed",
            "origin_report_id": c.get("origin_report_id"),
            "contributed_date": c.get("contributed_date"),
            "confidence_label": _TIER_LABELS.get(c.get("tier"), "⚠️待验证"),
        })
    for key in ("highlights", "decisions", "blockers"):
        for x in (review or {}).get(key) or []:
            fids = x.get("fragment_ids") or ([x["fragment_id"]] if x.get("fragment_id") else [])
            for fid in fids:
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                refs.append({
                    "kind": "fragment",
                    "fragment_id": fid,
                    "question": (x.get("text") or "")[:40],
                    "summary": x.get("text"),
                    "confidence_label": "📝个人记录",
                })
    return refs


def _build_user_prompt(state: ChatState) -> str:
    cfg = state["cfg"]
    cards = state.get("shared_cards") or []
    frags = state.get("fragments") or []
    with_labels = bool(cfg.get("chat_enable_confidence_label", True))
    parts: list[str] = []
    project = state.get("project") or {}
    if project:
        parts.append(
            f"项目背景：{project.get('name')}｜负责人：{project.get('owner_id') or '未提供'}"
            f"｜域：{project.get('domain') or '未提供'}\n"
            f"项目目标：{project.get('description') or '未提供'}"
        )
    review = state.get("experience") or {}
    if review:
        parts.append(f"结构化经历回顾：\n{_build_experience_context(review)}")
    card_ctx = _build_card_context(cards[:3], with_labels=with_labels, max_chars=360)
    if card_ctx:
        parts.append(f"经验卡片上下文：\n{card_ctx}")
    frag_ctx = _build_fragment_context(frags[:3], max_chars=180)
    if frag_ctx:
        parts.append(f"你的个人记录（碎片）：\n{frag_ctx}")
    hist = _history_to_text(state.get("history") or [], state.get("history_summary") or "")[:1200]
    if hist:
        parts.append(f"对话历史：\n{hist}")
    lock = state.get("lock") or {}
    if lock.get("solution_cluster"):
        parts.append(f"用户已锁定方案簇 solution_cluster={lock['solution_cluster']}，优先围绕该方案回答。")
    parts.append(f"当前问题：{state['query']}")
    return "\n\n".join(parts)


def node_generate(state: ChatState) -> dict:
    cfg = state["cfg"]
    branch = state.get("branch") or "C"
    intent = state.get("intent") or "knowledge"
    review = state.get("experience") or {}
    is_exp = branch in ("experience", "mixed")

    if branch == "clarify":
        msg = state.get("intent_message") or "未匹配到具体项目，请补充项目名称或时间范围。"
        return {"answer": msg, "llm_available": True, "degraded": False}

    with_labels = bool(cfg.get("chat_enable_confidence_label", True))
    cross = bool(cfg.get("chat_enable_cross_library", True))
    system = _system_prompt(branch, with_labels=with_labels, cross_library=cross,
                            project=state.get("project") or None)
    prompt = _build_user_prompt(state)

    def _exp_fallback() -> dict:
        ans = _render_experience(review, intent)
        cards = state.get("shared_cards") or []
        if branch == "mixed" and cards:
            ans += "\n\n公开经验参考：\n" + "\n".join(
                f"- [{c.get('card_id')}] {c.get('question')}" for c in cards[:5])
        return {"answer": ans, "llm_available": False, "degraded": True}

    import llm_client
    if not llm_client.is_configured():
        if is_exp:
            return _exp_fallback()
        # 降级：LLM 不可用 → 返回卡片/碎片列表，不阻塞
        cards = state.get("shared_cards") or []
        frags = state.get("fragments") or []
        ans = "LLM 未配置，以下为检索到的参考内容：\n"
        for c in cards[:5]:
            ans += f"- [{c.get('card_id')}] {c.get('question')}\n"
        for f in frags[:5]:
            ans += f"- [{f.get('fragment_id')}] {(f.get('meta') or {}).get('topic') or f.get('text','')[:40]}\n"
        return {"answer": ans, "llm_available": False, "degraded": True}

    stream_handler = (state.get("meta") or {}).get("stream_handler")
    cancel_event = (state.get("meta") or {}).get("cancel_event")
    # 「问经验」页选择的模型：仅作用于本轮回答生成，不影响其他链路
    use_model = (state.get("model") or "").strip() or None
    if stream_handler:
        chunks: list[str] = []
        try:
            for delta in llm_client.stream_chat(
                    prompt, system=system, temperature=0.3, scene="aux",
                    model=use_model):
                if cancel_event is not None and cancel_event.is_set():
                    break
                if not delta:
                    continue
                chunks.append(delta)
                try:
                    stream_handler(delta)
                except Exception:  # noqa: BLE001 客户端断开不影响生成
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("流式生成异常: %s", exc)
        streamed = "".join(chunks).strip()
        if streamed:
            return {"answer": streamed, "llm_available": True, "degraded": False}
        if not llm_client.is_configured():
            if is_exp:
                return _exp_fallback()
            return {"answer": "（LLM 未配置，本轮无法生成回答）", "llm_available": False,
                    "degraded": True}

    res = llm_client.call_llm(prompt, system=system, temperature=0.3, scene="aux",
                              model=use_model)
    if not res.get("available"):
        if is_exp:
            return _exp_fallback()
        return {"answer": "（LLM 调用失败，本轮无法生成回答）", "llm_available": False, "degraded": True}
    answer = str(res.get("data") or "").strip()
    return {"answer": answer, "llm_available": True, "degraded": False}

def node_validate(state: ChatState) -> dict:
    answer = state.get("answer") or ""
    cards = state.get("shared_cards") or []
    frags = state.get("fragments") or []
    review = state.get("experience") or {}
    valid_card_ids = {c.get("card_id") for c in cards if c.get("card_id")}
    valid_frag_ids = {f.get("fragment_id") for f in frags if f.get("fragment_id")}
    exp_refs = _experience_references(review) if review else []
    for r in exp_refs:
        if r.get("card_id"):
            valid_card_ids.add(r["card_id"])
        if r.get("fragment_id"):
            valid_frag_ids.add(r["fragment_id"])

    cleaned, uniq, degraded = _validate_citations(answer, valid_card_ids, valid_frag_ids)
    if degraded:
        cleaned = cleaned + "\n（注：本轮引用校验未通过，正文角标已移除，请以末尾参考卡片为准。）"

    card_by_id = {c["card_id"]: c for c in cards}
    frag_by_id = {f["fragment_id"]: f for f in frags}
    exp_by_id = {r.get("card_id") or r.get("fragment_id"): r for r in exp_refs}
    citations: list[dict] = []
    references: list[dict] = []
    for cid in uniq:
        if cid in card_by_id:
            snap = _reference_snapshot(card_by_id[cid])
            citations.append(snap)
            references.append(snap)
        elif cid in frag_by_id:
            snap = _fragment_snapshot(frag_by_id[cid])
            citations.append(snap)
            references.append(snap)
        elif cid in exp_by_id:
            snap = exp_by_id[cid]
            citations.append(snap)
            references.append(snap)
    # 参考卡片列表：即使正文没引用，也把检索到的卡片附上（方案 1）
    for c in cards:
        if not any(r.get("card_id") == c["card_id"] for r in references):
            references.append(_reference_snapshot(c))
    # 经历回顾的贡献卡 / 进展 / 决策 / 阻塞也附上真实引用
    for r in exp_refs:
        key = r.get("card_id") or r.get("fragment_id")
        if not any((x.get("card_id") or x.get("fragment_id")) == key for x in references):
            references.append(r)
    return {"answer": cleaned, "citations": citations,
            "references": references,
            "degraded": bool(state.get("degraded")) or degraded}


def node_persist(state: ChatState) -> dict:
    import conversation_store
    store = conversation_store.get_conversation_store()
    sid = state["session_id"]
    try:
        store.add_message(sid, "user", state["query"])
        store.add_message(sid, "assistant", state.get("answer") or "",
                          cited_cards=state.get("references") or [])
    except Exception:
        pass
    return {}


# ============================================================= 图构建
def build_chat_graph():
    g = StateGraph(ChatState)
    g.add_node("load_history", node_load_history)
    g.add_node("route_intent", node_route_intent)
    g.add_node("rewrite", node_rewrite)
    g.add_node("retrieve", node_retrieve)
    g.add_node("adapt", node_adapt)
    g.add_node("detect", node_detect)
    g.add_node("generate", node_generate)
    g.add_node("validate", node_validate)
    g.add_node("persist", node_persist)
    g.add_edge(START, "load_history")
    g.add_edge("load_history", "route_intent")
    g.add_edge("route_intent", "rewrite")
    g.add_edge("rewrite", "retrieve")
    g.add_edge("retrieve", "adapt")
    g.add_edge("adapt", "detect")
    g.add_edge("detect", "generate")
    g.add_edge("generate", "validate")
    g.add_edge("validate", "persist")
    g.add_edge("persist", END)
    return g.compile()


_graph = None


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_chat_graph()
    return _graph


# ============================================================= 对外入口
def knowledge_chat(
    query: str,
    session_id: Optional[str] = None,
    user_id: str = "",
    k: Optional[int] = None,
    store=None,
    max_classification: str = "L4",
    project_id: str = "",
    stream_handler=None,
    cancel_event=None,
    model: str = "",
    domain: str = "",
) -> dict:
    """对话模式主入口（与 knowledge_answer 并列）。

    Params:
      query: 用户问题。
      session_id: 会话 id；为空自动新建并返回。
      user_id: 调用方 id，用于个人碎片隔离（创新 6）。
      k: 覆盖注入上下文的卡片数（默认取配置 chat_max_cards）。
      store: KnowledgeStore；None 取默认全局库。
      max_classification: 调用方密级上限（L0~L4，默认 L4 不额外限制）；
        超密级卡片不进入检索候选、不注入上下文、不被引用。
      project_id: 选定项目；仅项目成员可用，召回范围限定为该项目的团队经验卡。
      stream_handler: 可选回调，逐 token 接收正文增量（SSE 转发用）。
      cancel_event: 可选 threading.Event，置位后停止继续生成。
      model: 「问经验」页选择的模型 id（须在 model_catalog 内），仅影响回答生成。
    Returns:
      dict: {ok, session_id, answer, branch, conflict, citations, references,
             top_similarity, rewritten_query, degraded, llm_available, meta}
    """
    if store is None:
        from storage import get_store as _get_store
        store = _get_store()
    cfg = get_config(store)
    if not cfg.chat_enable:
        return {"ok": False, "error": "chat_disabled",
                "message": "对话模式已关闭（chat_enable=false）"}
    cfg_dict = cfg.to_dict()
    if k is not None:
        cfg_dict["chat_max_cards"] = int(k)

    # 模型白名单校验：只接受目录内的代表性模型，非法值回落默认
    use_model = (model or "").strip()
    try:
        from mcp_tools.model_catalog import is_supported

        if use_model and not is_supported(use_model):
            use_model = ""
    except Exception:  # noqa: BLE001
        use_model = ""

    project: dict = {}
    project_id = (project_id or "").strip()
    if project_id:
        from project_store import get_project_store

        ps = get_project_store()
        project = ps.get(project_id) or {}
        if not project:
            return {"ok": False, "error": "project_not_found", "message": "项目不存在"}
        if not user_id or not ps.is_member(project_id, user_id):
            return {"ok": False, "error": "project_forbidden",
                    "message": "无权访问该项目（仅项目成员可用）"}

    # 报错智能诊断前置判定：像报错则走独立诊断链路，不进普通对话图
    if cfg.diagnosis_enable and not project_id:
        try:
            from mcp_tools.error_diagnosis import diagnose

            diag = diagnose(query, user_id or "", store, cfg, max_classification,
                            domain=(domain or "").strip().lower())
            if diag:
                try:
                    import conversation_store

                    sess = conversation_store.get_conversation_store().get_or_create_session(
                        session_id, user_id=user_id or "")
                    sid = sess.get("session_id") or session_id or ""
                    store_cv = conversation_store.get_conversation_store()
                    store_cv.add_message(sid, "user", query)
                    store_cv.add_message(sid, "assistant", diag.get("answer") or "",
                                         cited_cards=diag.get("references") or [])
                    diag["session_id"] = sid
                except Exception:  # noqa: BLE001 会话持久化失败不影响诊断
                    diag["session_id"] = session_id or ""
                return diag
        except Exception as exc:  # noqa: BLE001 诊断异常退回普通对话
            logger.warning("报错诊断失败，退回普通对话: %s", exc)

    init: ChatState = {
        "query": (query or "").strip(),
        "session_id": session_id or "",
        "user_id": user_id or "",
        "model": use_model,
        "cfg": cfg_dict,
        "max_classification": (max_classification or "L4"),
        "project_id": project_id,
        "project": project,
        "domain": (domain or "").strip().lower(),
        "history": [],
        "history_summary": "",
        "lock": {},
        "intent": "knowledge",
        "experience": {},
        "needs_clarification": False,
        "intent_message": "",
        "rewritten_query": "",
        "shared_cards": [],
        "fragments": [],
        "top_similarity": 0.0,
        "branch": "",
        "conflict": None,
        "answer": "",
        "citations": [],
        "references": [],
        "degraded": False,
        "llm_available": True,
        "meta": {"store": store, "stream_handler": stream_handler,
                 "cancel_event": cancel_event},
        "error": "",
    }
    try:
        result = get_graph().invoke(init)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "graph_exception", "message": str(e),
                "query": query}

    return {
        "ok": True,
        "session_id": result.get("session_id"),
        "answer": result.get("answer", ""),
        "branch": result.get("branch", ""),
        "intent": result.get("intent", "knowledge"),
        "experience": result.get("experience") or {},
        "conflict": result.get("conflict"),
        "citations": result.get("citations", []),
        "references": result.get("references", []),
        "top_similarity": result.get("top_similarity", 0.0),
        "rewritten_query": result.get("rewritten_query", ""),
        "degraded": bool(result.get("degraded")),
        "llm_available": bool(result.get("llm_available")),
        "project": {"project_id": project_id, "name": project.get("name", "")}
        if project_id else None,
        "meta": {k: v for k, v in (result.get("meta") or {}).items()
                 if k not in ("store", "stream_handler", "cancel_event")},
    }


def chat_lock_solution(session_id: str, solution_cluster: str = "",
                       problem_cluster: str = "") -> dict:
    """创新 1：显式锁定某方案簇（用户说"按 A 继续"时调用），后续轮次优先同簇。"""
    import conversation_store
    store = conversation_store.get_conversation_store()
    if not store.get_session(session_id):
        return {"ok": False, "error": "session_not_found"}
    store.set_lock(session_id, problem_cluster=problem_cluster,
                   solution_cluster=solution_cluster)
    return {"ok": True, "session_id": session_id,
            "locked_solution_cluster": solution_cluster,
            "locked_problem_cluster": problem_cluster}


def chat_list_sessions(user_id: Optional[str] = None, limit: int = 50) -> list[dict]:
    import conversation_store
    return conversation_store.get_conversation_store().list_sessions(user_id=user_id, limit=limit)


def chat_get_messages(session_id: str, limit: Optional[int] = None) -> list[dict]:
    import conversation_store
    return conversation_store.get_conversation_store().get_messages(session_id, limit=limit)
