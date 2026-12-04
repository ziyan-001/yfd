# -*- coding: utf-8 -*-
"""template_extract：对高结构匹配度的 QA 条目直接规则成卡，零 LLM 调用。

对齐《审核Agent方案》§7.2：爬取的论坛 QA 带 frontmatter（question/accepted/answer_score/tags），
正文固定「## 问题 / ## 答案」两段。匹配度高于阈值直出成卡，残缺者下沉 LLM。

输入 raw_text 为含 frontmatter 的完整 markdown（爬虫产出格式）。
"""
from __future__ import annotations

import re
from typing import Optional

from models import TemplateCardDraft

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_HEADING_Q = re.compile(r"^##\s*问题\s*$", re.M)
_HEADING_A = re.compile(r"^##\s*答案\s*$", re.M)
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_ORDERED_ITEM = re.compile(r"^\s*(?:\d+[\.、)]|[-*+]|[①②③④⑤⑥⑦⑧⑨⑩●•])\s*(.+)$")
_STEP_SENTENCE = re.compile(r"(?:步骤|首先|然后|接着|最后|需要|应|可以)\s*[:：]?\s*(.+?)(?=[。！？\n]|$)")

# ---------------------------------------------------------------- 要点质量标准
# 分层重建三处共用同一口径：规则提取、LLM 兜底产出、质量门禁。
POINT_MIN_LEN = 10
POINT_MAX_LEN = 80
POINT_MAX_COUNT = 6

_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL_RE = re.compile(r"https?://|www\.", re.I)
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_MD_TABLE_RE = re.compile(r"^\s*\|")
_MD_EMPHASIS_RE = re.compile(r"\*\*|~~|`")
_CODEISH_RE = re.compile(
    r"[{};]|=>|->|==|!=|<=|>=|"
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)\b|"
    r"\s=\s|<[A-Za-z/]|(?<![A-Za-z])#"
)
_CODE_START_RE = re.compile(
    r"^(?:for|if|else|elif|while|with|def|class|import|from|return|print|try|"
    r"except|SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|function|const|let|"
    r"var|using|namespace)\b",
    re.I,
)
_BAD_START = ("的是", "的话", "了", "，", "。", "、", "；", "：", "）", ")", "」", "』",
              "】", "]", "的", "并且", "而且", "但是", "所以", "因此", "其中")
_BAD_END_CHARS = "的了和与及把被对于在从将因为而但并且，、；：:）)]】」』》"
_LEAD_IN_RE = re.compile(r"(?:以下|下面|如下).{0,6}(?:资源|帮助|步骤|内容|方式|方法)|"
                         r"内容如下|配置如下|代码如下|方法如下|步骤如下|方案如下|如下|"
                         r"有用的资源|进一步(?:的)?帮助")
_REFERENCE_RE = re.compile(r"(?:视频|网址|链接|参考资料|参考文献|资源)\s*[:：]")
_REFERENCE_START_RE = re.compile(r"^(?:详见|参见|参考|附)\s*[:：\s]?|^见\s*(?:下|上)")
_LEAD_IN_END_RE = re.compile(r"(?:如下|见下|见上)[。；;]?$")
_TABLE_NOISE_RE = re.compile(r"-{3,}|={3,}|_{3,}")
_CHATTER_RE = re.compile(r"没弄过|都行|我觉得|个人认为|不一定对|仅供参考|我也不知道|你懂的")
_OUTPUT_START_RE = re.compile(r"^(?:输出|结果|打印|返回|日志|报错)\s*[:：]")
_BOILERPLATE_RE = re.compile(
    r"如果你(?:还)?有(?:任何)?(?:进一步|其他)?的?(?:问题|疑问)|请(?:随时)?告诉我|"
    r"希望对(?:你)?有(?:所)?帮助|欢迎(?:继续)?(?:提问|交流)|如需(?:要)?(?:更多|进一步)|"
    r"以上(?:就是|是)全部|希望(?:能|可以)?帮到你"
)
_BRACKET_PAIRS = {"（": "）", "(": ")", "【": "】", "[": "]", "「": "」", "《": "》"}

# 结构直出阈值（字段完整度）
DEFAULT_MIN_CONFIDENCE = 0.5


def _parse_frontmatter(text: str) -> dict:
    m = _FM_RE.match(text)
    if not m:
        return {}
    try:
        import yaml

        return yaml.safe_load(m.group(1)) or {}
    except Exception:
        # yaml 解析失败时退化为逐行 key: value 解析
        data: dict = {}
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
        return data


def _strip_frontmatter(text: str) -> str:
    return _FM_RE.sub("", text, count=1)


def _split_section(body: str, heading_re: re.Pattern, next_heading_re: re.Pattern | None) -> str:
    m = heading_re.search(body)
    if not m:
        return ""
    start = m.end()
    end = len(body)
    if next_heading_re:
        nxt = next_heading_re.search(body, start)
        if nxt:
            end = nxt.start()
    return body[start:end].strip()


def _norm_point(point: str) -> str:
    """去空白、去列表编号/项目符号、去首尾引号。"""
    p = re.sub(r"\s+", " ", point or "").strip()
    p = re.sub(r"^(?:\d+[\.、),，]|[-*+]|[①②③④⑤⑥⑦⑧⑨⑩])\s*", "", p)
    return p.strip(" \t\"'“”‘’")


def assess_point(point: str) -> Optional[str]:
    """单条要点质检：合格返回 None，否则返回缺陷原因（便于聚合统计）。"""
    p = _norm_point(point)
    if not p:
        return "empty"
    for left, right in _BRACKET_PAIRS.items():
        if p.count(left) != p.count(right):
            return "unbalanced_bracket"
    depth = 0
    for ch in p:
        if ch in "“‘":
            depth += 1
        elif ch in "”’":
            if depth == 0:
                return "unbalanced_quote"
            depth -= 1
    if depth:
        return "unbalanced_quote"
    if _URL_RE.search(p):
        return "url"
    if _MD_HEADING_RE.match(p) or _MD_TABLE_RE.match(p) or _MD_EMPHASIS_RE.search(p):
        return "markdown"
    if _TABLE_NOISE_RE.search(p):
        return "table_noise"
    if _LEAD_IN_RE.search(p) or _LEAD_IN_END_RE.search(p):
        return "lead_in"
    if _REFERENCE_RE.search(p) or _REFERENCE_START_RE.match(p):
        return "reference"
    if _OUTPUT_START_RE.match(p):
        return "artifact"
    if p.endswith(("网址", "链接")):
        return "reference"
    if _BOILERPLATE_RE.search(p):
        return "boilerplate"
    if _CHATTER_RE.search(p):
        return "chatter"
    if _CODEISH_RE.search(p) or _CODE_START_RE.match(p):
        return "code"
    if len(p) < POINT_MIN_LEN:
        return "too_short"
    if len(p) > POINT_MAX_LEN:
        return "too_long"
    if not p.startswith("了解") and p.startswith(_BAD_START):
        return "bad_start"
    if p[-1] in _BAD_END_CHARS:
        return "truncated_end"
    if not re.search(r"[\u4e00-\u9fa5]", p):
        return "no_cjk"
    return None


def assess_key_points(points: list[str]) -> dict:
    """卡片级要点质检：返回缺陷清单、质量分与是否可接受。

    acceptable = 至少 1 条且无任何缺陷；只有 1 条合格要点时标记 thin（内容稀薄但可用）。
    """
    pts = [_norm_point(p) for p in (points or []) if _norm_point(p)]
    defects: list[dict] = []
    seen: set[str] = set()
    for i, p in enumerate(pts):
        reason = assess_point(p)
        key = re.sub(r"[\s\W_]+", "", p.lower())
        if key in seen:
            reason = reason or "duplicate"
        seen.add(key)
        if reason:
            defects.append({"index": i, "point": p, "reason": reason})
    bad_idx = {d["index"] for d in defects}
    clean = [p for i, p in enumerate(pts) if i not in bad_idx]
    total = len(pts)
    return {
        "points": pts,
        "clean_points": clean,
        "defects": defects,
        "total": total,
        "clean_count": len(clean),
        "quality": round(len(clean) / total, 3) if total else 0.0,
        "acceptable": total >= 1 and not defects,
        "thin": total == 1 and not defects,
    }


def extract_key_points(solution: str, question: str = "") -> list[str]:
    """从答案正文抽取要点：先取规整的列表项，不足时补陈述句；不合格候选一律丢弃。

    与旧实现的关键差异：不再把整段代码当要点、不再硬截断、不再从半句起始，
    抽不出合格要点就返回空（交由 LLM 兜底或标记待整理），而不是塞坏数据。
    """
    if not solution or not solution.strip():
        return []
    prose = _IMAGE_RE.sub("", solution)
    prose = _LINK_RE.sub(r"\1", prose)
    prose = _CODE_BLOCK.sub("\n", prose)

    ordered: list[str] = []
    sentences: list[str] = []
    for line in prose.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _ORDERED_ITEM.match(stripped)
        if m:
            item = m.group(1).strip()
            if assess_point(item) is None:
                ordered.append(_norm_point(item))
            continue
        if _MD_HEADING_RE.match(stripped) or _MD_TABLE_RE.match(stripped):
            continue
        for sent in re.split(r"(?<=[。！？；!?;])\s*", stripped):
            sent = sent.strip()
            if not sent or sent.endswith(("：", ":", "？", "?")):
                continue
            if assess_point(sent) is None:
                sentences.append(_norm_point(sent))

    pool = ordered if len(ordered) >= 2 else ordered + sentences
    result: list[str] = []
    seen: set[str] = set()
    for p in pool:
        key = re.sub(r"[\s\W_]+", "", p.lower())
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
        if len(result) >= POINT_MAX_COUNT:
            break
    return result


def _extract_key_points(solution: str, question: str) -> list[str]:
    """兼容旧调用：等价于 extract_key_points。"""
    return extract_key_points(solution, question)


def template_extract(raw_text: str, min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> TemplateCardDraft:
    """解析含 frontmatter 的 QA markdown，输出卡片草稿 + 结构匹配置信度。"""
    fm = _parse_frontmatter(raw_text)
    body = _strip_frontmatter(raw_text)

    question = (fm.get("question") or "").strip()
    q_section = _split_section(body, _HEADING_Q, _HEADING_A)
    if not question and q_section:
        question = q_section.strip().split("\n", 1)[0].strip()
    solution = _split_section(body, _HEADING_A, None)

    accepted = fm.get("accepted")
    answer_score = fm.get("answer_score")
    tags = fm.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]

    draft = TemplateCardDraft(
        question=question,
        solution=solution,
        key_points=_extract_key_points(solution, question),
        source_url=str(fm.get("source_url") or ""),
        source_name=str(fm.get("source_name") or ""),
        tags=list(tags)[:10],
        accepted=accepted if isinstance(accepted, bool) else None,
        answer_score=float(answer_score) if isinstance(answer_score, (int, float)) else None,
    )

    # 结构匹配置信度 = 关键字段完整度（要点需通过质量门禁才计分）
    checks = [bool(draft.question), bool(draft.solution), bool(draft.source_url),
              draft.accepted is not None, assess_key_points(draft.key_points)["acceptable"]]
    draft.structure_confidence = round(sum(checks) / len(checks), 3)
    draft.extracted = draft.structure_confidence >= min_confidence

    # 权威初判基线分（§7.2）：accepted 或高赞给较高基线
    base = 0.5
    if draft.accepted is True:
        base += 0.3
    if draft.answer_score and draft.answer_score > 0:
        base += min(0.2, draft.answer_score / 100.0)
    draft.baseline_score = round(min(1.0, base), 3)
    return draft
