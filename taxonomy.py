# -*- coding: utf-8 -*-
"""知识分类与域映射配置层（taxonomy）。

对齐《整体骨架脉络》附录 D.3 / E.2：
- domain    ：来源硬分流（source_name / 部门），L0 确定性，不调 LLM
- category  ：一级分类，枚举锁死（禁止 LLM 自造），L1 关键词 + L2 LLM 兜底
- category_method：记录分类来源（source_rule/keyword/llm/default），**不是置信度**
- authority_level / classification：来源权威初判 + 密级初判（L0）

分层原则（经验 100025816）：
  硬分流只做单向确定，不做组合豁免；
  强标识（关键词）命中多类时取命中数最多者，差距不足则下沉 LLM，避免大类吞噬。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ============================================================ domain
DOMAIN_IT = "it"
DOMAIN_INVEST = "investment"
DOMAIN_LABELS = {DOMAIN_IT: "技术域", DOMAIN_INVEST: "投资域"}  # 方案 A：内部值不动，展示名可改
ALL_DOMAINS = (DOMAIN_IT, DOMAIN_INVEST)

# L0 source_name → domain：精确优先，再前缀；未命中走默认（标记待确认，不静默归错）
SOURCE_DOMAIN_EXACT = {
    "stackexchange:quant": DOMAIN_INVEST,
}
SOURCE_DOMAIN_PREFIX = (
    ("stackexchange:", DOMAIN_IT),   # dba / serverfault / stackoverflow 等
    ("aliyun_", DOMAIN_IT),           # aliyun_ask + aliyun_* 云文档
    ("huawei_", DOMAIN_IT),           # 华为云文档
    ("cnblogs", DOMAIN_IT),
)
DEFAULT_DOMAIN = DOMAIN_IT

# 部门 → domain（用户贡献 / 模拟员工，对齐 mock_data/schema.yaml department_domain_map）
DEPARTMENT_DOMAIN_MAP = {
    "后端技术部": DOMAIN_IT, "前端技术部": DOMAIN_IT, "运维部": DOMAIN_IT,
    "基础设施部": DOMAIN_IT, "数据部": DOMAIN_IT, "测试部": DOMAIN_IT,
    "量化研究部": DOMAIN_INVEST, "量化交易部": DOMAIN_INVEST, "量化工程部": DOMAIN_INVEST,
    "风控部": DOMAIN_INVEST, "合规部": DOMAIN_IT,
}

# ============================================================ category（枚举锁死）
CATEGORY_OTHER = "其他"
CATEGORIES: dict[str, list[str]] = {
    DOMAIN_IT: [
        "前端开发", "后端开发", "数据库", "缓存与中间件", "运维与DevOps",
        "云计算与基础设施", "分布式与架构设计", "测试与质量",
        "AI与大模型应用", "通用开发工具", CATEGORY_OTHER,
    ],
    DOMAIN_INVEST: [
        "衍生品与定价", "量化因子与选股", "资产配置与组合优化", "风险管理",
        "策略研究与回测", "固收与债券", "估值建模", "宏观与行业研究",
        "量化数据与工程", CATEGORY_OTHER,
    ],
}
ALL_CATEGORIES = {c for cs in CATEGORIES.values() for c in cs}

# L1 关键词 → category：每个关键词只归一个类（保证互斥，按 domain 分组防跨域吞噬）
CATEGORY_KEYWORDS: dict[str, dict[str, list[str]]] = {
    DOMAIN_IT: {
        "前端开发": [
            "web前端", "angular", "css", "html", "typescript", "vue", "react",
            "javascript", "前端", "sass", "less", "webpack", "vite", "eslint",
            "jest", "npm", "tauri", "jsx", "dom",
        ],
        "后端开发": [
            ".net", ".net core", "c#", "java", "spring", "spring boot",
            "python", "go", "golang", "node", "nodejs", "php", "asp.net",
            "后端", "rust", "c++", "c语言", "指针",
        ],
        "数据库": [
            "sqlserver", "mssql", "mysql", "postgresql", "mongodb", "oracle",
            "clickhouse", "数据库", "sql", "dba", "polardb", "gaussdb",
            "sqltransaction", "rollback", "事务",
        ],
        "缓存与中间件": [
            "redis", "kafka", "rocketmq", "rabbitmq", "消息队列", "缓存",
            "中间件", "mse", "dds",
        ],
        "运维与DevOps": [
            "k8s", "kubernetes", "docker", "devops", "linux", "nginx",
            "运维", "grafana", "gitlab", "jenkins", "prometheus", "监控",
            "powershell", "windows", "shell", "麒麟",
        ],
        "云计算与基础设施": [
            "云服务", "ecs", "rds", "vpc", "oss", "alb", "ack", "负载均衡",
            "云存储", "华为云", "阿里云", "azure", "云计算",
        ],
        "分布式与架构设计": [
            "分布式", "高并发", "高可用", "限流", "熔断", "幂等", "微服务",
            "架构", "一致性", "websocket",
        ],
        "测试与质量": [
            "测试", "单元测试", "debugging", "调试", "质量", "答疑", "解惑",
        ],
        "AI与大模型应用": [
            "ai", "大模型", "llm", "向量数据库", "rag", "chroma", "qdrant",
            "ollama", "embedding", "特征提取", "图像识别", "halcon", "图像处理",
        ],
        "通用开发工具": [
            "vscode", "git", "工具", "android sdk", "eclipse", "macos", "mac",
        ],
    },
    DOMAIN_INVEST: {
        "衍生品与定价": [
            "option", "期权", "future", "期货", "volatility", "波动率",
            "希腊字母", "greek", "hedge", "对冲", "定价", "pricing",
            "black-scholes", "delta", "gamma", "theta", "vega",
        ],
        "量化因子与选股": [
            "factor", "因子", "alpha", "选股", "多因子", "smart beta",
        ],
        "资产配置与组合优化": [
            "portfolio", "组合", "资产配置", "allocation", "再平衡",
            "rebalance", "markowitz",
        ],
        "风险管理": [
            "risk", "风险", "drawdown", "回撤", "beta", "var", "压力测试",
            "sharpe",
        ],
        "策略研究与回测": [
            "strategy", "策略", "backtest", "回测", "绩效", "夏普",
        ],
        "固收与债券": [
            "bond", "债券", "收益率", "利率", "yield", "固定收益", "久期",
        ],
        "估值建模": [
            "valuation", "估值", "pde", "monte carlo", "蒙特卡洛", "建模",
        ],
        "宏观与行业研究": [
            "macro", "宏观", "industry", "行业", "经济", "gdp", "通胀",
        ],
        "量化数据与工程": [
            "数据", "工程", "框架", "量化", "pipeline",
        ],
    },
}

# ============================================================ authority / 密级（L0）
# 精确优先，再前缀；官方文档 L1，问答社区 L2，默认 L3 待验证
AUTHORITY_EXACT = {
    "aliyun_ask": "L2",
    "cnblogs_qa": "L2",
    "stackexchange:quant": "L2",
}
AUTHORITY_PREFIX = (
    ("stackexchange:", "L2"),
    ("aliyun_", "L1"),   # aliyun_ecs 等官方文档（aliyun_ask 已被精确匹配截走）
    ("huawei_", "L1"),
)
DEFAULT_AUTHORITY = "L3"

# 密级初判：公开爬取 → L1 公开；用户 B 类 → L3 受限；C 类 → L2 内部
CLASSIFICATION_BY_SOURCE = {
    "crawl": "L1",     # 公开爬取
    "user": "L3",      # 用户贡献 / 日报 / B 类
    "review": "L2",    # C 类业务回顾
}
DEFAULT_CLASSIFICATION = "L1"


# ============================================================ 结果结构
@dataclass
class Classification:
    domain: str = DEFAULT_DOMAIN
    category: str = CATEGORY_OTHER
    category_method: str = "default"        # source_rule / keyword / llm / default
    authority_level: str = DEFAULT_AUTHORITY
    classification: str = DEFAULT_CLASSIFICATION  # 密级
    llm_needed: bool = False                # L1 未命中 → 需 LLM 精判
    llm_category_candidates: list[str] = field(default_factory=list)


# ============================================================ L0：domain 硬分流
def resolve_domain(source_name: str = "", department: str = "") -> tuple[str, str]:
    """返回 (domain, method)。method: source_rule / department / default。"""
    s = (source_name or "").strip()
    if s in SOURCE_DOMAIN_EXACT:
        return SOURCE_DOMAIN_EXACT[s], "source_rule"
    for prefix, dom in SOURCE_DOMAIN_PREFIX:
        if s.startswith(prefix):
            return dom, "source_rule"
    if department and department in DEPARTMENT_DOMAIN_MAP:
        return DEPARTMENT_DOMAIN_MAP[department], "department"
    return DEFAULT_DOMAIN, "default"


# ============================================================ L0：authority / 密级
def resolve_authority(source_name: str = "") -> str:
    s = (source_name or "").strip()
    if s in AUTHORITY_EXACT:
        return AUTHORITY_EXACT[s]
    for prefix, lvl in AUTHORITY_PREFIX:
        if s.startswith(prefix):
            return lvl
    return DEFAULT_AUTHORITY


def resolve_classification(source_kind: str = "crawl") -> str:
    return CLASSIFICATION_BY_SOURCE.get(source_kind, DEFAULT_CLASSIFICATION)


# ============================================================ L1：关键词分类（互斥仲裁）
def classify_by_keywords(text: str, domain: str, min_gap: int = 1) -> tuple[str, list[str]] | None:
    """关键词命中分类。返回 (category, 命中的关键词)；命中模糊返回 None 下沉 LLM。

    互斥仲裁：统计各候选类命中关键词数，取最多者；仅当第一名与第二名并列
    （差距 < min_gap，默认 1）才视为模糊返回 None——单关键词命中是明确信号，
    不轻易下沉；只有多类势均力敌（边界重叠）才交 LLM 精判，避免大类吞噬。
    """
    table = CATEGORY_KEYWORDS.get(domain)
    if not table:
        return None
    hay = (text or "").lower()
    scores: dict[str, int] = {}
    hits: dict[str, list[str]] = {}
    for cat, kws in table.items():
        matched = [kw for kw in kws if kw.lower() in hay]
        if matched:
            scores[cat] = len(matched)
            hits[cat] = matched
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    top_cat, top_n = ranked[0]
    second_n = ranked[1][1] if len(ranked) > 1 else 0
    if top_n - second_n < min_gap:
        return None  # 差距不足，下沉 LLM
    return top_cat, hits[top_cat]


def classify_by_keywords_best(text: str, domain: str) -> tuple[str, list[str]] | None:
    """兜底取最高分类：即便多类并列也返回命中数最多的类（并列取枚举顺序靠前的）。

    用于不调 LLM 的场景（存量回填 / LLM 不可用时），避免把有明确关键词信号的卡
    全部扔进「其他」。完全无命中时返回 None。
    """
    table = CATEGORY_KEYWORDS.get(domain)
    if not table:
        return None
    hay = (text or "").lower()
    best_cat, best_n, best_hits = "", 0, []
    for cat in CATEGORIES.get(domain, []):  # 按枚举顺序，并列时靠前的优先
        kws = table.get(cat, [])
        matched = [kw for kw in kws if kw.lower() in hay]
        if len(matched) > best_n:
            best_cat, best_n, best_hits = cat, len(matched), matched
    return (best_cat, best_hits) if best_n > 0 else None


def category_candidates(domain: str) -> list[str]:
    """供 LLM 精判的锁定枚举（含其他，不含已被规则命中的类）。"""
    return list(CATEGORIES.get(domain, [CATEGORY_OTHER]))
