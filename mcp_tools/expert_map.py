# -*- coding: utf-8 -*-
"""专家地图：离线画像 / 评分 / 检索 / 求助路由。

对齐《专家地图设计方案》：
  - §5 证据权重 + 时间衰减 + 贝叶斯平滑 + 路由分数
  - §4 画像分层生成（确定性抽取 → 统计汇总 → 证据绑定的叙述，不编造）
  - §6 隐私：默认私密、可见范围、匿名、字段级控制、求助转达
  - §8 离线构建与增量重算；§9 工具接口

数据来源：user_profiles（先验）、projects / project_members（责任）、
三库 cards（贡献 / 解决 / 验证）、fragments（个人经历聚合）、daily_reports（间接贡献）。

隐私纪律：
  - 个人碎片原文不进入画像（只参与聚合计数）；
  - 代表案例只取非个人库卡片（team / shared），个人库卡片不展示原文；
  - 未同意（profile_status != published）、离职、长期不活跃者不进入检索。
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from typing import Optional

from expert_store import get_expert_store
from project_store import get_project_store
from storage import get_store as get_card_store
from user_profile_store import get_user_profile_store

# --------------------------------------------------------------- 主题词表
# canonical → [别名]；检索与标签归一共用，合并后别名仍可命中。
TOPIC_ALIASES: dict[str, list[str]] = {
    "熔断": ["断路器", "熔断器", "circuit breaker", "熔断降级", "熔断灰度"],
    "限流降级": ["限流", "流量控制", "限流熔断", "降级策略"],
    "服务降级": ["服务降级", "优雅降级"],
    "连接池": ["连接池治理", "池化", "connection pool", "连接池调优"],
    "缓存穿透": ["缓存击穿", "缓存雪崩", "多级缓存"],
    "分库分表": ["水平拆分", "分片", "sharding", "分片键", "分库"],
    "幂等与防重": ["幂等", "防重", "重复请求", "幂等防重"],
    "消息队列削峰": ["削峰填谷", "消息队列", "kafka", "rocketmq", "削峰"],
    "灰度发布与回滚": ["灰度", "回滚", "灰度发布", "回滚预案", "上线回滚"],
    "数据库慢查询治理": ["慢查询", "慢 sql", "慢sql", "索引优化", "慢查询优化"],
    "链路压测与容量评估": ["链路压测", "容量评估", "容量压测", "压测"],
    "线程池隔离": ["线程池", "线程池治理"],
    "构建提速": ["构建优化", "构建速度", "webpack", "vite", "编译提速"],
    "微前端": ["micro frontend", "qiankun", "微前端架构"],
    "懒加载优化": ["懒加载", "按需加载"],
    "首屏性能": ["首屏", "首屏加载", "性能优化", "前端性能"],
    "日志规范": ["日志治理", "日志脱敏", "日志体系"],
    "回测框架选型": ["回测框架", "backtrader", "回测引擎", "回测选型"],
    "因子有效性检验": ["因子检验", "因子有效性", "因子有效性检验"],
    "策略过拟合防范": ["过拟合", "样本外验证", "参数稳健性"],
    "择时策略框架": ["择时", "策略框架", "择时策略"],
    "仓位管理": ["仓位", "资金管理", "仓位控制"],
    "回测数据清洗": ["数据清洗", "数据质量", "回测数据"],
    "分布式事务": ["本地消息表", "tcc", "最终一致", "saga"],
    "服务注册与发现": ["注册中心", "服务发现", "nacos", "consul"],
    "配置中心": ["apollo", "配置管理", "动态配置"],
    "消息积压治理": ["消息积压", "积压", "消费延迟"],
    "死信与重试": ["死信队列", "死信", "消息重试", "退避重试"],
    "前端监控": ["埋点", "前端异常", "白屏", "sourcemap"],
    "组件库治理": ["组件库", "设计系统", "设计令牌"],
    "容器化部署": ["容器化", "docker", "镜像基线"],
    "K8s排障": ["k8s", "kubernetes", "容器排障", "pod"],
    "告警治理": ["告警", "告警收敛", "值班告警"],
    "权限最小化": ["最小权限", "rbac", "权限治理"],
    "密钥管理": ["密钥", "凭证", "kms"],
    "审计留痕": ["审计", "审计日志", "合规"],
    "单元测试": ["单测", "unit test", "ci 门禁"],
    "组合优化": ["风险平价", "组合构建", "再平衡"],
    "交易成本分析": ["交易成本", "滑点", "冲击成本", "换手率"],
    "风控止损": ["止损", "风控", "回撤控制"],
}

_ALIAS_TO_CANON: dict[str, str] = {}
for _canon, _aliases in TOPIC_ALIASES.items():
    _ALIAS_TO_CANON[_canon.lower()] = _canon
    for _a in _aliases:
        _ALIAS_TO_CANON.setdefault(_a.lower(), _canon)

_CJK = re.compile(r"[\u4e00-\u9fff]")
_ASCII_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9\.\+#\-]{1,20}")

# 已知工具名（大小写不敏感匹配），用于从卡片/碎片文本里抽取技术栈。
_KNOWN_TOOLS = [
    "Sentinel", "Hystrix", "Resilience4j", "Redis", "Kafka", "RocketMQ", "MySQL",
    "PostgreSQL", "MongoDB", "Elasticsearch", "ClickHouse", "Prometheus", "Grafana",
    "Kubernetes", "Docker", "Jenkins", "Nginx", "Tomcat", "JVM", "React", "Vue",
    "Webpack", "Vite", "Node.js", "Python", "Java", "Golang", "Backtrader",
    "Pandas", "NumPy", "Airflow", "Flink", "Spark", "DolphinDB",
]

_CATEGORY_SCENARIO = {
    "分布式与架构设计": "架构设计与选型",
    "运维与DevOps": "稳定性与故障排查",
    "数据库": "数据库性能优化",
    "云计算与基础设施": "基础设施与部署",
    "前端与框架": "前端工程化",
    "通用开发工具": "工具链与效率",
    "策略研究与回测": "回测与策略验证",
    "量化因子与选股": "因子研究与选股",
    "量化交易与实盘": "实盘与资金管理",
}

# mock 演示用的公开同意（仅首次建档生效，之后以本人设置为准）
DEMO_CONSENT = {
    "emp_001": {"visibility": "company", "accept_requests": 1,
                "contact_preference": "im", "profile_status": "published"},
    "emp_002": {"visibility": "company", "accept_requests": 1,
                "contact_preference": "im", "profile_status": "published"},
    # 匿名展示演示：隐藏姓名头像，通过系统转达
    "emp_004": {"visibility": "company", "accept_requests": 1,
                "contact_preference": "im", "profile_status": "published",
                "anonymous": 1},
    # 同领域可见演示（investment 域）
    "emp_006": {"visibility": "domain", "accept_requests": 1,
                "contact_preference": "im", "profile_status": "published"},
}
DEMO_CONSENT_VERSION = "mock-demo-2026-12-03"

DEFAULT_DISPLAY = {
    "name": True, "avatar": True, "department": True, "headline": True,
    "narrative": True, "topics": True, "cases": True, "cards": True,
    "projects": True, "stats": True, "contact": True,
}

_ALPHA = 3.0            # 贝叶斯平滑强度
_MIN_EVIDENCE = 3       # 证据少于 3 条不单独推荐
_VIS_RANK = {"private": 0, "domain": 1, "company": 2}


# ============================================================= 基础工具
def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _epoch(value) -> float:
    """把 epoch 数字 / ISO 字符串 / YYYY-MM-DD 统一成 epoch 秒。失败返回 0。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        return v if v > 0 else 0.0
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).astimezone().timestamp()
        except ValueError:
            continue
    return 0.0


def normalize_topic(name: str) -> str:
    """主题归一：精确别名 → 包含匹配 → 原文（限长）。"""
    raw = (name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _ALIAS_TO_CANON:
        return _ALIAS_TO_CANON[low]
    for alias, canon in _ALIAS_TO_CANON.items():
        if len(alias) >= 2 and alias in low:
            return canon
    return raw[:40]


def extract_topics(text: str) -> list[str]:
    """从任意文本抽取主题（别名包含匹配，去重保序）。"""
    low = (text or "").lower()
    if not low:
        return []
    hits: list[str] = []
    for alias in sorted(_ALIAS_TO_CANON, key=len, reverse=True):
        if len(alias) < 2:
            continue
        if alias in low:
            canon = _ALIAS_TO_CANON[alias]
            if canon not in hits:
                hits.append(canon)
    return hits


def _half_life(topic: str) -> int:
    """主题时间衰减半衰期：稳定 730d / 常规 365d / 易过时 90d。"""
    if any(k in topic for k in ("版本", "价格", "云服务", "发布", "灰度")):
        return 90
    if any(k in topic for k in ("协议", "原理", "架构", "分库分表", "幂等")):
        return 730
    return 365


def _decay(topic: str, ts: float, now: float) -> float:
    if not ts:
        return 0.6
    days = max(0.0, (now - ts) / 86400.0)
    return 0.5 ** (days / float(_half_life(topic)))


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _level_of(evidence: int) -> str:
    if evidence >= 8:
        return "精通"
    if evidence >= 4:
        return "熟练"
    return "了解"


# ============================================================= 用户与可见性
def _load_users() -> dict[str, dict]:
    users = get_user_profile_store().list_all()
    return {u["user_id"]: u for u in users if u.get("user_id")}


def _is_active(user: dict) -> bool:
    if not user:
        return False
    if int(user.get("active") or 0) == 0:
        return False
    emp = user.get("employment") or {}
    if isinstance(emp, dict) and str(emp.get("status") or "").lower() in ("inactive", "left", "离职"):
        return False
    return True


def _viewer_domain(viewer_id: str, users: dict[str, dict]) -> str:
    viewer = users.get(viewer_id or "") or {}
    return str(viewer.get("domain") or "")


def _topic_visible(topic_vis: str, profile_vis: str, owner_domain: str,
                   viewer_id: str, owner_id: str, viewer_domain: str) -> bool:
    """按主题可见性 + 整体可见性取更严的一档判断是否对 viewer 可见。"""
    if viewer_id and viewer_id == owner_id:
        return True
    effective = topic_vis if _VIS_RANK.get(topic_vis, 0) <= _VIS_RANK.get(profile_vis, 0) else profile_vis
    if effective == "company":
        return True
    if effective == "domain":
        return bool(viewer_domain) and viewer_domain == owner_domain
    return False


def _display(profile: dict) -> dict:
    d = dict(DEFAULT_DISPLAY)
    raw = profile.get("display_json") or {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in d:
                d[k] = bool(v)
    return d


def _availability(profile: dict, user: dict, last_active_ts: float) -> str:
    if not _is_active(user):
        return "inactive"
    if not last_active_ts:
        return "active" if int(profile.get("accept_requests") or 0) else "inactive"
    days = (time.time() - last_active_ts) / 86400.0
    return "active" if days <= 90 else "inactive"


def _request_mode(profile: dict) -> str:
    if not int(profile.get("accept_requests") or 0):
        return "none"
    if int(profile.get("anonymous") or 0):
        return "system"
    contact = (profile.get("contact_preference") or "none").lower()
    return contact if contact in ("im", "email") else "system"


# ============================================================= 证据抽取
def _tag_freq(cards: list) -> dict[str, int]:
    freq: dict[str, int] = {}
    for c in cards:
        for tag in (getattr(c, "tags", None) or []):
            key = str(tag)
            freq[key] = freq.get(key, 0) + 1
    return freq


def _card_topics(card, tag_freq: Optional[dict[str, int]] = None) -> list[str]:
    """卡片主题：问题标题（mock 个人卡以主题命名）+ 标签 + 主题词命中。

    未知标签只在同一批卡片里出现 ≥2 次时保留，避免一次性标签污染画像。
    """
    topics: list[str] = []
    q = (getattr(card, "question", "") or "").strip()
    if q:
        if len(q) <= 12 and _CJK.search(q):
            t = normalize_topic(q)
            if t and t not in topics:
                topics.append(t)
        for t in extract_topics(q):
            if t not in topics:
                topics.append(t)
    for tag in (getattr(card, "tags", None) or []):
        raw = str(tag)
        t = normalize_topic(raw)
        if not t or t in topics:
            continue
        if t in TOPIC_ALIASES:
            topics.append(t)
        elif (tag_freq is not None and tag_freq.get(raw, 0) >= 2
              and len(t) <= 10 and _CJK.search(t)):
            topics.append(t)
    return topics


def _collect_evidence(user: dict) -> tuple[dict[str, list[dict]], set[str], set[str],
                                             list[dict], list[dict]]:
    """采集某人的全部证据。

    Returns: (topic->rows, prior_topics, tool_terms, cards, fragments)
    rows: {type, weight, card_id, project_id, ts, solved, verified, quality}
    """
    uid = user["user_id"]
    card_store = get_card_store()
    project_store = get_project_store()

    prior_topics = {normalize_topic(str(t)) for t in (user.get("expert_topics") or []) if t}
    prior_topics.discard("")

    topic_rows: dict[str, list[dict]] = {}

    def add(topic: str, row: dict) -> None:
        if not topic:
            return
        topic_rows.setdefault(topic, []).append(row)

    # ---- 贡献卡 / 解决 / 验证 / 争议 ----
    cards = card_store.list_cards_by_contributor(uid, limit=1000)
    card_tag_freq = _tag_freq(cards)
    for c in cards:
        topics = _card_topics(c, card_tag_freq)
        if not topics:
            continue
        quality = float(getattr(c, "quality_score", 0) or 0) or float(getattr(c, "confidence", 0) or 0)
        quality = _clamp(quality or 0.5, 0.2, 1.0)
        ts = _epoch(getattr(c, "created_at", 0)) or _epoch(getattr(c, "contributed_date", ""))
        solved = int(getattr(c, "solved", 0) or 0)
        unsolved = int(getattr(c, "unsolved", 0) or 0)
        verified = int(getattr(c, "verify_count", 0) or 0)
        for t in topics:
            add(t, {"type": "card", "weight": 1.0 * quality, "card_id": c.card_id,
                    "project_id": getattr(c, "project_id", "") or "", "ts": ts,
                    "solved": solved, "unsolved": unsolved, "verified": verified,
                    "quality": quality})
            if solved > 0:
                w = 2.0 * min(1.0 + 0.15 * (solved - 1), 2.0)
                add(t, {"type": "solved", "weight": w, "card_id": c.card_id,
                        "project_id": getattr(c, "project_id", "") or "", "ts": ts,
                        "solved": solved, "unsolved": unsolved, "verified": verified,
                        "quality": quality})
            if verified > 0:
                w = 1.5 * min(1.0 + 0.3 * (verified - 1), 2.0)
                add(t, {"type": "verified", "weight": w, "card_id": c.card_id,
                        "project_id": getattr(c, "project_id", "") or "", "ts": ts,
                        "solved": solved, "unsolved": unsolved, "verified": verified,
                        "quality": quality})
            if bool(getattr(c, "disputed", False)):
                add(t, {"type": "disputed", "weight": -0.8, "card_id": c.card_id,
                        "project_id": getattr(c, "project_id", "") or "", "ts": ts,
                        "solved": solved, "unsolved": unsolved, "verified": verified,
                        "quality": quality})

    # ---- 个人碎片（只聚合计数，不展示原文）----
    fragments: list[dict] = []
    try:
        frag_store = _fragment_store()
        fragments = frag_store.list_by_window(user_id=uid, limit=2000)
    except Exception:  # noqa: BLE001
        fragments = []
    for f in fragments:
        topic = normalize_topic(str(f.get("topic") or ""))
        if not topic:
            continue
        q = _clamp(float(f.get("quality_score") or 0.6), 0.2, 1.0)
        ts = _epoch(f.get("captured_epoch")) or _epoch(f.get("date"))
        add(topic, {"type": "fragment", "weight": 0.25 * q, "card_id": "",
                    "project_id": f.get("project_id") or "", "ts": ts,
                    "solved": 0, "unsolved": 0, "quality": q})

    # ---- 项目责任（负责人 1.2 / 成员 0.4，按项目内卡片主题落点）----
    for p in project_store.list_projects_for_user(uid):
        pid = p.get("project_id") or ""
        is_owner = (p.get("owner_id") or "") == uid
        weight = 1.2 if is_owner else 0.4
        ts = _epoch(p.get("start_date"))
        proj_topics: list[str] = []
        proj_cards = card_store.list_cards_by_project(pid, limit=200)
        if not is_owner:
            # 成员只取本人在该项目内的卡片，避免把负责人的主题算作成员专长
            proj_cards = [c for c in proj_cards
                          if (getattr(c, "contributor_id", "") or "") == uid]
        proj_freq = _tag_freq(proj_cards)
        for c in proj_cards:
            for t in _card_topics(c, proj_freq):
                if t not in proj_topics:
                    proj_topics.append(t)
        for text in (p.get("name") or "", p.get("description") or ""):
            for t in extract_topics(text):
                if t not in proj_topics:
                    proj_topics.append(t)
        for t in proj_topics:
            add(t, {"type": "project_owner" if is_owner else "project_member",
                    "weight": weight, "card_id": "", "project_id": pid, "ts": ts,
                    "solved": 0, "unsolved": 0, "quality": 1.0})

    # ---- 日报提炼（derived_experiences 中的卡片 id → 0.3）----
    try:
        for r in _daily_reports_for(uid):
            refs = _derived_refs(r.get("derived_experiences"))
            for cid in refs:
                card = card_store.get_card(cid)
                if not card:
                    continue
                for t in _card_topics(card):
                    add(t, {"type": "report", "weight": 0.3, "card_id": cid,
                            "project_id": getattr(card, "project_id", "") or "",
                            "ts": _epoch(r.get("created_at")) or _epoch(r.get("date")),
                            "solved": 0, "unsolved": 0, "quality": 1.0})
    except Exception:  # noqa: BLE001
        pass

    # ---- 工具抽取（卡片标签/标题 + 碎片文本）----
    tool_text = " ".join(
        [str(getattr(c, "question", "") or "") + " " + " ".join(getattr(c, "tags", None) or [])
         for c in cards]
        + [str(f.get("summary") or "") + " " + str(f.get("decisions") or "") for f in fragments]
    )
    tools = _extract_tools(tool_text)

    return topic_rows, prior_topics, set(tools), cards, fragments


def _fragment_store():
    import fragment_store  # 延迟导入，避免无谓初始化

    return fragment_store.get_fragment_store()


def _daily_reports_for(user_id: str) -> list[dict]:
    import sqlite3

    from fragment_store import DB_PATH

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT report_id, date, created_at, derived_experiences FROM daily_reports"
            " WHERE user_id=? ORDER BY date DESC LIMIT 1000",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _derived_refs(raw) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return []
    if isinstance(data, list):
        return [str(x) for x in data if isinstance(x, str) and x.startswith(("A_", "c_"))]
    if isinstance(data, dict):
        out = []
        for v in data.values():
            if isinstance(v, str) and v.startswith(("A_", "c_")):
                out.append(v)
        return out
    return []


def _extract_tools(text: str) -> list[str]:
    low = (text or "").lower()
    found: list[str] = []
    for name in _KNOWN_TOOLS:
        if name.lower() in low and name not in found:
            found.append(name)
    for tok in _ASCII_TOKEN.findall(text or ""):
        t = tok.strip(".-_")
        if len(t) < 2 or t.lower() in {x.lower() for x in found}:
            continue
        if t.lower() in ("http", "https", "www", "com", "the", "and"):
            continue
        found.append(t)
        if len(found) >= 20:
            break
    return found[:20]


# ============================================================= 评分
def _score_topics(user: dict, topic_rows: dict[str, list[dict]],
                  prior_topics: set[str]) -> list[dict]:
    """按人 × 主题计算分数（证据权重 × 时间衰减，再做贝叶斯平滑）。"""
    now = time.time()
    results: list[dict] = []
    for topic, rows in topic_rows.items():
        evidence = len(rows)
        if evidence <= 0:
            continue
        raw = 0.0
        last_ts = 0.0
        breakdown: dict[str, float] = {}
        project_ids: set[str] = set()
        card_stats: dict[str, tuple[int, int]] = {}  # card_id -> (solved, verified)
        for row in rows:
            raw += row["weight"] * _decay(topic, row["ts"], now)
            breakdown[row["type"]] = breakdown.get(row["type"], 0.0) + row["weight"]
            last_ts = max(last_ts, row["ts"])
            if row["type"] in ("project_owner", "project_member") and row.get("project_id"):
                project_ids.add(row["project_id"])
            cid = row.get("card_id") or ""
            if row["type"] == "card" and cid:
                card_stats[cid] = (int(row.get("solved") or 0),
                                   int(row.get("verified") or 0))
        solved = sum(v[0] for v in card_stats.values())
        verified = sum(v[1] for v in card_stats.values())
        prior = 0.7 if topic in prior_topics else 0.5
        score = (raw + _ALPHA * prior) / (evidence + _ALPHA)
        score = _clamp(score, 0.0, 0.99)
        results.append({
            "topic": topic,
            "score": score,
            "evidence_count": evidence,
            "solved_count": solved,
            "verified_count": verified,
            "project_count": len(project_ids),
            "last_active_at": datetime.fromtimestamp(last_ts).astimezone().isoformat(timespec="seconds") if last_ts else "",
            "last_active_ts": last_ts,
            "confidence": round(min(1.0, evidence / 10.0), 3),
            "breakdown": {k: round(v, 3) for k, v in breakdown.items()},
        })
    results.sort(key=lambda x: (-x["score"], -x["evidence_count"]))
    return results


# ============================================================= 画像生成
def _profile_sections(user: dict, cards: list[dict], fragments: list[dict],
                      topics_scored: list[dict], projects: list[dict]) -> dict:
    uid = user["user_id"]
    name = user.get("name") or uid
    dept = user.get("department") or ""
    role = user.get("role_direction") or user.get("role") or ""

    top_topics = [t["topic"] for t in topics_scored[:8]]
    topics_all = [t["topic"] for t in topics_scored]

    # ---- 代表案例：仅取非个人库卡片（不展示个人库存原文） ----
    card_store = get_card_store()
    cases: list[dict] = []
    candidates = []
    for c in cards:
        if (getattr(c, "status", "published") or "published") != "published":
            continue
        try:
            lib = card_store.card_library(c.card_id)
        except Exception:  # noqa: BLE001
            lib = None
        if lib == "personal":
            continue
        if len((getattr(c, "question", "") or "").strip()) <= 8:
            continue
        candidates.append(c)
    candidates.sort(key=lambda c: (int(getattr(c, "solved", 0) or 0),
                                   int(getattr(c, "verify_count", 0) or 0),
                                   float(getattr(c, "quality_score", 0) or 0)),
                    reverse=True)
    for c in candidates[:5]:
        kp = getattr(c, "key_points", None) or []
        action = "；".join(str(x) for x in kp[:3]) if kp else (getattr(c, "solution", "") or "")[:100]
        solved = int(getattr(c, "solved", 0) or 0)
        verified = int(getattr(c, "verify_count", 0) or 0)
        if solved:
            result = f"被标记解决 {solved} 次" + (f"，验证 {verified} 次" if verified else "")
        elif verified:
            result = f"被验证 {verified} 次"
        elif getattr(c, "project_id", ""):
            result = "项目经验卡"
        else:
            result = "公开经验"
        cases.append({
            "title": getattr(c, "question", "") or c.card_id,
            "problem": getattr(c, "question", "") or "",
            "action": action,
            "result": result,
            "card_id": c.card_id,
        })

    # ---- 项目经历 ----
    project_exps = []
    for p in projects:
        is_owner = (p.get("owner_id") or "") == uid
        project_exps.append({
            "project_id": p.get("project_id") or "",
            "name": p.get("name") or "",
            "role": (p.get("role") if is_owner and p.get("role") else ("负责人" if is_owner else "成员")),
            "period": f"{p.get('start_date') or ''} ~ {p.get('end_date') or '至今'}",
        })

    # ---- 技术栈 / 场景 ----
    tools_set: list[str] = []
    tool_text = " ".join(
        [str(getattr(c, "question", "") or "") + " " + " ".join(getattr(c, "tags", None) or [])
         for c in cards]
        + [str(f.get("summary") or "") for f in fragments]
    )
    for t in _extract_tools(tool_text):
        if t not in tools_set:
            tools_set.append(t)
    scenarios: list[str] = []
    for c in cards:
        sc = _CATEGORY_SCENARIO.get(getattr(c, "category", "") or "")
        if sc and sc not in scenarios:
            scenarios.append(sc)
    for t in topics_all:
        if any(k in t for k in ("熔断", "限流", "连接池", "削峰", "隔离")):
            if "高并发与容错" not in scenarios:
                scenarios.append("高并发与容错")
        if any(k in t for k in ("慢查询", "日志", "灰度", "压测")):
            if "稳定性与故障排查" not in scenarios:
                scenarios.append("稳定性与故障排查")
        if any(k in t for k in ("选型", "框架")):
            if "技术选型与对比" not in scenarios:
                scenarios.append("技术选型与对比")
    scenarios = scenarios[:8]

    # ---- 可提供的帮助 ----
    help_types: list[str] = []
    if any(k in " ".join(scenarios) for k in ("架构", "选型")):
        help_types.append("方案评审")
    if "稳定性与故障排查" in scenarios or "故障排查" in " ".join(scenarios):
        help_types.append("故障排查")
    if "技术选型与对比" in scenarios:
        help_types.append("选型对比")
    if any(t["evidence_count"] >= 8 for t in topics_scored[:5]):
        help_types.append("带新人")
    if not help_types:
        help_types.append("经验答疑")
    help_types = list(dict.fromkeys(help_types))[:6]

    # ---- 统计 ----
    card_ids = {c.card_id for c in cards}
    solved_total = sum(int(getattr(c, "solved", 0) or 0) for c in cards)
    verified_total = sum(int(getattr(c, "verify_count", 0) or 0) for c in cards)
    stats = {
        "cards": len(card_ids),
        "solved": solved_total,
        "verified": verified_total,
        "projects": len(project_exps),
    }

    # ---- 一句话定位 ----
    scenario_text = " ".join(scenarios)
    if role and "前端" in role:
        headline = f"{role}工程化与性能优化"
    elif role and any(k in role for k in ("后端", "运维", "架构", "服务端", "SRE")) \
            and any(k in scenario_text for k in ("稳定性", "故障", "架构")):
        headline = f"{role}高可用与稳定性治理"
    elif role and top_topics:
        headline = f"{role} · {top_topics[0]}" + (f" / {top_topics[1]}" if len(top_topics) > 1 else "")
    elif top_topics:
        headline = f"{top_topics[0]}" + (f" / {top_topics[1]}" if len(top_topics) > 1 else "")
    else:
        headline = "经验分享"

    # ---- 经验叙述（证据绑定，不编造）----
    parts = [f"{name}{'（' + dept + '）' if dept else ''}，{role + '方向' if role else '技术方向'}。"]
    if top_topics:
        parts.append("在知识库中围绕" + "、".join(top_topics[:4]) + "等主题持续沉淀经验。")
    parts.append(f"累计贡献 {stats['cards']} 张经验卡，其中被标记解决 {stats['solved']} 次、"
                 f"被验证 {stats['verified']} 次。")
    if project_exps:
        parts.append("参与项目：" + "、".join(p["name"] for p in project_exps[:4]) + "。")
    if cases:
        parts.append("代表工作包括：" + "、".join(f"「{c['title']}」" for c in cases[:3]) + "。")
    if tools_set:
        parts.append("常用技术栈：" + "、".join(tools_set[:8]) + "。")
    if scenarios:
        parts.append("擅长场景：" + "、".join(scenarios[:5]) + "。")
    if len(topics_all) > 4:
        parts.append("其他主题还包括" + "、".join(topics_all[4:10]) + "。")
    parts.append("以上内容由知识库中的贡献卡、项目与经历记录聚合生成，可提供"
                 + "、".join(help_types[:3]) + "等方面的帮助。")
    narrative = "".join(parts)
    if len(narrative) < 220:
        narrative += "在相关主题上保持持续产出，欢迎就方案取舍、落地细节与常见坑进行交流。"
    return {
        "headline": headline,
        "narrative": narrative,
        "tools": tools_set,
        "scenarios": scenarios,
        "help_types": help_types,
        "cases": cases,
        "project_experiences": project_exps,
        "stats": stats,
    }


# ============================================================= 离线构建
def rebuild_user(user_id: str, users: Optional[dict[str, dict]] = None) -> Optional[dict]:
    """单人生成画像草稿 + 评分；人工编辑字段不覆盖。返回摘要。"""
    users = users or _load_users()
    user = users.get(user_id)
    if not user:
        return None
    estore = get_expert_store()

    topic_rows, prior_topics, _tools, cards, fragments = _collect_evidence(user)
    scored = _score_topics(user, topic_rows, prior_topics)[:30]  # 画像主题上限 30

    projects = get_project_store().list_projects_for_user(user_id)
    sections = _profile_sections(user, cards, fragments, scored, projects)

    existing = estore.get_profile(user_id)
    if not existing:
        base = {
            "visibility": "private", "anonymous": 0, "accept_requests": 0,
            "contact_preference": "none", "profile_status": "draft",
            "consent_version": None,
            "display_json": dict(DEFAULT_DISPLAY),
        }
        demo = DEMO_CONSENT.get(user_id)
        if demo:
            base.update(demo)
            base["consent_version"] = DEMO_CONSENT_VERSION
        estore.insert_profile(user_id, **base)
        existing = estore.get_profile(user_id)

    manual = set(existing.get("manual_json") or [])
    fields: dict = {
        "generated_at": now_iso(),
    }
    mapping = {
        "headline": sections["headline"],
        "narrative": sections["narrative"],
        "help_types_json": sections["help_types"],
        "representative_cases_json": sections["cases"],
        "project_experiences_json": sections["project_experiences"],
    }
    for key, value in mapping.items():
        attr = key.replace("_json", "")
        if attr in manual:
            continue
        fields[key] = value
    if "tools" not in manual:
        fields["tools_json"] = sections["tools"]
    if "scenarios" not in manual:
        fields["scenarios_json"] = sections["scenarios"]

    estore.upsert_profile(user_id, **fields)

    # 主题：删旧 generated，保留 manual；重新写入 generated
    estore.delete_generated_topics(user_id)
    topic_vis = existing.get("visibility") or "private"
    for s in scored:
        estore.upsert_topic(
            user_id, s["topic"],
            aliases=TOPIC_ALIASES.get(s["topic"], []),
            level=_level_of(s["evidence_count"]),
            evidence_count=s["evidence_count"],
            visibility=topic_vis,
            source="generated",
        )

    # 评分
    estore.clear_scores(user_id)
    for s in scored:
        estore.upsert_score(
            user_id, s["topic"],
            domain=user.get("domain") or "",
            score=s["score"],
            evidence_count=s["evidence_count"],
            solved_count=s["solved_count"],
            verified_count=s["verified_count"],
            project_count=s["project_count"],
            last_active_at=s["last_active_at"],
            confidence=s["confidence"],
            breakdown=s["breakdown"],
        )

    # 证据明细
    estore.clear_evidence(user_id)
    for topic, rows in topic_rows.items():
        for row in rows:
            estore.add_evidence(
                user_id, topic, row["type"], row["weight"],
                card_id=row.get("card_id") or "", project_id=row.get("project_id") or "",
                created_at=(datetime.fromtimestamp(row["ts"]).astimezone().isoformat(timespec="seconds")
                            if row.get("ts") else now_iso()),
            )

    estore.audit(user_id, "profile_generated", {
        "topics": len(scored), "cards": len(cards),
        "published": (existing.get("profile_status") == "published"),
    })
    return {
        "user_id": user_id,
        "topics": len(scored),
        "top_topic": scored[0]["topic"] if scored else "",
        "status": existing.get("profile_status"),
        "visibility": existing.get("visibility"),
    }


def rebuild_all() -> dict:
    """离线全量构建：遍历所有员工画像，写专家画像草稿与评分。"""
    users = _load_users()
    summaries = []
    for uid in sorted(users):
        s = rebuild_user(uid, users)
        if s:
            summaries.append(s)
    return {"ok": True, "users": len(summaries), "summaries": summaries}


# ============================================================= 检索
def _topic_filter(text: str, topic: Optional[str]) -> list[str]:
    if topic:
        t = normalize_topic(topic)
        return [t] if t else []
    return extract_topics(text or "")


def _fuzzy_topics(query: str, all_topics: set[str]) -> list[str]:
    """查询里没有精确主题词时，按主题名/别名子串双向匹配。"""
    q = (query or "").strip().lower()
    if not q:
        return []
    hits = []
    for t in all_topics:
        if not t:
            continue
        if t.lower() in q or q in t.lower():
            hits.append(t)
            continue
        for alias in TOPIC_ALIASES.get(t, []):
            if alias.lower() in q:
                hits.append(t)
                break
    return hits


def _route_score(score_row: dict, profile: dict, user: dict, viewer_id: str) -> float:
    score = float(score_row.get("score") or 0)
    solved = int(score_row.get("solved_count") or 0)
    unresolved = 0
    try:
        total_un = int(user.get("total_unresolved") or 0)
        avg_rate = float(user.get("avg_resolve_rate") or 0)
    except (TypeError, ValueError):
        total_un, avg_rate = 0, 0.0
    solved_rate = avg_rate if avg_rate else (solved / max(1, solved + unresolved))
    solved_rate = _clamp(solved_rate, 0.0, 1.0)
    last_ts = _epoch(score_row.get("last_active_at"))
    if last_ts:
        days = (time.time() - last_ts) / 86400.0
        if days > 365:
            return 0.0  # 长期不活跃：不再进入推荐
        recency = _clamp(1.0 - days / 365.0, 0.0, 1.0)
    else:
        recency = 0.3
    base = 0.75 * score + 0.15 * solved_rate + 0.10 * recency
    avail = _availability(profile, user, last_ts)
    coeff = 1.0 if avail == "active" else 0.8
    if not int(profile.get("accept_requests") or 0):
        return 0.0
    return round(base * coeff, 4)


def _evidence_card_stats(user_id: str) -> dict:
    """证据表里的去重统计（贡献卡数 / 参与项目数），用于画像与专家卡。"""
    rows = get_expert_store().list_evidence(user_id, limit=5000)
    cards = {r.get("card_id") for r in rows
             if r.get("evidence_type") == "card" and r.get("card_id")}
    projects = {r.get("project_id") for r in rows
                if r.get("evidence_type") in ("project_owner", "project_member")
                and r.get("project_id")}
    return {"cards": len(cards), "projects": len(projects)}


def _public_evidence_refs(user_id: str, topic: str, limit: int = 3) -> list[dict]:
    """推荐理由的回源证据：只暴露公开卡片 id 与项目 id，不含个人库卡片。"""
    if not topic:
        return []
    rows = get_expert_store().list_evidence(user_id, topic=topic, limit=50)
    card_store = get_card_store()
    refs: list[dict] = []
    for r in rows:
        etype = r.get("evidence_type") or ""
        if etype in ("project_owner", "project_member") and r.get("project_id"):
            ref = {"kind": "project", "project_id": r["project_id"],
                   "label": "项目责任"}
        elif etype in ("card", "solved", "verified") and r.get("card_id"):
            try:
                if card_store.card_library(r["card_id"]) == "personal":
                    continue
            except Exception:  # noqa: BLE001
                pass
            ref = {"kind": "card", "card_id": r["card_id"],
                   "label": {"card": "贡献卡", "solved": "被解决", "verified": "被验证"}.get(etype, etype)}
        else:
            continue
        key = ref.get("card_id") or ref.get("project_id")
        if any((x.get("card_id") or x.get("project_id")) == key for x in refs):
            continue
        refs.append(ref)
        if len(refs) >= limit:
            break
    return refs


def _expert_card(user_id: str, profile: dict, user: dict, users: dict[str, dict],
                 topics: list[dict], viewer_id: str, reason_topic: Optional[str] = None) -> dict:
    display = _display(profile)
    anon = bool(int(profile.get("anonymous") or 0)) and viewer_id != user_id
    dept = user.get("department") or ""
    top = topics[0] if topics else {}
    if anon:
        display_name = f"{dept}一位熟悉{(reason_topic or top.get('topic') or '相关主题')}的同事"
    else:
        display_name = (user.get("name") if display.get("name") else "一位同事") or user_id

    # 主题按可见性过滤
    visible_topics = [
        t for t in topics
        if _topic_visible(t.get("visibility") or "private", profile.get("visibility") or "private",
                          user.get("domain") or "", viewer_id, user_id,
                          _viewer_domain(viewer_id, users))
    ]
    if not display.get("topics"):
        visible_topics = []
    topic_names = [t["topic"] for t in visible_topics[:5]]

    stats_visible = display.get("stats")
    evidence = {}
    if stats_visible:
        base = _evidence_card_stats(user_id)
        evidence = {
            "cards": base["cards"],
            "solved": sum(int(t.get("solved_count") or 0) for t in topics),
            "verified": sum(int(t.get("verified_count") or 0) for t in topics),
            "projects": base["projects"],
        }

    reason = ""
    target = reason_topic or (top.get("topic") if top else "")
    if target:
        row = next((t for t in topics if t.get("topic") == target), top)
        if stats_visible and row:
            reason = (f"「{target}」相关证据 {row.get('evidence_count', 0)} 条，"
                      f"被解决 {row.get('solved_count', 0)} 次、被验证 {row.get('verified_count', 0)} 次")
        else:
            reason = f"「{target}」主题有持续公开经验贡献"

    last_ts = max([_epoch(t.get("last_active_at")) for t in topics] or [0])
    availability = _availability(profile, user, last_ts)
    cards_preview = []
    if display.get("cases"):
        for c in (profile.get("representative_cases_json") or [])[:3]:
            if isinstance(c, dict) and c.get("card_id"):
                cards_preview.append({"card_id": c["card_id"], "title": c.get("title") or ""})
    disputed = any((t.get("breakdown") or {}).get("disputed") for t in topics)
    refs = _public_evidence_refs(user_id, target) if target else []

    return {
        "user_id": user_id,
        "display_name": display_name,
        "anonymous": anon,
        "department": dept if display.get("department") else "",
        "headline": profile.get("headline") or "" if display.get("headline") else "",
        "score": round(float(top.get("score") or 0), 4),
        "route_score": round(max([_route_score(t, profile, user, viewer_id) for t in topics] or [0]), 4),
        "topics": topic_names,
        "evidence": evidence,
        "reason": reason,
        "top_cases": cards_preview,
        "evidence_refs": refs,
        "disputed": disputed,
        "availability": availability,
        "request_mode": _request_mode(profile),
        "visibility": profile.get("visibility") or "private",
    }


def _visible_profile(profile: dict, user: dict, viewer_id: str, users: dict[str, dict]) -> bool:
    if not profile or not user:
        return False
    if viewer_id and viewer_id == user["user_id"]:
        return True
    if (profile.get("profile_status") or "draft") != "published":
        return False
    if not _is_active(user):
        return False
    vis = profile.get("visibility") or "private"
    if vis == "company":
        return True
    if vis == "domain":
        return _viewer_domain(viewer_id, users) == (user.get("domain") or "")
    return False


def expert_search(query: Optional[str] = None, topic: Optional[str] = None,
                  domain: Optional[str] = None, limit: int = 3,
                  exclude_user_id: Optional[str] = None,
                  viewer_id: Optional[str] = None,
                  fallback_all: bool = False) -> dict:
    """按主题检索专家，按 route_score 排序，附推荐理由与证据统计。

    fallback_all=True 且未命中主题时，返回全部可见专家（专家地图首页用）。
    """
    estore = get_expert_store()
    users = _load_users()
    viewer_id = (viewer_id or "").strip()

    all_scores = estore.list_scores()
    by_user: dict[str, list[dict]] = {}
    for s in all_scores:
        by_user.setdefault(s["user_id"], []).append(s)
    all_topics = {s["topic"] for s in all_scores}

    wanted = _topic_filter(query or "", topic)
    if not wanted and query:
        wanted = _fuzzy_topics(query, all_topics)
    if not wanted:
        if not fallback_all:
            return {"ok": True, "experts": [], "topics": [], "query": query or "",
                    "hint": "未命中主题"}
        wanted = sorted(all_topics)

    experts = []
    for uid, scores in by_user.items():
        if exclude_user_id and uid == exclude_user_id:
            continue
        profile = estore.get_profile(uid)
        user = users.get(uid)
        if not _visible_profile(profile, user, viewer_id, users):
            continue
        if domain and (user.get("domain") or "") != domain:
            continue
        matched = [s for s in scores if s["topic"] in wanted]
        if not matched:
            continue
        if max(int(s.get("evidence_count") or 0) for s in matched) < _MIN_EVIDENCE:
            continue
        # 主题级可见性
        topic_rows = [t for t in estore.list_topics(uid)
                      if t["topic"] in {s["topic"] for s in matched}]
        visible_rows = [
            t for t in topic_rows
            if _topic_visible(t.get("visibility") or "private", profile.get("visibility") or "private",
                              user.get("domain") or "", viewer_id, uid,
                              _viewer_domain(viewer_id, users))
        ]
        if not visible_rows:
            continue
        visible_names = {t["topic"] for t in visible_rows}
        matched = [s for s in matched if s["topic"] in visible_names]
        if not matched:
            continue
        # 用可见主题重新排序（分高者在前）
        matched.sort(key=lambda s: (-float(s.get("score") or 0), -int(s.get("evidence_count") or 0)))
        route_score = max(_route_score(s, profile, user, viewer_id) for s in matched)
        if route_score <= 0:
            continue
        topics_for_card = []
        topic_map = {t["topic"]: t for t in topic_rows}
        for s in matched:
            merged = dict(s)
            merged.update(topic_map.get(s["topic"], {}))
            merged["score"] = s.get("score")
            merged["evidence_count"] = s.get("evidence_count")
            merged["solved_count"] = s.get("solved_count")
            merged["verified_count"] = s.get("verified_count")
            merged["project_count"] = s.get("project_count")
            merged["last_active_at"] = s.get("last_active_at")
            topics_for_card.append(merged)
        card = _expert_card(uid, profile, user, users, topics_for_card, viewer_id,
                            reason_topic=matched[0]["topic"])
        card["route_score"] = round(route_score, 4)
        card["matched_topics"] = [s["topic"] for s in matched]
        experts.append(card)

    experts.sort(key=lambda x: (-x["route_score"], -x["score"]))
    # 多样性：同一部门最多 2 人，避免前三全是同部门同项目
    picked, per_dept = [], {}
    for e in experts:
        dept = e.get("department") or ""
        if per_dept.get(dept, 0) >= 2:
            continue
        picked.append(e)
        per_dept[dept] = per_dept.get(dept, 0) + 1
        if len(picked) >= max(1, int(limit)):
            break
    return {"ok": True, "experts": picked, "topics": wanted,
            "query": query or "", "topic": topic or ""}


def route_expert(question: str, domain: Optional[str] = None,
                 limit: int = 3, viewer_id: Optional[str] = None) -> dict:
    """问题 → 专家路由：抽取主题后复用 expert_search。"""
    return expert_search(query=question, domain=domain, limit=limit, viewer_id=viewer_id)


def expert_profile(user_id: str, viewer_id: Optional[str] = None) -> dict:
    """专家主页：本人看全部；他人按可见性 / 匿名 / 字段开关裁剪。"""
    estore = get_expert_store()
    users = _load_users()
    user = users.get(user_id)
    profile = estore.get_profile(user_id)
    viewer_id = (viewer_id or "").strip()
    is_self = bool(viewer_id) and viewer_id == user_id

    if not profile:
        return {"ok": False, "error": "profile_not_found", "message": "该用户还没有专家画像"}
    if not is_self and not _visible_profile(profile, user, viewer_id, users):
        return {"ok": False, "error": "not_visible", "message": "该专家画像未公开或你无权查看"}

    display = _display(profile)
    anon = bool(int(profile.get("anonymous") or 0)) and not is_self
    dept = (user or {}).get("department") or ""
    topics = estore.list_topics(user_id)
    if not is_self:
        topics = [t for t in topics
                  if _topic_visible(t.get("visibility") or "private",
                                    profile.get("visibility") or "private",
                                    (user or {}).get("domain") or "", viewer_id, user_id,
                                    _viewer_domain(viewer_id, users))]
    if not (is_self or display.get("topics")):
        topics = []

    top_topic = topics[0]["topic"] if topics else ""
    display_name = ((user or {}).get("name") or user_id) if not anon else f"{dept}一位熟悉{top_topic or '相关主题'}的同事"

    result = {
        "ok": True,
        "user_id": user_id,
        "is_self": is_self,
        "display_name": display_name,
        "anonymous": anon,
        "department": dept if (is_self or display.get("department")) else "",
        "avatar": ((user or {}).get("avatar_description") or "") if (is_self or display.get("avatar")) else "",
        "headline": profile.get("headline") or "" if (is_self or display.get("headline")) else "",
        "narrative": profile.get("narrative") or "" if (is_self or display.get("narrative")) else "",
        "topics": [{
            "name": t["topic"],
            "aliases": t.get("aliases_json") or [],
            "level": t.get("level") or "了解",
            "evidence_count": int(t.get("evidence_count") or 0),
            "visibility": t.get("visibility") or "private",
        } for t in topics],
        "tools": (profile.get("tools_json") or []) if (is_self or display.get("cards")) else [],
        "scenarios": profile.get("scenarios_json") or [],
        "help_types": profile.get("help_types_json") or [],
        "representative_cases": (profile.get("representative_cases_json") or [])
        if (is_self or display.get("cases")) else [],
        "projects": (profile.get("project_experiences_json") or [])
        if (is_self or display.get("projects")) else [],
        "evidence": {},
        "availability": "active" if (user and _is_active(user)) else "inactive",
        "visibility": profile.get("visibility") or "private",
        "accept_requests": bool(int(profile.get("accept_requests") or 0)),
        "contact_preference": ("none" if (anon or not display.get("contact"))
                               else (profile.get("contact_preference") or "none")),
        "request_mode": (_request_mode(profile) if (is_self or display.get("contact")) else "system"),
        "profile_status": profile.get("profile_status") or "draft",
    }
    if is_self or display.get("stats"):
        scores = estore.list_scores(user_id)
        base = _evidence_card_stats(user_id)
        case_ids = {c.get("card_id") for c in result["representative_cases"] if isinstance(c, dict)}
        result["evidence"] = {
            "cards": base["cards"],
            "solved": sum(int(s.get("solved_count") or 0) for s in scores),
            "verified": sum(int(s.get("verified_count") or 0) for s in scores),
            "projects": base["projects"],
            "cases": len(case_ids),
        }
    if is_self:
        result["settings"] = {
            "visibility": profile.get("visibility") or "private",
            "anonymous": bool(int(profile.get("anonymous") or 0)),
            "accept_requests": bool(int(profile.get("accept_requests") or 0)),
            "contact_preference": profile.get("contact_preference") or "none",
            "profile_status": profile.get("profile_status") or "draft",
            "display": display,
        }
        result["audit"] = estore.list_audit(user_id, limit=20)
    return result


# ============================================================= 编辑与隐私
def update_expert_profile(user_id: str, patch: dict,
                          visibility: Optional[dict] = None) -> dict:
    """本人编辑画像 / 隐私设置，立即生效并写审计日志。"""
    estore = get_expert_store()
    profile = estore.get_profile(user_id)
    if not profile:
        return {"ok": False, "error": "profile_not_found", "message": "该用户还没有专家画像"}

    patch = dict(patch or {})
    before = {
        "visibility": profile.get("visibility"),
        "anonymous": profile.get("anonymous"),
        "accept_requests": profile.get("accept_requests"),
        "contact_preference": profile.get("contact_preference"),
        "profile_status": profile.get("profile_status"),
    }
    fields: dict = {}
    manual = set(profile.get("manual_json") or [])

    simple_manual = {
        "headline", "narrative", "tools", "scenarios", "help_types",
        "representative_cases", "project_experiences",
    }
    mapping = {
        "headline": "headline", "narrative": "narrative",
        "tools": "tools_json", "scenarios": "scenarios_json",
        "help_types": "help_types_json",
        "representative_cases": "representative_cases_json",
        "project_experiences": "project_experiences_json",
    }
    for key, col in mapping.items():
        if key in patch:
            fields[col] = patch[key]
            if key in simple_manual:
                manual.add(key)

    if "display" in patch and isinstance(patch["display"], dict):
        display = _display(profile)
        for k, v in patch["display"].items():
            if k in display:
                display[k] = bool(v)
        fields["display_json"] = display
        manual.add("display")

    privacy_allowed = {"visibility", "anonymous", "accept_requests",
                      "contact_preference", "profile_status"}
    for key in privacy_allowed:
        if key in patch:
            val = patch[key]
            if key in ("anonymous", "accept_requests"):
                val = int(bool(val))
            fields[key] = val
    if visibility:
        for key in privacy_allowed:
            if key in visibility:
                val = visibility[key]
                if key in ("anonymous", "accept_requests"):
                    val = int(bool(val))
                fields[key] = val

    if fields:
        fields["manual_json"] = sorted(manual)
        estore.upsert_profile(user_id, **fields)

    # 整体可见性变化时，同步「生成型」主题（人工主题保持独立设置）
    new_vis = fields.get("visibility")
    if new_vis in ("private", "domain", "company"):
        estore.update_generated_topics_visibility(user_id, new_vis)

    # 主题级编辑：patch.topics = [{name, visibility, level}]
    topic_changes = []
    for item in (patch.get("topics") or []):
        if not isinstance(item, dict):
            continue
        name = normalize_topic(str(item.get("name") or ""))
        if not name:
            continue
        estore.upsert_topic(
            user_id, name,
            aliases=item.get("aliases") or TOPIC_ALIASES.get(name, []),
            level=item.get("level") or "了解",
            visibility=item.get("visibility") or profile.get("visibility") or "private",
            source="manual",
        )
        topic_changes.append({"topic": name, "visibility": item.get("visibility")})
    for name, vis in (patch.get("topic_visibility") or {}).items():
        t = normalize_topic(str(name))
        if t and vis in ("private", "domain", "company"):
            estore.update_topic_visibility(user_id, t, vis)
            topic_changes.append({"topic": t, "visibility": vis})

    after = {
        "visibility": fields.get("visibility", profile.get("visibility")),
        "anonymous": fields.get("anonymous", profile.get("anonymous")),
        "accept_requests": fields.get("accept_requests", profile.get("accept_requests")),
        "contact_preference": fields.get("contact_preference", profile.get("contact_preference")),
        "profile_status": fields.get("profile_status", profile.get("profile_status")),
    }
    estore.audit(user_id, "profile_updated", {
        "before": before, "after": after, "topics": topic_changes,
        "edited_fields": sorted(manual),
    })
    return expert_profile(user_id, viewer_id=user_id)


# ============================================================= 求助
def request_expert(to_user: str, question: str, anonymous: bool = False,
                   from_user: Optional[str] = None) -> dict:
    """站内 / 匿名求助：校验接受状态、频率限制、写请求与站内通知。"""
    estore = get_expert_store()
    users = _load_users()
    from_user = (from_user or "").strip()
    question = (question or "").strip()
    if not from_user:
        return {"ok": False, "error": "not_logged_in", "message": "请先登录后再发起求助"}
    if not question:
        return {"ok": False, "error": "empty_question", "message": "请填写问题"}
    if from_user == to_user:
        return {"ok": False, "error": "self_request", "message": "不能向自己发起求助"}

    profile = estore.get_profile(to_user)
    user = users.get(to_user)
    if not profile or not _visible_profile(profile, user, from_user, users):
        return {"ok": False, "error": "not_visible", "message": "该专家当前不接受求助或未公开"}
    if not int(profile.get("accept_requests") or 0):
        return {"ok": False, "error": "not_accepting", "message": "该专家暂不接受求助"}
    if not _is_active(user):
        return {"ok": False, "error": "inactive", "message": "该专家当前不可用"}

    if estore.count_requests_today(from_user, to_user) >= 3:
        return {"ok": False, "error": "rate_limited",
                "message": "今天已向该专家发起 3 次求助，请明天再试或换一种联系方式"}

    topic = ""
    topics = extract_topics(question)
    if topics:
        topic = topics[0]
    rid = estore.create_request(
        from_user, to_user, question,
        domain=(user or {}).get("domain") or "",
        topic=topic, anonymous=anonymous,
    )

    from_name = (users.get(from_user) or {}).get("name") or from_user
    try:
        from notification_store import notify

        title = (f"匿名求助 · {topic or '经验咨询'}" if anonymous
                 else f"{from_name} 向你求助" + (f" · {topic}" if topic else ""))
        body = question[:300]
        notify(to_user, "expert_request", title, body,
               payload={"kind": "expert_request", "request_id": rid,
                        "from_user": "" if anonymous else from_user, "topic": topic})
    except Exception:  # noqa: BLE001
        pass

    estore.audit(from_user, "request_created", {
        "request_id": rid, "to_user": to_user, "anonymous": bool(anonymous), "topic": topic,
    })
    return {
        "ok": True,
        "request_id": rid,
        "status": "pending",
        "anonymous": bool(anonymous),
        "request_mode": _request_mode(profile),
        "message": "已转达给专家，等待对方回复" if anonymous else "已发送给专家，等待回复",
    }


def respond_request(request_id: str, user_id: str, action: str) -> dict:
    """专家处理求助：accept / reject / done。"""
    estore = get_expert_store()
    req = estore.get_request(request_id)
    if not req:
        return {"ok": False, "error": "request_not_found", "message": "求助不存在"}
    if req.get("to_user") != user_id:
        return {"ok": False, "error": "forbidden", "message": "只能处理发给自己的求助"}
    action = (action or "").strip().lower()
    if action not in ("accept", "reject", "done"):
        return {"ok": False, "error": "invalid_action", "message": "无效操作"}
    status = {"accept": "accepted", "reject": "rejected", "done": "done"}[action]
    estore.update_request_status(request_id, status)
    try:
        from notification_store import notify

        if req.get("from_user"):
            label = {"accepted": "已接受", "rejected": "已拒绝", "done": "已完成"}[status]
            notify(req["from_user"], "expert_request_reply",
                   f"你的求助{label}",
                   req.get("question", "")[:120],
                   payload={"kind": "expert_request", "request_id": request_id,
                            "status": status, "to_user": user_id})
    except Exception:  # noqa: BLE001
        pass
    estore.audit(user_id, "request_responded", {"request_id": request_id, "status": status})
    return {"ok": True, "request_id": request_id, "status": status}
