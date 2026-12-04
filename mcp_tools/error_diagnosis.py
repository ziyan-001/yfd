# -*- coding: utf-8 -*-
"""报错智能诊断：错误签名归一化 → 精准检索 → 未命中时 LLM 推断根因。

设计（《智能增强三件套方案》§五）：
  1. 纯规则归一化错误签名（去时间戳 / 路径 / 行号 / UUID / 哈希 / PID 等）；
  2. 用归一化签名检索 shared 库，达到 diagnosis_hit_threshold 即命中；
  3. 命中 → 复用 adapt_cards_to_context 给适配建议；
  4. 未命中 → LLM 结构化推断可能原因 + 二次检索，弱命中时提议存草稿卡；
  5. 全链路写 query_events（scene=diagnosis），未命中进入缺口闭环；
  6. 同一签名 24h 内不重复提议存卡（复用 gap 去重窗口）。

LLM 不可用只做步骤 1+2，不阻塞、不编造。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

from pydantic import BaseModel, Field

import llm_client
from mcp_tools.search import knowledge_search_ex
from mcp_tools.search_config import SearchConfig
from mcp_tools.visibility import filter_by_classification

# ============================================================= 识别
_SIGNAL_PATTERNS = [
    re.compile(r"traceback \(most recent call last\)", re.I),
    re.compile(r"\b[A-Za-z_][\w.]*(?:Error|Exception|Warning)\b"),
    re.compile(r"\bat\s+[\w.$<>]+\([^)]*\)"),              # Java 栈帧
    re.compile(r'File\s+"[^"]+",\s+line\s+\d+'),           # Python 栈帧
    re.compile(r"(?m)^\s+at\s+[\w.$]+"),                   # JS / Java 缩进栈帧
    re.compile(r"\b(?:HTTP|status(?:\s*code)?)\s*[:=]?\s*[45]\d{2}\b", re.I),
    re.compile(r"\b(?:panic|fatal|segmentation fault|core dumped)\b", re.I),
    re.compile(r"\berrno\s*[:=]?\s*-?\d+", re.I),
    re.compile(r"\b(?:timeout|timed out|connection refused|no such file)\b", re.I),
]


def looks_like_error(text: str, min_chars: int = 40, max_chars: int = 4000) -> bool:
    """规则判定输入是否像报错/日志：避免把普通提问误送进诊断分支。"""
    raw = (text or "").strip()
    if len(raw) < max(1, int(min_chars)):
        return False
    sample = raw[: max(1000, int(max_chars))]
    hits = [bool(p.search(sample)) for p in _SIGNAL_PATTERNS]
    score = sum(1 for h in hits if h)
    traceback = hits[0]
    exception = hits[1]
    if traceback:
        return True
    if exception and score >= 2:
        return True
    return score >= 3


# ============================================================= 归一化
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_DATE_RE = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{16,}\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s:;\"']+")
_UNIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)*[\w.\-]+")
_LINE_RE = re.compile(r"\bline\s+\d+\b|\bL\d{2,}\b", re.I)
_PID_RE = re.compile(r"\b(?:pid|tid|thread)\s*[:=#]?\s*\d+\b", re.I)
_LONG_NUM_RE = re.compile(r"\b\d{6,}\b")
_WS_RE = re.compile(r"[ \t]+")
_BLANK_RE = re.compile(r"\n{2,}")

_STOP = {
    "the", "and", "for", "from", "with", "this", "that", "error", "exception",
    "warning", "line", "file", "traceback", "most", "recent", "call", "last",
    "java", "python", "node", "internal", "module", "import", "class", "function",
    "at", "in", "on", "of", "to", "is", "not", "null", "none", "true", "false",
    "host", "port", "url", "code", "status", "request", "response", "client",
    "server", "pool", "connect", "connection", "timeout", "retries", "retry",
    "exceeded", "max", "min", "data", "value", "type", "name", "path", "run",
    "handle", "process", "main", "app", "api", "http", "https", "json", "string",
    "object", "list", "dict", "result", "failed", "failure", "cause", "caused",
    "see", "above", "below", "details", "message", "unknown", "unexpected",
}


def normalize_error_signature(text: str, max_chars: int = 4000) -> dict[str, Any]:
    """错误签名归一化：去噪后提取 error_type / 关键标识符 / 消息主体。

    Returns:
      {raw, normalized_text, error_type, identifiers, message, query, signature}
    """
    raw = (text or "").strip()[: max(100, int(max_chars))]
    s = raw
    for pat in (_TS_RE, _DATE_RE, _UUID_RE, _HEX_RE, _IP_RE, _WIN_PATH_RE,
                _UNIX_PATH_RE, _LINE_RE, _PID_RE, _LONG_NUM_RE):
        s = pat.sub(" ", s)
    s = _WS_RE.sub(" ", s)
    s = _BLANK_RE.sub("\n", s).strip()

    m = re.search(r"\b([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning))\b", s)
    error_type = m.group(1) if m else "UnknownError"

    # 关键标识符：类名 / 模块名 / 配置项（优先含点号或驼峰的 token）
    tokens: list[str] = []
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_.]{2,}", s):
        low = tok.lower()
        if low in _STOP or len(tok) > 60 or tok == error_type:
            continue
        if tok not in tokens:
            tokens.append(tok)
    tokens.sort(key=lambda t: (0 if ("." in t or any(c.isupper() for c in t[1:])) else 1, -len(t)))
    identifiers = tokens[:8]

    message = ""
    for line in s.splitlines():
        line = line.strip()
        if line and error_type in line:
            message = line[:200]
            break
    if not message:
        for line in reversed(s.splitlines()):
            line = line.strip()
            if not line:
                continue
            if re.search(r"error|exception|failed|失败|异常", line, re.I):
                message = line[:200]
                break
    if not message:
        lines = [x.strip() for x in s.splitlines() if x.strip()]
        message = (lines[-1] if lines else "")[:200]

    query = " ".join([error_type] + identifiers[:6] + ([message[:120]] if message else []))
    signature = hashlib.sha1(query.encode("utf-8")).hexdigest()[:16] if query else ""
    return {
        "raw": raw,
        "normalized_text": s[:1200],
        "error_type": error_type,
        "identifiers": identifiers,
        "message": message,
        "query": query,
        "signature": signature,
    }


# ============================================================= LLM 根因推断
class LikelyCause(BaseModel):
    cause: str = Field(description="可能原因，一句话")
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class DiagnosisInference(BaseModel):
    likely_causes: list[LikelyCause] = Field(default_factory=list)
    related_topics: list[str] = Field(default_factory=list, description="用于二次检索的主题词")
    suggested_queries: list[str] = Field(default_factory=list, description="建议用户补充的信息")
    is_novel: bool = Field(default=False, description="是否像知识库未记录的新问题")


def _infer_causes(norm: dict, max_classification: str) -> Optional[DiagnosisInference]:
    if not llm_client.is_configured():
        return None
    prompt = (
        "你是资深故障诊断专家。根据下面的报错信息推断可能根因，供知识库检索与用户排查参考。\n"
        "要求：causes 按可能性降序，最多 4 条；related_topics 是可检索的技术主题词（如 Redis、NPE、连接池）；"
        "suggested_queries 是建议用户补充的环境/版本/操作信息；is_novel 表示是否像知识库中罕见的新问题。"
        "不要编造不存在的日志内容。\n\n"
        f"错误类型：{norm['error_type']}\n"
        f"关键标识符：{', '.join(norm['identifiers'][:10])}\n"
        f"错误消息：{norm['message']}\n"
        f"归一化文本：\n{norm['normalized_text']}"
    )
    try:
        res = llm_client.call_llm(
            prompt, response_schema=DiagnosisInference,
            system="你是严格保守的故障诊断助手，只输出结构化 JSON。",
            temperature=0.1, scene="aux",
        )
    except Exception:
        return None
    if not res.get("available"):
        return None
    data = res.get("data")
    return data if isinstance(data, DiagnosisInference) else None


# ============================================================= 检索与渲染
def _search_config(cfg: SearchConfig) -> SearchConfig:
    return SearchConfig.from_dict(
        {**cfg.to_dict(), "search_rewrite_mode": "off", "enable_query_rewrite": False})


def _error_hit(cards: list[dict], norm: dict, threshold: float) -> bool:
    """命中判定：相关度达阈值，或错误类型/具体标识符在标题与标签中确定性命中。

    只认 error_type 与“技术形态”标识符（含点号/下划线/驼峰），避免 timeout、
    max 等通用词把无关卡片误判为命中。
    """
    if not cards:
        return False
    top = max([float(c.get("similarity") or 0.0) for c in cards], default=0.0)
    if top >= threshold:
        return True
    terms: list[str] = []
    et = (norm.get("error_type") or "").strip()
    if et and et != "UnknownError":
        terms.append(et.lower())
        short = et.rsplit(".", 1)[-1]
        if short.lower() != et.lower():
            terms.append(short.lower())
    for t in norm.get("identifiers") or []:
        if len(t) >= 5 and ("." in t or "_" in t or any(c.isupper() for c in t[1:])):
            terms.append(t.lower())
    if not terms:
        return False
    for c in cards:
        text = " ".join([
            str(c.get("question") or ""), str(c.get("question_norm") or ""),
            " ".join(str(t) for t in (c.get("tags") or [])),
        ]).lower()
        matched = sum(1 for t in terms if t in text)
        if matched >= 2:
            return True
        if any(t == terms[0] for t in terms) and matched >= 1 and len(terms) == 1:
            return True
    return False


def _snapshot(card: dict) -> dict:
    return {
        "kind": "card",
        "card_id": card.get("card_id"),
        "question": card.get("question"),
        "similarity": round(float(card.get("similarity") or 0.0), 4),
        "confidence": round(float(card.get("confidence") or 0.0), 4),
        "authority_level": card.get("authority_level"),
        "disputed": bool(card.get("disputed")),
        "verify_count": int(card.get("verify_count") or 0),
        "source_name": card.get("source_name"),
        "source_url": card.get("source_url"),
        "classification": card.get("classification"),
        "adaptation": card.get("adaptation") or {},
        "confidence_label": "📜公开经验",
    }


def _render_hit(norm: dict, cards: list[dict]) -> str:
    lines = [f"检测到报错类型：{norm['error_type']}（签名 {norm['signature']}）。",
             f"在知识库中命中 {len(cards)} 条相关经验：", ""]
    for i, c in enumerate(cards[:5], 1):
        lines.append(f"{i}. [{c.get('card_id')}] {c.get('question')}")
        a = c.get("adaptation") or {}
        if a.get("applies") in ("no", "partial"):
            label = "不适用" if a["applies"] == "no" else "部分适用"
            note = "；".join(a.get("mismatch_notes") or [])
            hint = a.get("adapted_hint") or ""
            extra = f"（{note}）" if note else ""
            lines.append(f"   注意：可能{label}{extra}" + (f"；建议：{hint}" if hint else ""))
    lines.append("")
    lines.append("可点开参考卡片查看完整步骤；若仍无法解决，可补充堆栈与复现步骤。")
    return "\n".join(lines)


def _render_miss(norm: dict, inference: Optional[DiagnosisInference],
                 related: list[dict], proposal_allowed: bool,
                 degraded: bool) -> str:
    lines = [f"未找到与报错签名「{norm['error_type']}」匹配的既有经验。"]
    if degraded:
        lines.append("（LLM 未配置，本轮仅做规则归一化与检索，跳过根因推断。）")
    if inference and inference.likely_causes:
        lines.append("")
        lines.append("可能原因（按可能性排序）：")
        for i, c in enumerate(inference.likely_causes[:4], 1):
            lines.append(f"{i}. {c.cause}（置信 {round(float(c.confidence) * 100)}%）")
    if related:
        lines.append("")
        lines.append("相关经验参考：")
        for c in related[:5]:
            lines.append(f"- [{c.get('card_id')}] {c.get('question')}")
    if inference and inference.suggested_queries:
        lines.append("")
        lines.append("建议补充信息：" + "；".join(inference.suggested_queries[:4]))
    if proposal_allowed:
        lines.append("")
        lines.append("这看起来是知识库未记录的问题，要存成草稿卡吗？"
                     "确认后我会把问题与现象预填到补卡页。")
    return "\n".join(lines)


def diagnose(
    query: str,
    user_id: str,
    store=None,
    cfg: Optional[SearchConfig] = None,
    max_classification: str = "L4",
    domain: str = "",
) -> Optional[dict]:
    """诊断入口：像报错则执行完整诊断，否则返回 None（调用方退回普通对话）。"""
    if cfg is None:
        from mcp_tools.search_config import get_config

        cfg = get_config(store)
    if not cfg.diagnosis_enable:
        return None
    min_chars = int(getattr(cfg, "diagnosis_min_chars", 40) or 40)
    max_chars = int(getattr(cfg, "diagnosis_max_input_chars", 4000) or 4000)
    raw = (query or "").strip()
    if not looks_like_error(raw, min_chars=min_chars, max_chars=max_chars):
        return None

    norm = normalize_error_signature(raw, max_chars=max_chars)
    uid = (user_id or "").strip()
    search_cfg = _search_config(cfg)
    threshold = float(getattr(cfg, "diagnosis_hit_threshold", 0.62) or 0.62)

    # ---- 步骤 2：命中检索 ----
    try:
        cards = knowledge_search_ex(
            norm["query"], k=5, config=search_cfg, store=store, library="shared",
            domain=domain or None)
    except Exception:
        cards = []
    cards = filter_by_classification(cards, max_classification)
    top_rel = max([float(c.get("similarity") or 0.0) for c in cards], default=0.0)
    hit = _error_hit(cards, norm, threshold)

    # ---- 命中：适配 + 曝光 + 事件 ----
    if hit:
        try:
            from mcp_tools.card_adapt import adapt_cards_to_context
            from mcp_tools.context_collect import build_adapt_context

            adapted = adapt_cards_to_context(
                cards, build_adapt_context(uid, {}, store),
                enabled=bool(cfg.chat_enable_adapt),
                max_cards=int(cfg.chat_adapt_max_cards),
            )
        except Exception:
            adapted = cards
        try:
            from exposure_store import get_exposure_store

            get_exposure_store().record_exposure(
                uid, [c.get("card_id") for c in adapted if c.get("card_id")], "diagnosis")
        except Exception:
            pass
        _record(uid, raw, top_rel, len(adapted),
                [{"t": "error_diagnosis", "w": 1.0}, {"t": "hit", "w": 1.0}])
        refs = [_snapshot(c) for c in adapted[:5]]
        return {
            "ok": True, "branch": "diagnosis", "intent": "knowledge",
            "answer": _render_hit(norm, refs),
            "citations": refs, "references": refs, "conflict": None,
            "experience": {}, "top_similarity": round(top_rel, 4),
            "rewritten_query": norm["query"], "degraded": False, "llm_available": True,
            "diagnosis": {
                "hit": True, "error_type": norm["error_type"],
                "signature": norm["signature"], "query": norm["query"],
            },
            "meta": {"mode": "diagnosis"},
        }

    # ---- 步骤 3/4：未命中 → LLM 推断 + 二次检索 ----
    degraded = not llm_client.is_configured()
    inference: Optional[DiagnosisInference] = None
    if bool(getattr(cfg, "diagnosis_llm_infer", True)) and not degraded:
        inference = _infer_causes(norm, max_classification)

    related: list[dict] = []
    topics = []
    if inference:
        topics = [t for t in inference.related_topics if t][:2]
    if not topics:
        topics = norm["identifiers"][:2]
    for topic in topics:
        try:
            hits = knowledge_search_ex(topic, k=3, config=search_cfg,
                                       store=store, library="shared",
                                       domain=domain or None)
            related.extend(hits)
        except Exception:
            continue
    seen: set[str] = set()
    deduped: list[dict] = []
    for c in related:
        cid = c.get("card_id")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        deduped.append(c)
    deduped = filter_by_classification(deduped, max_classification)[:5]

    # 提议去重：同签名 24h 内不重复提议存卡
    proposal_allowed = True
    if uid:
        try:
            from gap_service import signature_of
            from gap_store import get_gap_store

            proposal_allowed = not get_gap_store().has_event_since(
                uid, signature_of(raw), 86400)
        except Exception:
            proposal_allowed = True

    tags = [{"t": "error_diagnosis", "w": 1.0}, {"t": "miss", "w": 1.0}]
    if inference:
        tags.append({"t": "llm_inferred", "w": 1.0})
    _record(uid, raw, top_rel, len(deduped), tags)

    answer = _render_miss(norm, inference, deduped, proposal_allowed, degraded)
    refs = [_snapshot(c) for c in deduped]
    draft = {
        "question": norm["normalized_text"][:300] or norm["message"],
        "raw_error": norm["raw"][:2000],
        "error_type": norm["error_type"],
        "likely_causes": [c.cause for c in (inference.likely_causes if inference else [])],
        "tags": ["error", norm["error_type"].lower()],
        "from": "error_diagnosis",
    }
    return {
        "ok": True, "branch": "diagnosis", "intent": "knowledge",
        "answer": answer, "citations": refs, "references": refs,
        "conflict": None, "experience": {},
        "top_similarity": round(top_rel, 4),
        "rewritten_query": norm["query"],
        "degraded": bool(degraded), "llm_available": not degraded,
        "diagnosis": {
            "hit": False, "error_type": norm["error_type"],
            "signature": norm["signature"], "query": norm["query"],
            "likely_causes": [
                {"cause": c.cause, "confidence": round(float(c.confidence), 3)}
                for c in (inference.likely_causes if inference else [])
            ],
            "related_topics": topics,
            "suggested_queries": list(inference.suggested_queries) if inference else [],
            "is_novel": bool(inference.is_novel) if inference else True,
            "proposal_allowed": bool(proposal_allowed),
            "draft": draft if proposal_allowed else None,
        },
        "meta": {"mode": "diagnosis"},
    }


def _record(user_id: str, query: str, top_rel: float, cited: int,
            tags: list[dict]) -> None:
    """异步写 query_events，失败不影响诊断结果。"""
    if not user_id:
        return
    try:
        import threading

        from gap_service import record_query as _rq

        threading.Thread(
            target=lambda: _rq("diagnosis", query, user_id, top_relevance=top_rel,
                               cited_count=cited, extra_tags=tags),
            daemon=True,
        ).start()
    except Exception:
        pass
