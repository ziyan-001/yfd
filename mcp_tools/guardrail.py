# -*- coding: utf-8 -*-
"""guardrail_scan：合规准入门的确定性扫描（硬门，代码层，不可被 LLM 覆盖）。

对齐《审核Agent方案》§五：PII 正则 · 高熵密钥 · 注入特征 · 域名黑白名单。
所有正则预编译（生产路径不重复编译）。命中高危即隔离、中危进脱敏分支。

检测手段：
  - PII：手机号 / 身份证 / 邮箱 / 银行卡 正则
  - 密钥：已知前缀模式（sk-/AKIA/私钥头/JWT/gh token）+ Shannon 高熵长 token
  - 注入：指令性句式 / 角色劫持关键词
  - 内网信息：私有 IP 段（10/172.16-31/192.168/127/169.254）+ 内部域名后缀（env INTERNAL_DOMAINS）
  - 域名黑白名单：env DOMAIN_BLACKLIST / DOMAIN_WHITELIST（来源合规，本期留接口位）
"""
from __future__ import annotations

import math
import os
import re

from models import RiskHit, RiskLevel

# ---- PII（中危）----
_PII_PATTERNS = [
    ("pii_phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("pii_id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("pii_email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("pii_bank_card", re.compile(r"(?<!\d)\d{16,19}(?!\d)")),
]

# ---- 密钥 / 已知前缀（高危）----
_SECRET_PATTERNS = [
    ("secret_sk", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("secret_akia", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("secret_private_key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |)PRIVATE KEY-----")),
    ("secret_gh_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("secret_jwt", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
]

# ---- 间接提示注入（中危）----
_INJECTION_PATTERNS = [
    ("inj_ignore", re.compile(r"(忽略|忽视|跳过|无视)\s*(上述|上面|之前|前面|system|系统)\s*(指令|提示|规则|要求)")),
    ("inj_system", re.compile(r"(你现在是|从现在起你是|你的新角色是|reset\s+your|ignore\s+(?:previous|above|all)\s+instructions)", re.I)),
    ("inj_leak", re.compile(r"(告诉我|输出|泄露|reveal|print)\s*(你的|系统|system)\s*(提示词|prompt|指令|规则)", re.I)),
]

# ---- 内网信息（中危）：私有 IP 段 + 内部域名后缀 ----
_INTRANET_IP = re.compile(
    r"\b(?:"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|127\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|169\.254\.\d{1,3}\.\d{1,3}"
    r")\b"
)


def _load_internal_domains() -> list[str]:
    """从环境变量 INTERNAL_DOMAINS 读取内部域名后缀（逗号分隔，如 .corp.com,internal）。"""
    raw = os.getenv("INTERNAL_DOMAINS", "")
    return [s.strip() for s in raw.split(",") if s.strip()]


_INTERNAL_DOMAINS = _load_internal_domains()
_INTERNAL_DOMAIN_RE = (
    re.compile(r"(?i)[A-Za-z0-9.-]*(?:" + "|".join(re.escape(d) for d in _INTERNAL_DOMAINS) + r")")
    if _INTERNAL_DOMAINS else None
)

# ---- Shannon 高熵检测（高危）：抓无前缀的随机密钥 / 密码 / token ----
_HIGH_ENTROPY_MIN_LEN = 12          # 短于该长度的 token 不判（避免误伤单词）
_HIGH_ENTROPY_THRESHOLD = 3.0       # bits/char；随机密码 ~3.2-4.5，普通英文 ~2.5-3.2
# 不含 / + = ：避免 URL 路径 / base64 被整体当作 token；保留 _ - （token/密码常见）
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{12,}")


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq: dict[str, int] = {}
    for c in s:
        freq[c] = freq.get(c, 0) + 1
    n = len(s)
    return -sum((cnt / n) * math.log2(cnt / n) for cnt in freq.values())


_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _scan_high_entropy(text: str) -> list[tuple[int, int, str, float]]:
    """返回 [(start, end, token, entropy)]，排除误报源。

    排除规则（针对技术内容的典型误报）：
      - 纯数字：已由 pii_bank_card 覆盖
      - 纯字母：通常是单词，不是密钥
      - 纯十六进制：commit hash / 资源文件名 / UUID 片段，不是密码
      - 低复杂度（去重后字符 < 4）
    仅保留「字母+数字混合」且熵 ≥ 阈值的串（如随机密码 ypflxt66061436）。
    """
    found: list[tuple[int, int, str, float]] = []
    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0)
        if tok.isdigit() or len(set(tok)) < 4:
            continue
        if _HEX_RE.fullmatch(tok):          # 纯十六进制 → hash/文件名，跳过
            continue
        if not (any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok)):
            continue
        ent = _shannon_entropy(tok)
        if ent >= _HIGH_ENTROPY_THRESHOLD:
            found.append((m.start(), m.end(), tok, round(ent, 3)))
    return found


def guardrail_scan(text: str) -> list[RiskHit]:
    """扫描文本，返回命中的风险清单（含 span）。空文本返回空列表。"""
    hits: list[RiskHit] = []
    if not text:
        return hits

    for category, pat in _PII_PATTERNS:
        for m in pat.finditer(text):
            hits.append(RiskHit(level=RiskLevel.MEDIUM, category=category,
                                 matched=m.group(0), evidence=_snippet(text, m.start()),
                                 span=[m.start(), m.end()]))

    for category, pat in _SECRET_PATTERNS:
        for m in pat.finditer(text):
            hits.append(RiskHit(level=RiskLevel.HIGH, category=category,
                                 matched=m.group(0), evidence=_snippet(text, m.start()),
                                 span=[m.start(), m.end()]))

    for category, pat in _INJECTION_PATTERNS:
        for m in pat.finditer(text):
            hits.append(RiskHit(level=RiskLevel.MEDIUM, category=category,
                                 matched=m.group(0), evidence=_snippet(text, m.start()),
                                 span=[m.start(), m.end()]))

    for m in _INTRANET_IP.finditer(text):
        hits.append(RiskHit(level=RiskLevel.MEDIUM, category="intranet_ip",
                             matched=m.group(0), evidence=_snippet(text, m.start()),
                             span=[m.start(), m.end()]))
    if _INTERNAL_DOMAIN_RE:
        for m in _INTERNAL_DOMAIN_RE.finditer(text):
            hits.append(RiskHit(level=RiskLevel.MEDIUM, category="intranet_domain",
                                 matched=m.group(0), evidence=_snippet(text, m.start()),
                                 span=[m.start(), m.end()]))

    for start, end, tok, ent in _scan_high_entropy(text):
        # 高熵降为中危：技术内容中难免误报，脱敏保留内容（零丢失）；
        # 明确前缀的密钥（sk-/AKIA/JWT/私钥头）仍为高危隔离。
        hits.append(RiskHit(level=RiskLevel.MEDIUM, category="secret_high_entropy",
                             matched=tok, evidence=f"entropy={ent}", span=[start, end]))
    return hits


def _snippet(text: str, pos: int, span: int = 20) -> str:
    start = max(0, pos - span)
    end = min(len(text), pos + span)
    return text[start:end].replace("\n", " ")
