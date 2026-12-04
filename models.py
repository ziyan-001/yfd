# -*- coding: utf-8 -*-
"""审核链路的数据模型，口径对齐：
  - RawItem        ← 《整体骨架脉络》附录 C.4
  - NormalizedDoc  ← 《审核Agent方案》§四（有序块 / 纯文本投影）
  - RiskHit / Admission / TraceStep ← 《审核Agent方案》§五、§十、§十二

所有跨模块流转的结构化对象都定义在此，避免各模块各写一套导致契约漂移。
"""
from __future__ import annotations

import time
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# 捕获入口：统一 RawItem
# ---------------------------------------------------------------------------
class EntryType(str, Enum):
    QUICK_INPUT = "quick_input"
    CLI_API = "cli_api"
    FILE = "file"
    AUTO_EXTRACT = "auto_extract"
    UNANSWERED = "unanswered"


class RawItem(BaseModel):
    raw_id: str
    entry_type: EntryType
    raw_text: str = ""
    source: str = ""
    contributor: str = ""
    timestamp: float = Field(default_factory=time.time)
    # 文件入口已下载到本地 assets 的图片相对路径列表（由解析阶段填充）
    image_assets: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 归一化：NormalizedDoc 有序块
# ---------------------------------------------------------------------------
class BlockKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"


class TextBlock(BaseModel):
    block_id: str
    kind: BlockKind = BlockKind.TEXT
    text: str = ""


class ImageBlock(BaseModel):
    block_id: str
    kind: BlockKind = BlockKind.IMAGE
    asset_id: str = ""
    ocr_text: str = ""
    ocr_conf: float = 0.0
    img_kind: str = ""
    phash: str = ""
    anchor_block_id: str = ""


Block = TextBlock | ImageBlock


class NormalizedDoc(BaseModel):
    doc_id: str
    source_type: str = ""
    contributor: str = ""
    timestamp: float = Field(default_factory=time.time)
    blocks: list[Block] = Field(default_factory=list)

    def plain_text(self) -> str:
        """§4.2 纯文本投影：ImageBlock 在锚点内联展开为 [图片·类型] OCR文字：……。

        低置信图片 ocr_text 为空时标注「含图示，见原图」，不臆测图意（§4.3）。
        """
        parts: list[str] = []
        for blk in self.blocks:
            if isinstance(blk, TextBlock):
                if blk.text:
                    parts.append(blk.text)
            else:
                label = blk.img_kind or "图片"
                if blk.ocr_text:
                    parts.append(f"[图片·{label}] OCR文字：{blk.ocr_text}")
                else:
                    parts.append(f"[图片·{label}] 含图示，见原图")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# 审核链路：风险 / 裁决 / 留痕
# ---------------------------------------------------------------------------
class RiskLevel(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    NONE = "none"


class RiskHit(BaseModel):
    level: RiskLevel
    category: str  # pii / secret / injection / domain / ...
    matched: str
    evidence: str = ""
    span: list[int] = Field(default_factory=list)  # [start, end] 在扫描文本中的位置


class Admission(str, Enum):
    ISOLATE = "isolate"                  # 高危 → 隔离区，终止，不调 LLM
    MASK_REQUIRED = "mask_required"      # 中危 → 强制脱敏分支
    ADMIT = "admit"                      # 正常放行，继续后续链路
    REJECT = "reject"                    # 空/无有效内容 → 拒绝，不入库不调 LLM（防垃圾卡）
    PENDING_LLM = "pending_llm"          # LLM 不可用 → 滞留，零丢失


class TraceStep(BaseModel):
    """§12.3 决策链留痕：每级输入摘要 / 命中 / 裁决，可回放。"""
    stage: str
    decision: str
    detail: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# MCP 工具返回模型（对齐 §12.1 契约）
# ---------------------------------------------------------------------------
class MaskReplacement(BaseModel):
    category: str
    original: str
    masked: str
    span: list[int] = Field(default_factory=list)


class MaskResult(BaseModel):
    """rule_mask 输出：脱敏文本 + 可审计的替换记录。"""
    masked_text: str = ""
    replacements: list[MaskReplacement] = Field(default_factory=list)


class TemplateCardDraft(BaseModel):
    """template_extract 输出：规则直抽的卡片草稿 + 结构匹配置信度。"""
    question: str = ""
    solution: str = ""
    key_points: list[str] = Field(default_factory=list)
    source_url: str = ""
    source_name: str = ""
    tags: list[str] = Field(default_factory=list)
    accepted: Optional[bool] = None
    answer_score: Optional[float] = None
    baseline_score: float = 0.0
    structure_confidence: float = 0.0
    extracted: bool = False


class QualityFeatures(BaseModel):
    """quality_features 输出：纯统计质量特征向量（§7.1 一级，无模型调用）。"""
    char_count: int = 0
    code_block_count: int = 0
    code_ratio: float = 0.0
    list_item_count: int = 0
    table_count: int = 0
    image_count: int = 0
    avg_ocr_conf: float = 0.0
    field_completeness: float = 0.0
    info_density: float = 0.0
    has_accepted: bool = False
    answer_score: float = 0.0
    quality_score: float = 0.0


class DedupDecision(str, Enum):
    EXACT_DUP = "exact_dup"                      # hash 完全重复 → 合并
    NEAR_DUP = "near_dup"                        # MinHash 近重复 → 合并
    SAME_PROBLEM_DIFF_SOL = "same_problem_diff_sol"  # 同题多解 → 并列
    NEW = "new"                                  # 独立新知识


class DedupResult(BaseModel):
    """dedup_resolve 输出：身份二元组 + 裁决 + 多源互证因子。"""
    item_id: str
    decision: DedupDecision
    problem_cluster_id: str = ""
    solution_cluster_id: str = ""
    duplicate_of: str = ""
    independent_domains: int = 1
    corroboration_factor: float = 1.0
    similarity: float = 0.0
    level: str = ""


class PropagateZone(str, Enum):
    HIGH = "high"    # 高确定区：采纳传播结果，不调 LLM
    LOW = "low"      # 低确定垃圾区：规则拒绝
    MID = "mid"      # 中间模糊区：下沉 LLM


class PropagateResult(BaseModel):
    """graph_propagate 输出：传播置信 + 三区路由标记（§7.3）。"""
    item_id: str
    confidence: float = 0.0
    zone: PropagateZone = PropagateZone.MID
    neighbor_labels: list[str] = Field(default_factory=list)
    method: str = ""
    propagated: bool = False   # 是否参与过传播（种子 或 有相似邻居）；False=冷启动，恒 MID
    is_seed: bool = False      # 是否带标签种子（路由恒 HIGH，不受阈值影响）


class CacheResult(BaseModel):
    """cache_lookup 输出：命中复用或空。"""
    hit: bool = False
    cache_type: str = ""       # hash_exact / embedding_nn / none
    reused_card_id: str = ""
    message: str = ""


class TextItem(BaseModel):
    """dedup_resolve / graph_propagate 的通用输入项。label 为可选种子标签。"""
    item_id: str
    text: str
    source_url: str = ""
    label: Optional[float] = None


class CardRecord(BaseModel):
    """持久化的知识卡片记录（存储层 cards 表的行映射）。"""
    card_id: str
    doc_id: str = ""
    question: str = ""
    solution: str = ""
    key_points: list[str] = Field(default_factory=list)
    source_url: str = ""
    source_name: str = ""
    source_type: str = ""                 # 公开导入 / 个人提炼 / AI 生成 / 反馈产生
    contributor_id: str = ""              # 贡献人；公开爬取为 system
    contributed_date: str = ""            # 贡献日期 YYYY-MM-DD
    origin_report_id: str = ""            # B→A 提炼来源日报 id；公开爬取为空
    project_id: str = ""                   # 所属项目（仅团队项目经验卡；个人卡为空）
    assets: list[str] = Field(default_factory=list)  # 图片/附件本地相对路径列表
    tags: list[str] = Field(default_factory=list)
    accepted: Optional[bool] = None
    answer_score: Optional[float] = None
    quality_score: float = 0.0
    problem_cluster_id: str = ""
    solution_cluster_id: str = ""
    normalized_hash: str = ""
    status: str = "published"      # 四态：inbox / pending / published / archived（disputed 为独立标记）
    # ---- 分域 + 自动归类（taxonomy，对齐《整体骨架脉络》附录 D.3/E.2）----
    domain: str = "it"                       # it / investment
    category: str = "其他"                    # 一级分类，枚举锁死
    category_method: str = "default"          # source_rule / keyword / llm / default（不是置信度）
    classification: str = "L1"                # 密级 L0公开/L1内部/L2秘密/L3机密/L4绝密
    authority_level: str = "L3"               # L0官方~L4待确认
    # ---- 贝叶斯 Beta 置信（对齐《整体骨架脉络》附录 D.3 / 质量溯源 §3）----
    confidence: float = 0.0         # 审核初始置信 c（先验均值，三因子加权）
    posterior_mean: float = 0.0     # Beta 后验均值 α/(α+β) = 实际展示置信
    posterior_var: float = 0.0      # 证据充分度（后验方差，越小越确定）
    alpha: float = 0.0              # Beta α = α₀ + solved
    beta: float = 0.0               # Beta β = β₀ + unsolved
    solved: int = 0                 # 反馈：被采纳/验证有用次数
    unsolved: int = 0               # 反馈：未解决/误导次数
    verify_count: int = 0           # 累计验证次数（权威等级升降阈值用）
    last_verified_at: float = 0.0
    # ---- 发布控制（对齐质量溯源 §5 状态机）----
    visibility: str = "public"      # public / team / personal
    disputed: bool = False          # 冲突标记 → 检索降权 dispute_factor=0.5
    corroboration_factor: float = 1.0  # 多源互证因子（dedup 产出）
    propagate_zone: str = ""        # graph_propagate 三区路由：high / mid / low / ""
    # final_score 不再持久化，由检索时实时计算（见 mcp_tools/confidence.final_score）
    decision_chain: str = "[]"      # 决策链留痕 JSON（持久化，可回放 §12.3）
    # ---- LLM Skill 复核产物（card_critic / mask_verify，对齐 §8.2/§8.4）----
    critic_defects: str = "[]"      # card_critic 缺陷清单 JSON（rubric_item/evidence/blocking）
    mask_verified: str = ""         # mask_verify 结果：pass / over / under / pending / ""
    mask_quality: float = 0.0       # 脱敏质量分 0~1（mask_verify 产出）
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
