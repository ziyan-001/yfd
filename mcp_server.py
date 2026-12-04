# -*- coding: utf-8 -*-
"""MCP server：把 mcp_tools 里的确定性函数注册为 MCP 工具。

满足 A.10 验收口径「知识能力以 MCP / Skill 工具暴露」。
orchestrator 同进程直调 mcp_tools 纯函数（零 IPC 开销）；本文件提供可独立启动的
MCP server（stdio / streamable-http），供外部 agent 或调试客户端调用。

启动：python mcp_server.py            # stdio 传输
      python mcp_server.py --http     # streamable-http（默认 http://127.0.0.1:8765/mcp）
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

# 自举：把本文件所在的 knowledge 目录加入 sys.path，
# 使本服务可从任意 cwd 以 `python <绝对路径>/mcp_server.py` 启动（Trae mcp.json 不支持 cwd）。
_KNOWLEDGE_DIR = str(Path(__file__).resolve().parent)
if _KNOWLEDGE_DIR not in sys.path:
    sys.path.insert(0, _KNOWLEDGE_DIR)

from mcp.server.fastmcp import FastMCP

from models import (
    Admission, CacheResult, DedupResult, MaskResult, NormalizedDoc,
    PropagateResult, QualityFeatures, RawItem, RiskHit,
    TemplateCardDraft, TextItem,
)
from mcp_tools import admission, guardrail, normalize
from mcp_tools.cache_lookup import cache_lookup as _cache_lookup
from mcp_tools.dedup import dedup_resolve as _dedup_resolve
from mcp_tools.graph_propagate import graph_propagate as _graph_propagate
from mcp_tools.quality_features import quality_features as _quality_features
from mcp_tools.rule_mask import rule_mask as _rule_mask
from mcp_tools.search import get_card_detail as _get_card_detail
from mcp_tools.search import knowledge_search as _knowledge_search
from mcp_tools.search_answer import knowledge_answer as _knowledge_answer
from mcp_tools.search_config import get_config as _get_search_config
from mcp_tools.search_config import set_config as _set_search_config
from mcp_tools.template_extract import template_extract as _template_extract
from mcp_tools import experience_search as _experience_search
from mcp_tools import experience_review as _experience_review
from mcp_tools import experience_tools as _experience_tools
from mcp_tools import experience_summary as _experience_summary
from mcp_tools import feedback as _feedback
from mcp_tools import chat as _chat
from mcp_tools import expert_map as _expert
from mcp_tools import push_experience as _push
from mcp_tools.source_trace import get_card_source as _get_card_source
from gap_store import get_gap_config as _get_gap_config
from gap_store import set_gap_config as _set_gap_config
from storage import get_store

mcp = FastMCP("knowledge-review", host="127.0.0.1", port=8765, streamable_http_path="/mcp")


@mcp.tool()
def normalize_content(raw_item: RawItem, base_dir: str) -> NormalizedDoc:
    """把 RawItem 归一化为 NormalizedDoc 有序块（含图片 OCR）。

    Params:
      raw_item: 捕获入口的原始条目（文本 / 文件 / 自动抽取）。
      base_dir: 图片资源所在根目录（用于解析 image_assets 相对路径）。
    Returns:
      NormalizedDoc：有序 TextBlock / ImageBlock，含纯文本投影 plain_text()。
    Errors:
      图片路径不存在时 ImageBlock.ocr_text 留空，不抛异常。
    """
    return normalize.normalize_content(raw_item, Path(base_dir))


@mcp.tool()
def guardrail_scan(text: str) -> list[RiskHit]:
    """合规准入门确定性扫描：PII / 密钥前缀 / Shannon 高熵 / 提示注入。

    硬门，代码层，不可被 LLM 覆盖。高危命中即隔离、中危进脱敏分支。

    Params:
      text: 待扫描的纯文本（建议传 NormalizedDoc.plain_text()）。
    Returns:
      list[RiskHit]：每条含 level / category / matched / evidence / span。
    """
    return guardrail.guardrail_scan(text)


@mcp.tool()
def admission_decide(hits: list[RiskHit]) -> Admission:
    """硬门裁决：聚合 risk_hits → isolate / mask_required / admit。

    Params:
      hits: guardrail_scan 的输出。
    Returns:
      Admission：高危→ISOLATE，中危→MASK_REQUIRED，无命中→ADMIT。
    """
    return admission.admission_decide(hits)


@mcp.tool()
def rule_mask(text: str, hits: list[RiskHit]) -> MaskResult:
    """对 guardrail 命中执行确定性脱敏替换，输出可复现、可审计。

    Params:
      text: 原始文本。
      hits: guardrail_scan 命中（使用 span 定位，从后往前替换避免偏移）。
    Returns:
      MaskResult{masked_text, replacements[]}：PII 保留首尾打码，密钥→[REDACTED]，
      注入→[STRIPPED]，未知→[MASKED]。
    Errors:
      无合法 span 的命中被跳过；空文本 / 无命中返回原文。
    """
    return _rule_mask(text, hits)


@mcp.tool()
def template_extract(raw_text: str, min_confidence: float = 0.5) -> TemplateCardDraft:
    """对高结构匹配度的 QA 条目规则直抽成卡（零 LLM 调用）。

    解析含 YAML frontmatter 的 markdown（爬虫产出格式），拆分「## 问题 / ## 答案」，
    提取 question / solution / key_points，计算结构匹配置信度；仅当 ≥ min_confidence
    时 extracted=True 可直出，否则下沉 LLM。

    Params:
      raw_text: 完整 markdown（含 frontmatter）。
      min_confidence: 直出阈值，默认 0.5。
    Returns:
      TemplateCardDraft：含字段、structure_confidence、baseline_score、extracted。
    """
    return _template_extract(raw_text, min_confidence)


@mcp.tool()
def quality_features(doc: NormalizedDoc, meta: Optional[dict] = None) -> QualityFeatures:
    """对 NormalizedDoc 计算纯统计质量特征向量（无模型调用）。

    Params:
      doc: 归一化文档。
      meta: 可选来源权威信号，如 {"accepted": true, "answer_score": 25}（来自 frontmatter）。
    Returns:
      QualityFeatures：长度 / 信息密度 / 代码列表表格占比 / OCR 置信 / 权威分 / quality_score。
    """
    return _quality_features(doc, meta)


@mcp.tool()
def dedup_resolve(item: TextItem, corpus: Optional[list[TextItem]] = None) -> DedupResult:
    """多级去重与身份聚类：hash 精确 → MinHash-LSH 近重复 → embedding 语义近邻。

    Params:
      item: 待判定的新条目。
      corpus: 已知条目列表；缺省时从持久化存储加载全部历史条目（跨批次比对）。
    Returns:
      DedupResult：decision(exact_dup/near_dup/same_problem_diff_sol/new)、
      身份二元组 problem_cluster_id/solution_cluster_id、独立主域数、多源互证因子。
    Note:
      问题簇永不删除；同题多解并列保留。
    """
    if not corpus:
        corpus = get_store().dedup_corpus()
    return _dedup_resolve(item, corpus)


@mcp.tool()
def graph_propagate(
    corpus: Optional[list[TextItem]] = None,
    k: int = 5,
    high: float = 0.8,
    low: float = 0.3,
    sim_threshold: float = 0.3,
) -> list[PropagateResult]:
    """相似图上的带阻尼标签传播 + 三区路由（§7.3，TF-IDF+SVD 降级建图）。

    Params:
      corpus: 条目列表（带 label 的为种子锚点）；缺省时从持久化存储加载全部条目及其种子标签。
      k: 每个节点取 top-k 邻居参与传播。
      high / low: 三区阈值，≥high→采纳，≤low→拒绝，中间→下沉 LLM。
      sim_threshold: 邻居相似度下限，低于此值不参与传播（避免全连接稀释）。
    Returns:
      list[PropagateResult]：每节点 confidence + zone(HIGH/LOW/MID) + 贡献邻居。
    Note:
      无种子时返回结构态（全部 MID），需调用方补种子或走 LLM 全量标注。
    """
    if not corpus:
        corpus = get_store().items_with_labels()
    return _graph_propagate(corpus, k=k, high=high, low=low, sim_threshold=sim_threshold)


@mcp.tool()
def cache_lookup(normalized_text: str, embedding: Optional[list[float]] = None) -> CacheResult:
    """结果缓存命中查询（接口桩，能力边界透明）。

    Params:
      normalized_text: 归一化文本，用于 hash_exact 精确命中。
      embedding: 可选 query 向量；传入时 hash 未命中后走 embedding_nn 语义命中（余弦≥阈值）。
    Returns:
      CacheResult：命中返回 reused_card_id；未命中标注 cache_backend / embedding 状态。
    Note:
      hash_exact 走持久化缓存（跨批次有效）；embedding_nn 走语义近邻，模型不可用时自动降级。
    """
    return _cache_lookup(normalized_text, embedding, store=get_store())


@mcp.tool()
def knowledge_search(
    query: str,
    k: int = 5,
    library: Optional[str] = None,
    domain: Optional[str] = None,
    category: Optional[str] = None,
) -> list[dict]:
    """语义检索知识库（Agent 消费知识的入口）：query 经 bge 编码后余弦近邻 top-k。

    Params:
      query: 用户自然语言问题。
      k: 返回条数，默认 5。
      library / domain / category: 可选过滤（三层库 + 域隔离检索口径）。
    Returns:
      list[dict]：按 final_score 降序，每条含 card_id / similarity / question / solution 摘要 /
      domain / category / source_url / quality_score / problem_cluster_id /
      score_breakdown（可解释打分）/ retrieval（命中来源 semantic/bm25）。
    Note:
      语义(bge) + 关键词(BM25) 混合召回；embedding 不可用时自动退化为 BM25-only，
      query 为空返回 []，不阻塞。默认只返卡片、不生成答案。
    """
    return _knowledge_search(query, k=k, store=get_store(),
                             library=library, domain=domain, category=category)


@mcp.tool()
def get_card_detail(card_id: str) -> Optional[dict]:
    """取单张经验卡片的完整内容（solution 不截断），用于点开查看详情。

    Params:
      card_id: 卡片 id（来自 knowledge_search 结果）。
    Returns:
      dict：完整卡片字段；不存在返回 None。
    """
    return _get_card_detail(card_id, store=get_store())


@mcp.tool()
def knowledge_answer(
    query: str,
    k: int = 5,
) -> dict:
    """基于检索结果的强约束问答（opt-in）：先检索 top-k 卡片，再让 LLM 仅依据卡片回答。

    硬性约束：只能使用卡片内字段，引用必须用 [card_id] 标注，引用会被校验是否来自本次
    检索（剔除幻觉引用）；检索为空或卡片不足时明确说明「未覆盖」，不编造。
    默认 knowledge_search 不生成答案；需要一句话回答时调用本工具。

    Params:
      query: 用户问题。
      k: 消费的检索卡片数，默认 5。
    Returns:
      dict：{answer, grounded, citations:[{card_id, question, similarity}], cards:[...], meta}。
      LLM 不可用时 answer=None，但 cards 仍返回。
    """
    return _knowledge_answer(query, k=k, store=get_store())


@mcp.tool()
def search_config_get() -> dict:
    """读取当前检索配置（每个旋钮都映射到检索流水线的某一步）。"""
    return _get_search_config(get_store()).to_dict()


@mcp.tool()
def search_config_set(updates: dict) -> dict:
    """部分更新检索配置并持久化（未知字段忽略）。返回更新后的完整配置。

    常用旋钮：enable_bm25 / search_rewrite_mode(off|auto|always，默认 off) / fusion_method(rrf|weighted) /
    min_score(0~1) / max_k / semantic_weight / bm25_weight / solution_truncate /
    enable_read_model / enable_two_stage / enable_singleflight / enable_query_cache。
    例：{"min_score": 0.3, "fusion_method": "weighted", "bm25_weight": 0.5}
    """
    return _set_search_config(updates, get_store()).to_dict()


# ============================================================= 缺口闭环配置工具
@mcp.tool()
def gap_config_get() -> dict:
    """读取缺口闭环配置（缺口识别 / 邀请 / 闭合的全部阈值）。"""
    return _get_gap_config().to_dict()


@mcp.tool()
def gap_config_set(updates: dict) -> dict:
    """部分更新缺口闭环配置并持久化；支持 {"_profile": "test" | "prod"} 一键切换预设。

    常用键：gap_enable / gap_signal_low_relevance / gap_covered_relevance /
    gap_upgrade_score / gap_upgrade_min_users / gap_upgrade_distinct_users /
    gap_invite_priority / gap_invite_cooldown / gap_invite_daily_cap /
    gap_invite_global_rate / gap_resolve_relevance。
    例：{"_profile": "test"} 或 {"gap_upgrade_min_users": 2, "gap_invite_priority": 2.0}
    """
    return _set_gap_config(updates).to_dict()


# ============================================================= 经历总结 Agent 工具
@mcp.tool()
def experience_search(
    query: str = "",
    k: int = 5,
    user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    min_score: float = 0.0,
) -> dict:
    """经历检索：BM25 召回个人经历碎片（可按人/项目/时间窗过滤）。空 query 退化为窗口过滤。

    score 归一化到 0~1（本次最高分=1.0），原始分见 raw_score；min_score 过滤低分结果（仅 bm25 模式）。
    """
    return _experience_search.experience_search(
        query=query, k=k, user_id=user_id, project_id=project_id,
        date_from=date_from, date_to=date_to, min_score=min_score)


@mcp.tool()
def experience_review(
    user_id: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    project_id: Optional[str] = None,
    query: str = "",
    include_cards: bool = True,
    card_limit: int = 10,
) -> dict:
    """经历回顾聚合（零 LLM）：按人/期间/项目返回统计、项目归纳、关键进展、决策、阻塞与贡献卡。

    query 仅在期间窗口内收窄，不扩大时间范围；空结果返回明确空态，不编造内容。
    """
    return _experience_review.experience_review(
        user_id=user_id, date_from=date_from, date_to=date_to,
        project_id=project_id, query=query,
        include_cards=include_cards, card_limit=card_limit,
    )


@mcp.tool()
def project_timeline(user_id: str, project_id: str) -> dict:
    """项目时间线：某人在某项目上的所有碎片 + 日报，按时间升序。"""
    return _experience_tools.project_timeline(user_id, project_id) or {}


@mcp.tool()
def period_report_generate(
    user_id: str, start: str, end: str, with_llm: bool = False,
) -> dict:
    """期间报告草稿：start~end（YYYY-MM-DD）内碎片分桶+证据校验渲染为 markdown。

    with_llm=True 追加 LLM 摘要（不可用降级，不影响主体）。
    """
    return _experience_tools.period_report_generate(user_id, start, end, with_llm=with_llm)


@mcp.tool()
def growth_trajectory(
    user_id: str, topic: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> dict:
    """成长轨迹：按周聚合某人经历指标，返回时间序列 markdown。"""
    return _experience_tools.growth_trajectory(user_id, topic=topic, date_from=date_from, date_to=date_to)


@mcp.tool()
def decision_recall(
    user_id: str, date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> dict:
    """决策回忆录：窗口内碎片的 decisions 字段按时间排列。"""
    return _experience_tools.decision_recall(user_id, date_from=date_from, date_to=date_to)


@mcp.tool()
def period_diff(user_id: str, start_a: str, end_a: str, start_b: str, end_b: str) -> dict:
    """两期对比：对比 start_a~end_a 与 start_b~end_b 的碎片主题分布与新增内容。"""
    return _experience_tools.period_diff(user_id, start_a, end_a, start_b, end_b)


@mcp.tool()
def evidence_grounded_summary(
    query: str = "", fragment_ids: Optional[list] = None, k: int = 15,
    user_id: Optional[str] = None, project_id: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> dict:
    """证据可溯源总结：LLM 结构化归纳，每条论断绑真实 fragment/capture id（越界引用剔除防幻觉）；LLM 不可用降级为拼接。"""
    return _experience_summary.evidence_grounded_summary(
        query=query, fragment_ids=fragment_ids, k=k, user_id=user_id,
        project_id=project_id, date_from=date_from, date_to=date_to)


@mcp.tool()
def quality_aware_summary(
    query: str = "", fragment_ids: Optional[list] = None, k: int = 15,
    user_id: Optional[str] = None, project_id: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> dict:
    """质量感知总结：证据可溯源总结 + A 类卡验证分层（verified/disputed/pending）+ 真实反馈统计。"""
    return _experience_summary.quality_aware_summary(
        query=query, fragment_ids=fragment_ids, k=k, user_id=user_id,
        project_id=project_id, date_from=date_from, date_to=date_to)


@mcp.tool()
def experience_trust_report(user_id: Optional[str] = None, limit: int = 200) -> dict:
    """经历信任报告：统计证据覆盖/敏感占比/B→A 提炼卡验证分层/真实反馈事件。"""
    return _experience_summary.experience_trust_report(user_id=user_id, limit=limit)


@mcp.tool()
def summary_with_redaction(
    query: str = "", fragment_ids: Optional[list] = None, k: int = 15,
    user_id: Optional[str] = None, project_id: Optional[str] = None,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> dict:
    """密级感知汇总：按碎片最高密级分级脱敏（全密级 PII；L3+ 额外脱敏项目名），返回脱敏前后 + 替换清单。"""
    return _experience_summary.summary_with_redaction(
        query=query, fragment_ids=fragment_ids, k=k, user_id=user_id,
        project_id=project_id, date_from=date_from, date_to=date_to)


# ============================================================= 反馈板块（质量闭环）
@mcp.tool()
def submit_feedback(
    card_id: str,
    feedback_type: str,
    scene: str = "",
    user_id: str = "",
) -> dict:
    """对 A 类卡提交反馈，写入即重算置信度/权威等级（闭环）。

    feedback_type: solved（已验证有用）/ unsolved（没用/误导）/ disputed（有争议）。
    同一 (card, type, scene, user) 24h 内防刷去重。返回 {ok, card_quality, ...}。
    """
    return _feedback.submit_feedback(
        card_id=card_id, feedback_type=feedback_type,
        scene=scene, user_id=user_id)


@mcp.tool()
def get_card_quality(card_id: str) -> Optional[dict]:
    """取单张 A 类卡的质量信号摘要（confidence/solved/unsolved/verify_count/authority_level/disputed）。"""
    return _feedback.get_card_quality(card_id)


@mcp.tool()
def feedback_stats(
    card_id: Optional[str] = None,
    user_id: Optional[str] = None,
    scene: Optional[str] = None,
    limit: int = 50,
) -> dict:
    """反馈事件统计：按类型聚合计数 + 最近事件列表。参数全可空（空=不过滤）。"""
    return _feedback.feedback_stats(
        card_id=card_id, user_id=user_id, scene=scene, limit=limit)


# ============================================================= 对话模式（knowledge_chat）
@mcp.tool()
def knowledge_chat(
    query: str,
    session_id: Optional[str] = None,
    user_id: str = "",
    k: Optional[int] = None,
    max_classification: str = "L4",
    project_id: str = "",
) -> dict:
    """公开经验对话模式（与 knowledge_answer 并列）：卡片 + 模型自身知识 + 个人碎片，
    可溯源、可长程对话，叠加冲突感知 / 置信度标注 / 原始证据回源 / 跨库联动 4 项创新。

    按检索结果分三分支输出（命中冲突簇时优先走冲突呈现，不选边）：
      A 强命中（top-1 ≥ chat_high_threshold）：以卡片为主，可结合通用知识推理
      B 弱命中：开头提示相关性一般，结合参考与通用知识回答
      C 未命中：先声明无依据，再自由回答；跨库时若个人记录有命中则提示
    正文引用句末标 [card_id]/[fragment_id]，末尾附参考卡片列表（含可信度标签）。

    Params:
      query: 用户问题。
      session_id: 会话 id，为空自动新建（长程对话传同一个）。
      user_id: 调用方 id，用于个人碎片隔离（跨库联动）。
      k: 覆盖注入上下文的卡片数。
      max_classification: 调用方密级上限（L0~L4，默认 L4 不额外限制）。
      project_id: 选定项目（需为该项目的负责人或成员）；只召回该项目的团队经验卡，
        并固定输出「开发时需要规避的点 / 上线注意事项 / 已知坑」。为空则不启用项目模式。
    Returns:
      dict：{ok, session_id, answer, branch, conflict, citations, references,
             top_similarity, rewritten_query, degraded, llm_available, meta}
    """
    return _chat.knowledge_chat(query, session_id=session_id, user_id=user_id,
                                k=k, store=get_store(),
                                max_classification=max_classification,
                                project_id=project_id)


@mcp.tool()
def get_card_source(card_id: str, query: str = "") -> dict:
    """原始证据回源（创新 3）：取卡片对应的原始爬取 markdown，高亮与 query/问题相关的句子。

    Params:
      card_id: 卡片 id。
      query: 可选，用于更精准地定位高亮命中句（通常传当前用户问题）。
    Returns:
      dict：{available, card_id, source_name, source_url, file_path, raw_question,
             excerpt, highlighted_sentences}。个人提炼/mock 卡无原始文件时 available=False。
    """
    return _get_card_source(card_id, query=query, store=get_store())


@mcp.tool()
def chat_lock_solution(session_id: str, solution_cluster: str = "",
                       problem_cluster: str = "") -> dict:
    """创新 1：用户在冲突呈现后选定某方案（"按 A 继续"），锁定该方案簇，后续轮次优先同簇。"""
    return _chat.chat_lock_solution(session_id, solution_cluster=solution_cluster,
                                    problem_cluster=problem_cluster)


@mcp.tool()
def chat_list_sessions(user_id: Optional[str] = None, limit: int = 50) -> list:
    """列出对话会话（按更新时间倒序）。user_id 为空则列全部。"""
    return _chat.chat_list_sessions(user_id=user_id, limit=limit)


@mcp.tool()
def chat_get_messages(session_id: str, limit: Optional[int] = None) -> list:
    """取某会话的全部消息（含 assistant 的 cited_cards 快照），用于回显历史。"""
    return _chat.chat_get_messages(session_id, limit=limit)


@mcp.tool()
def push_report_experience(report_id: str, max_classification: str = "L4") -> dict:
    """日报相关经验推送：对已确认（confirmed）日报，用当日碎片 topic 检索公开经验库，
    把强相关卡片写回日报 pushed_public_refs（幂等，重复调用不重复推）。

    两级过滤：relevance ≥ push_min_relevance（硬门槛）→ final_score 排序 → top-M。
    只推同域（push_same_domain 可关）；无合适经验则不推、不报错。

    Params:
      report_id: 日报 id。
      max_classification: 调用方密级上限（L0~L4，默认 L4 不额外限制）。
    Returns:
      dict：{ok, report_id, user_id, domain, topics, fallback, pushed, count, skipped}
    """
    return _push.push_relevant_cards(report_id, store=get_store(),
                                     max_classification=max_classification)


@mcp.tool()
def expert_search(query: str = "", topic: str = "", domain: str = "",
                  limit: int = 3, viewer_id: str = "") -> dict:
    """按问题或主题检索专家（只读公开画像索引，附推荐理由与证据统计）。

    隐私过滤在返回前完成：默认私密、未同意、离职、长期不活跃、不可见主题均不返回。
    """
    return _expert.expert_search(
        query=query or None, topic=topic or None, domain=domain or None,
        limit=limit, viewer_id=viewer_id or None)


@mcp.tool()
def expert_profile(user_id: str, viewer_id: str = "") -> dict:
    """查看专家主页（本人看全部；他人按可见范围 / 匿名 / 字段开关裁剪）。"""
    return _expert.expert_profile(user_id, viewer_id=viewer_id or None)


@mcp.tool()
def route_expert(question: str, domain: str = "", limit: int = 3,
                 viewer_id: str = "") -> dict:
    """把问题路由到最合适的专家：抽取主题 → 主题分 + 解决率 + 活跃度排序。"""
    return _expert.route_expert(question, domain=domain or None,
                                limit=limit, viewer_id=viewer_id or None)


@mcp.tool()
def request_expert(to_user: str, question: str, anonymous: bool = False,
                   from_user: str = "") -> dict:
    """站内 / 匿名求助专家：频率限制 + 站内通知；专家接受后再建立联系。"""
    return _expert.request_expert(to_user, question, anonymous=anonymous,
                                  from_user=from_user or None)


@mcp.tool()
def update_expert_profile(user_id: str, patch: dict,
                          visibility: Optional[dict] = None) -> dict:
    """本人编辑专家画像与隐私设置（立即生效并写审计日志）。"""
    return _expert.update_expert_profile(user_id, patch, visibility=visibility)


def main() -> None:
    if "--http" in sys.argv:
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
