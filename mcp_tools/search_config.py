# -*- coding: utf-8 -*-
"""检索配置：把每个旋钮落到检索流水线的某一步参数或分支。

对齐经验：配置字段必须真正控制检索阶段与参数，不能只存不执行；score 量纲统一为 0~1，
阈值与 score 同域。本模块只负责配置的承载与持久化，不参与检索计算。

持久化：knowledge_meta.db 的 search_config 表（单行 id=1，存 JSON）。缺表/缺行时
返回 DEFAULTS，调用方零配置即可用，且默认值 == 改造前行为（纯语义、无阈值、不生成答案），
保证零回归。
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from storage import KnowledgeStore

_TABLE = "search_config"
_ROW_ID = 1


@dataclass
class SearchConfig:
    """检索流水线旋钮。每个字段都映射到 search.py 流水线的一个明确阶段。"""

    # ---- 召回阶段 ----
    enable_bm25: bool = True              # 是否走关键词/BM25 召回（False=纯语义）
    # 检索前 LLM 改写收敛为三态：off（默认，不调 LLM）/ auto（长查询且关键词弱时）/ always。
    # enable_query_rewrite 仅保留旧调用兼容，不再作为主开关（构造时显式 True 会映射为 always）。
    search_rewrite_mode: str = "off"
    rewrite_min_chars: int = 20           # auto 模式触发改写的最小字符数
    rewrite_cache_ttl: int = 604800       # 改写缓存秒数（默认 7 天）
    enable_query_rewrite: bool = False    # [deprecated] 旧布尔开关，兼容映射到 search_rewrite_mode
    candidate_multiplier: int = 5         # 召回候选放大倍数（过滤+重排后仍凑够 k）
    candidate_min: int = 50               # 候选集下限

    # ---- 内存读模型 / 两级检索 / 单飞与缓存 ----
    enable_read_model: bool = True        # 是否启用内存读模型（卡片/向量/BM25 常驻）
    read_model_refresh_debounce_ms: int = 1000  # 写入后刷新防抖（合并 1 秒内多次变更）
    batch_fetch_size: int = 500           # 批量取卡分块大小（SQLite IN 上限内）
    enable_two_stage: bool = False        # 两级向量检索（低维粗排 + 全维精排），灰度后默认开启
    two_stage_min_cards: int = 5000       # 低于此规模走暴力检索
    projection_dim: int = 128             # 粗排投影维度
    coarse_k: int = 300                   # 粗排保留候选数（实测 200→128 维 recall@10=96%，300 达 100%）
    enable_singleflight: bool = True      # 同一查询并发单飞合并
    singleflight_timeout_ms: int = 3000   # 等待 leader 的超时（超时自行执行）
    enable_query_cache: bool = True       # 精确查询缓存
    query_cache_ttl: int = 1800           # 查询缓存秒数
    query_cache_max_entries: int = 2048   # 缓存条数上限
    enable_semantic_cache: bool = False   # 语义缓存开关（预留，默认关）
    semantic_cache_threshold: float = 0.96  # 语义命中阈值（预留）

    # ---- 融合 / 重排阶段 ----
    fusion_method: str = "rrf"            # rrf（互反秩融合，默认，量纲无关）/ weighted（加权和）
    rrf_k: int = 60                       # RRF 平滑常数
    semantic_weight: float = 1.0          # weighted 模式下语义分权重
    bm25_weight: float = 1.0              # weighted 模式下 BM25 分权重
    bm25_relevance_cap: float = 0.6       # rrf 模式下 BM25 对 relevance 的贡献上限（语义为主，BM25 补召回不主导排序）
    enable_rerank: bool = False           # cross-encoder 精排开关（默认关，需额外模型，预留扩展点）
    rerank_top_n: int = 20                # 精排候选窗口

    # ---- 过滤 / 截断阶段 ----
    max_k: int = 5                        # 最终返回条数（调用方 k 会覆盖此值）
    min_score: float = 0.0                # 最小相关度阈值（0~1，对 relevance 同域过滤；0=不过滤）

    # ---- 输出阶段 ----
    enable_answer: bool = False           # 是否允许生成 LLM 综合答案（默认关，守住「只返卡片」契约）
    answer_max_k: int = 5                 # 问答消费的卡片数上限
    solution_truncate: int = 300          # 列表里 solution 摘要截断长度（0=不截断）

    # ---- 对话模式（knowledge_chat）旋钮，与检索配置同表持久化 ----
    chat_enable: bool = True              # 对话模式总开关（查证模式始终可用）
    # 阈值已按本项目 bge 融合相关度分布校准：无关 query 有 ~0.6 硬噪声底，
    # 真正命中 top-1 ≥ 0.73。low 兼作噪声地板——低于它的候选直接丢弃，丢弃后为空即分支 C。
    # 旋钮名与《公开经验对话Agent设计方案》§七一致，均可通过 search_config_set 调整。
    chat_high_threshold: float = 0.75     # 强命中阈值，top-1 ≥ 此值走分支 A
    chat_low_threshold: float = 0.62      # 噪声地板/未命中阈值：候选相似度 < 此值丢弃；无幸存→分支 C；中间→分支 B
    chat_context_turns: int = 6           # 保留全文的近 N 轮（更早历史走 LLM 脱水）
    chat_max_cards: int = 5               # 注入生成上下文的卡片数上限
    chat_enable_conflict: bool = True     # 创新 1：冲突感知开关
    chat_enable_confidence_label: bool = True  # 创新 2：可信度标签开关
    chat_enable_source_trace: bool = True      # 创新 3：原始证据回源开关
    chat_enable_cross_library: bool = True     # 创新 6：跨库联动（关闭则只查公开库）
    chat_conflict_min_cards: int = 2      # 判定为冲突簇的最少卡片数

    # ---- 场景化答案适配（检索后判断卡片是否适用于当前场景）----
    chat_enable_adapt: bool = True        # 适配总开关（关闭则跳过 LLM 判定，零额外调用）
    chat_adapt_max_cards: int = 5         # 参与适配判定的卡片数上限（控制 token）

    # ---- 报错智能诊断（粘贴错误/日志时走归一化+检索+根因推断）----
    diagnosis_enable: bool = True         # 诊断总开关
    diagnosis_hit_threshold: float = 0.62  # 命中已有经验的相关度硬门槛（对齐 chat 噪声地板）
    diagnosis_llm_infer: bool = True      # 未命中时是否用 LLM 推断根因（关闭则纯规则+检索）
    diagnosis_max_input_chars: int = 4000  # 诊断输入截断长度，避免超长日志撑爆 prompt
    diagnosis_min_chars: int = 40         # 低于此长度不判定为报错，避免误伤普通提问

    # ---- 日报相关经验推送（push_relevant_cards）旋钮 ----
    # 推送是主动打扰，精度优先于召回：relevance 做硬门槛保证真相关，final_score 排序挑最优。
    push_enable: bool = True              # 推送总开关（关闭则 confirm 后不推送）
    # 阈值已按本项目实测校准：bge 融合 relevance 对无关卡存在 0.6 硬噪声底，
    # 原设计 0.45 会把噪声卡误推；提高到 0.65 才能保证"真相关"，宁可少推不可乱推。
    push_min_relevance: float = 0.65      # 硬门槛：卡片 similarity 低于此值排除（高于 0.6 噪声底）
    push_max_count: int = 3               # 单份日报最多推送张数
    push_per_topic: int = 2               # 单个 topic 最多取几张（避免一个主题占满配额）
    push_same_domain: bool = True         # 只推同域卡（False 则跨域检索）
    push_max_topics: int = 5              # 单份日报最多用几个 topic 检索（性能上限）

    # ---- 元数据 ----
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        # 旧布尔开关兼容：显式构造 enable_query_rewrite=True 等价于 always
        if self.enable_query_rewrite and self.search_rewrite_mode == "off":
            self.search_rewrite_mode = "always"
        if self.search_rewrite_mode not in ("off", "auto", "always"):
            self.search_rewrite_mode = "off"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def fingerprint(self) -> str:
        """配置指纹（不含 updated_at），用于查询缓存 key 的配置版本段。"""
        d = self.to_dict()
        d.pop("updated_at", None)
        return hashlib.md5(
            json.dumps(d, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SearchConfig":
        # 仅传入 d 中存在的合法字段；其余走 dataclass 默认值
        # （updated_at 用 default_factory，类上无属性，不能 getattr 取默认）。
        d = dict(d)
        # 旧持久化行（无 search_rewrite_mode）里的 enable_query_rewrite 只是历史默认快照，
        # 迁移时直接丢弃，避免把已确认关闭的改写又打开。
        if "search_rewrite_mode" not in d:
            d.pop("enable_query_rewrite", None)
        valid = {f: d[f] for f in cls.__dataclass_fields__ if f in d}
        return cls(**valid)


# 默认配置 == 改造前行为：纯语义为主、无硬阈值、不生成答案，保证零回归。
DEFAULTS = SearchConfig()

_config_cache: dict[int, SearchConfig] = {}


def _ensure_table(store: "KnowledgeStore") -> None:
    store.meta.execute(
        f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
        "id INTEGER PRIMARY KEY, config_json TEXT NOT NULL, updated_at REAL)"
    )
    store.meta.commit()


def get_config(store: Optional["KnowledgeStore"] = None) -> SearchConfig:
    """读取检索配置；无持久化时返回 DEFAULTS（零配置可用）。"""
    if store is None:
        from storage import get_store
        store = get_store()
    try:
        _ensure_table(store)
        row = store.meta.execute(
            f"SELECT config_json FROM {_TABLE} WHERE id=?", (_ROW_ID,)
        ).fetchone()
        if not row:
            return DEFAULTS
        d = json.loads(row["config_json"])
        return SearchConfig.from_dict(d)
    except Exception:
        return DEFAULTS


def set_config(updates: dict[str, Any],
               store: Optional["KnowledgeStore"] = None) -> SearchConfig:
    """部分更新配置并持久化；返回更新后的完整配置。未知字段忽略。"""
    cur = get_config(store)
    merged = cur.to_dict()
    for k, v in updates.items():
        if k in SearchConfig.__dataclass_fields__ and k != "updated_at":
            merged[k] = v
    merged["updated_at"] = time.time()
    cfg = SearchConfig.from_dict(merged)
    try:
        if store is None:
            from storage import get_store
            store = get_store()
        _ensure_table(store)
        store.meta.execute(
            f"INSERT OR REPLACE INTO {_TABLE} (id, config_json, updated_at) VALUES (?,?,?)",
            (_ROW_ID, json.dumps(cfg.to_dict(), ensure_ascii=False), cfg.updated_at),
        )
        store.meta.commit()
    except Exception:
        pass  # 持久化失败不影响本次调用使用 cfg
    _config_cache.clear()
    return cfg
