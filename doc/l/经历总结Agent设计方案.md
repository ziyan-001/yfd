# 经历总结 Agent · 设计方案

> **文档性质**：设计讨论记录（2026-12-02），记录"经历总结 Agent"的定位、所需 MCP 工具与创新点。文中明确区分「已有基础」（代码已具备）与「待实现提议」，避免把规划写成已完成。
> **关联文档**：[全链路梳理与断点排查](./全链路梳理与断点排查.md) · [数据模型与字段定义](./数据模型与字段定义.md) · [模块文件索引](./模块文件索引.md) · [日报Agent](./日报Agent.md) · [前端方案设计](./前端方案设计.md)

---

## 一、定位与边界

项目已存在两个 Agent，本 Agent 不重复造轮子，定位为**消费侧 + 回溯侧**：

| Agent | 输入 | 输出 | 时间粒度 | 状态 |
|---|---|---|---|---|
| 审核 Agent（orchestrator） | 公开爬取条目 | A 类经验卡片入库 | 单条 | ✅ 已实现 |
| 日报 Agent（daily-report-agent） | 当日碎片 | 日报草稿 | 天 | ✅ 已实现（周末/月末自动归并） |
| 经历总结 Agent（本方案） | 任意区间碎片 + 日报 + A 类卡 + 项目 | 期间报告 / 经历回溯 / 成长画像 | 任意期间、跨项目、可回溯 | ✅ 工具层与对话聚合均已实现（2026-12-02） |

核心差异：日报 Agent 只管"日聚合"，本 Agent 管"跨日回溯 + 任意期间 + 质量感知 + 证据溯源"，并已聚合进对话 Agent。它的独特性不在"生成总结"（LLM 都会），而在能调用项目独有的底层数据资产，同时把这部分经历贡献的 A 类卡一并展开。

---

## 二、项目独有的数据资产（差异化的根基）

别人在"原始文本"层做总结，本项目可以在"带证据、带质量、带时间、带冲突"的第 2、3 层做总结。这条数据链是现成的：

```
capture（原始截图/文本，证据本源）
  → fragment（evidence 锚定 + topic/type/project 多维标签）        [fragment_store.py]
  → daily_report（按日聚合 + 敏感纯继承）                          [daily_report_store.py]
  → A 类卡（质量信号 + 反馈验证 + 冲突标记）                       [storage.py / mcp_tools]
```

各层已具备的关键字段：

| 资产 | 所在层 | 字段 | 状态 |
|---|---|---|---|
| evidence 证据链 | fragment | `evidence: {断言: [capture_id]}` | ✅ 已有 |
| 多维标签 | fragment | `topic` / `experience_type`(decision/pitfall/result/reflection) / `bucket` / `project_id` | ✅ 已有（L2 回填） |
| 时间锚点 | fragment + project | `date` / `week` / `project_id` → `project.start_date/end_date` | ✅ fragment 已有；projects 表已建表入库（《数据模型》§4.4，mock 9 条联通导入，碎片 project_id 已回填，见 [project_store.py](file:///d:/Personal/yfd/knowledge/project_store.py)） |
| 质量信号 | A 类卡 | `confidence`（贝叶斯后验）/ `authority_level`(L0-L4) / `disputed` | ✅ 已有 |
| 反馈验证 | A 类卡 | `solved` / `unsolved` / `verify_count` | ✅ **已接通**：[feedback.py](file:///d:/Personal/yfd/knowledge/mcp_tools/feedback.py) 暴露 `submit_feedback`（写库即重算置信度/权威等级）+ `get_card_quality` + `feedback_stats`；mock 种子卡三层分层（verified/disputed/pending） |
| 密级 / 可见性 | fragment + 卡 | `contains_sensitive` / `classification` / `visibility` | ✅ 已有（fragments 表本轮补 `classification` 列 + mock 回填，L1/L2/L3 分布；驱动密级感知汇总分级脱敏） |
| 脱敏能力 | mcp_tools | `rule_mask`（确定性、可复现、可审计） | ✅ 已有 |
| 周期报骨架 | daily_reports | `report_type`(daily/weekly/monthly) + 唯一索引三元组 | ✅ 已有 |

---

## 三、所需 MCP 工具清单

`mcp_server.py` 已注册个人经历、碎片、日报与期间汇总相关工具。当前缺口不在工具层，而在对话 Agent 尚未按意图调用这些工具，也没有把经历概览与贡献卡片聚合展示。

### 基础层（地基，能跑通的最低配置）

| 工具 | 作用 | 现状 |
|---|---|---|
| `experience_search` | 碎片语义/关键词检索，支持按人/项目/期间过滤 | ✅ 已实现，见 [experience_search.py](../mcp_tools/experience_search.py)；已接入对话经历路由 |
| `period_report_generate` | 任意 start~end 生成期间报告草稿 | ✅ 已实现，见 [experience_tools.py](../mcp_tools/experience_tools.py) |
| `project_timeline` | 查某人在某项目的经历时间线 | ✅ 已实现，见 [experience_tools.py](../mcp_tools/experience_tools.py) |
| `experience_review` | 聚合经历概览、关键进展、决策、贡献卡片，供对话直接消费 | ✅ 已实现，见 [experience_review.py](../mcp_tools/experience_review.py) 与 §五 |

### 创新层（差异化卖点，见 §四）

`evidence_grounded_summary`、`quality_aware_summary`、`growth_trajectory`、`decision_recall`、`summary_with_redaction`、`period_diff`、（远期）`dehydrate`。

---

### 与现有检索子系统的复用关系（重要）

`experience_search` 面向 fragments，但**不应另起一套检索栈**，应复用 A 类卡侧已实现的检索子系统（见《全链路梳理》§2.5、《模块文件索引》§五）：

- 复用 [bm25.py](file:///d:/Personal/yfd/knowledge/mcp_tools/bm25.py)（零依赖 BM25Okapi）做 fragments 关键词召回——**不要引入 SQLite FTS5**：FTS5 依赖 sqlite 编译选项，环境不可控；且关键词分需归一化到 0~1 才能喂 `final_score`，内联 BM25 已在 [rerank.py](file:///d:/Personal/yfd/knowledge/mcp_tools/rerank.py) 统一量纲。
- 复用 `SearchConfig`（[search_config.py](file:///d:/Personal/yfd/knowledge/mcp_tools/search_config.py)）的旋钮语义（enable_bm25 / min_score / fusion_method 等），cards 与 fragments 两侧配置口径一致。
- `knowledge_search`（cards）与 `experience_search`（fragments）是**互补**关系，不冲突：前者服务 A 类卡检索消费，后者服务个人经历回溯；可共享 bm25 / rerank / query_rewrite 抽象。

## 四、创新点详解（结合项目独有资产）

### 创新 1：证据可溯源的总结 —— 每条结论都能点开看原始截图

- **痛点**：AI 总结无法验证真伪，常幻觉。
- **本项目优势**：`fragment.evidence` 是 `{断言: [capture_id]}`，日报 Agent 渲染时每条断言已带 evidence 锚点；capture 原始数据（截图/文本）存在 capture.db。
- **工具 `evidence_grounded_summary(fragment_ids)`**：LLM 生成总结时强制每个论断绑定 ≥1 个 capture_id；输出 `[{claim, evidence:[capture_id], capture_preview_url}]`，前端每条论断可点击弹出当时截图/原文。
- **降级策略**（借鉴经验：三段式输出）：LLM 不可用时直接拼接碎片 summary + evidence，稳定返回。
- **壁垒**：市面工作总结工具做不到"点开看原始证据"，因无 capture→fragment→evidence 链。

### 创新 2：质量感知的总结 —— 区分已验证 / 待验证 / 有争议

- **痛点**：总结平铺所有内容，不区分可信度。
- **本项目优势**：碎片→A 类卡带完整质量信号：`confidence`、`authority_level`、`disputed`、`solved/unsolved/verify_count`。
- **工具 `quality_aware_summary` / `experience_trust_report`**：按质量分层输出——✅ 已验证（verify_count>0 且 solved 高）、⚠️ 待验证、⚡ 有争议（disputed=1，呈现同题多解冲突，如李四 Hystrix vs 张三 Sentinel 的 mock 场景）。
- **状态**：✅ 反馈闭环已接通（[feedback.py](file:///d:/Personal/yfd/knowledge/mcp_tools/feedback.py) → `confidence.apply_feedback` 写库即重算；`quality_aware_summary` / `experience_trust_report` 已消费 A 类卡验证分层 `verified/disputed/pending` + 真实 `feedback_stats`；mock 种子卡提供三层质量信号，《全链路梳理》断点 3 已闭环）。
- **壁垒**：把质量信号从"检索排序用"延伸到"总结呈现用"，总结带可信度标注而非信息堆砌。

### 创新 3：成长轨迹 / 能力曲线 —— 某主题从入门到精通的证据

- **痛点**：普通工具按时间倒序列事件，无"成长"概念。
- **本项目优势**：`fragment.topic` + `experience_type` 可按主题聚类；project 起止时间给窗口；A 类卡 `contributed_date` + `verify_count` 给"产出→验证"时点。
- **工具 `growth_trajectory(user_id, topic, date_from, date_to)`**：按 topic 聚类，识别能力跃迁点：首次接触(pitfall/decision) → 产出结果(result) → 提炼经验(derived_experience) → 被验证(solved/verify_count)。输出 `[{topic, first_date, mastery_level, trajectory, knowledge_cards}]`。
- **价值**：把"个人知识管理"升维成"个人能力资产台账"，是述职/晋升/复盘的硬通货。

### 创新 4：决策回忆录 —— 输入决策，回溯前因后果

- **痛点**：普通搜索给"相关内容"，不给"决策的因果链"。
- **本项目优势**：`experience_type=decision` 碎片是决策记录，`evidence` 绑定当时材料，同题 `disputed` 记录备选冲突。
- **工具 `decision_recall(query, user_id)`**：命中 decision 碎片 → 返回决策内容 + 当时证据 + 冲突备选 + 后续验证结果（decision → 后续 result/pitfall → verify）。

### 创新 5：密级感知的跨项目汇总 —— 自己看 vs 给领导看 vs 对外公开

- **痛点**：一份总结到处用，敏感信息靠手动删。
- **本项目优势**：`contains_sensitive` 从碎片纯继承到日报，`classification` 密级 L0-L4，`visibility` 分 personal/team/public；`rule_mask` 已是确定性脱敏。
- **工具 `summary_with_redaction(fragment_ids, target_audience)`**：
  - `self`：全量（含项目名、内部代号）
  - `team`：自动脱敏确定性 PII（复用 rule_mask），项目名保留
  - `public`：项目名/策略脱敏，只留通用方法论（可推为 A 类公开卡）
  - 输出 `{summary_self, summary_team, summary_public, redaction_log}`，脱敏可审计。
- **壁垒**：脱敏是确定性规则而非 LLM 猜，全公司推广时是合规刚需。

### 创新 6：期间报告的"增量差异" —— 这期和上期比变了什么

- **痛点**：每期报告独立生成，无对比。
- **本项目优势**：daily_reports/weekly 都落库，有历史可比；A 类卡有 verify 状态变化。
- **工具 `period_diff(user_id, this_start, this_end, prev_start, prev_end)`**：对比两期新增 topic / 临近收尾项目 / 从待验证变已验证的经验 / 上期遗留待办。输出变化与趋势，而非复述干了啥。

### 创新 7（远期）：经历的脱水存储 —— 应对碎片增长后的检索退化

- **痛点**：碎片积累到几千条后全量检索变慢、LLM 上下文装不下。
- **借鉴**：历史经验中的 dehydrator 思路——对超 N 天未引用的碎片，生成 `dehydrated_summary`（保留关键断言+evidence），原文移冷存储；检索先召回脱水摘要，需详情再回源。
- 时机：数据量增长后才有必要，当前不做。

### 创新 8：经历回顾进入对话，贡献卡片可直接展开

- 痛点：现有对话只能检索公开卡片，用户问"我这周做了什么"时，系统不会聚合个人经历，也不会展示这段经历产出的卡片。
- 本项目优势：碎片有 date、project_id、bucket、evidence，日报有 derived_experiences，A 类卡有 contributor_id、contributed_date、origin_report_id 与质量信号，三层可以直接串联。
- 工具 experience_review：按用户、时间、项目聚合经历概览、关键进展、决策、阻塞与贡献卡片；零 LLM 即可返回结构化结果。
- 壁垒：多数个人总结工具只能生成一段文字，本项目能在对话里同时给出"做了什么"和"产出了哪些可验证的卡片"，并可回源到日报与碎片。

---

## 五、对话 Agent 聚合与贡献卡片展示

### 5.1 现状

[chat.py](../mcp_tools/chat.py#L314-L348) 已接入 `route_intent` 节点，命中经历类问题后调用 `experience_review`，并在 [chat.py](../mcp_tools/chat.py#L469-L490) 将结构化结果渲染为回答上下文；[web/api/experience.py](../web/api/experience.py) 提供经历回顾与信任报告接口，[experienceCard.js](../web/static/js/components/experienceCard.js) 在首页、我的回顾与对话中共用同一张经历卡。

| 能力 | 现状 |
|---|---|
| 识别"查我的经历" | ✅ 已实现：`chat.node_route_intent` 规则路由（experience / card_contribution / mixed / knowledge） |
| 时间范围理解 | ✅ 已实现：`experience_review.resolve_period` 覆盖今天/昨天/本周/上周/本月/上月/近N天/季度 |
| 经历情况聚合 | ✅ 已实现：`experience_review` 输出统计、分桶、项目归纳、关键进展、决策、阻塞 |
| 贡献卡片展示 | ✅ 已实现：三条链路并集 + 质量分层 + 置信度，随对话返回 `experience.contributed_cards` |
| 前端经历视图 | ✅ 已实现：`/api/experience/review` + 经历卡组件，首页、我的回顾、对话复用 |
| 降级结构化输出 | ✅ 已实现：LLM 不可用时 `chat._render_experience` 确定性渲染，不阻断对话 |

### 5.2 新增聚合工具 experience_review

> ✅ **已实现（2026-12-02）**：[experience_review.py](../mcp_tools/experience_review.py)，并在 [mcp_server.py](../mcp_server.py) 注册。

纯函数工具，零 LLM 产出结构化经历概览，对话与前端共用。

```python
experience_review(
    user_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    project_id: str | None = None,
    query: str = "",
    include_cards: bool = True,
    card_limit: int = 10,
) -> dict
```

返回结构：

```json
{
  "mode": "experience_review",
  "period": {"from": "2026-11-25", "to": "2026-12-02", "label": "近7天"},
  "user_id": "emp_002",
  "stats": {
    "fragments": 12,
    "reports": 5,
    "cards": 3,
    "by_bucket": {"progress": 6, "decision": 2, "blocker": 2, "learning": 2}
  },
  "projects": [
    {"project_id": "p_001", "name": "清算数据平台", "fragments": 7}
  ],
  "highlights": [
    {
      "text": "完成主从延迟排查并落地监控告警",
      "fragment_ids": ["f_001"],
      "evidence": ["cap_001"]
    }
  ],
  "decisions": [
    {"text": "选择 Sentinel 而不是 Hystrix", "date": "2026-11-28", "fragment_id": "f_002"}
  ],
  "blockers": [
    {"text": "压测环境数据量不足", "fragment_id": "f_003"}
  ],
  "contributed_cards": [
    {
      "card_id": "c_001",
      "question": "PostgreSQL 主从延迟如何排查？",
      "tier": "verified",
      "confidence": 0.86,
      "verify_count": 3,
      "origin_report_id": "rpt_20261128_xxx",
      "contributed_date": "2026-11-28"
    }
  ],
  "degraded": false
}
```

实现要点：

- 统计来自 fragments 与 daily_reports，主体不依赖 LLM。
- highlights 从 bucket 为 progress、decision、blocker、learning 且 evidence 非空的碎片中抽取。
- contributed_cards 由三条链路并集去重，质量字段来自现有反馈与置信度数据。
- 每条断言保留 fragment_ids 与 capture evidence，前端可以回源。
- 空结果返回明确的空状态，不用模型补内容。

### 5.3 贡献卡片关联口径

| 链路 | 字段 | 用途 |
|---|---|---|
| 碎片直连 | fragments.derived_experience | 单条碎片提炼出的 A 类卡 |
| 日报聚合 | daily_reports.derived_experiences | 当日提炼卡列表 |
| 卡片反查 | cards.contributor_id、contributed_date、origin_report_id | 按贡献人与日期反查 |
| 质量信号 | feedback.get_card_quality | 置信度、验证次数、争议状态 |
| 项目过滤 | fragments.project_id 到日报再到卡片 | 项目维度的贡献卡 |

合并规则：

1. 先按 user_id、时间范围、project_id 过滤碎片。
2. 按 date 找到对应日报，取 derived_experiences。
3. 合并碎片上的 derived_experience。
4. 用 origin_report_id 反查卡片，按 card_id 去重。
5. 每张卡附带 verified、pending、disputed 分层与置信度。

项目维度的**个人贡献卡**仍通过碎片上的 `project_id` 关联到日报与卡片，因为个人提炼卡不直接挂项目；但**团队项目经验卡**已直接带 `cards.project_id`（`library=team`、`source_type=project_refined`），可直接按项目反查，不再需要经碎片中转（见 §5.3.1）。

### 5.3.1 项目经验卡（team 库）链路

项目经验是「经历」与「可复用知识」的交汇点，当前已闭环：

```
项目碎片（fragments.project_id）
  → report_extract --project：按主题聚类 + LLM 归纳
  → 团队项目经验卡（knowledge_team.db，cards.project_id 非空）
      library=team / visibility=team / contributor_id=项目负责人
      source_type=project_refined / source_name=项目经验·{项目名}
  → 项目成员在「问经验」选项目后检索（只召回该项目 team 卡）
  → 概览知识库待办「我的项目经验卡」/ 卡片详情 project_id / 搜索成员校验
```

- **成员权限**：`project_members(project_id, user_id, role owner/member)` 为准；`is_member` 校验通过才能对话项目模式、检索/直读该项目卡。
- **负责人视角**：负责人日报自动追加「项目经验（负责人）」段；项目卡的 contributor_id 即负责人。
- **幂等**：`project_id + problem_cluster_id`（`hash(project_id:topic)`）。
- **提取命令**：`python -m mcp_tools.report_extract --project proj_001 [--project-top N] [--apply]`。

### 5.4 对话意图路由

> ✅ **已实现（2026-12-02）**：[chat.py](../mcp_tools/chat.py) 新增 `node_route_intent`，插在 `load_history` 与 `rewrite` 之间；经历类意图不做 LLM 改写。

在现有改写与检索之前增加一个确定性路由节点，先做规则，不急着上 LLM。

| 特征 | 示例 | 路由 |
|---|---|---|
| 时间词加所属词加经历词 | 我这周做了什么 | experience_review |
| 项目名加时间 | 上个月在清算项目做了什么 | experience_review，带 project_id |
| 卡片贡献 | 我贡献了哪些经验卡 | experience_review，打开 include_cards |
| 纯知识问题 | Sentinel 怎么配置 | 现有公开卡片检索 |
| 混合问题 | 我这周的熔断方案和公开经验有什么差异 | 先经历回顾，再公开检索补充 |

时间词覆盖今天、昨天、本周、上周、本月、近 N 天、季度。项目名用项目字典匹配，匹配不到时追问一次，不默认猜测。

### 5.5 对话流程与降级

```
用户问题
  → node_route_intent
    ├─ knowledge_qa：现有 shared 检索加个人碎片
    ├─ experience_review：调用 experience_review
    └─ mixed：经历回顾后叠加公开检索
  → 结构化经历上下文
  → LLM 叙述（可选）
  → 引用校验（fragment_id 与 card_id）
```

约束：

- LLM 只做叙述，不得新增事实，不得生成不存在的卡片。
- LLM 不可用时直接返回结构化经历卡片，不阻断对话。
- 没有记录时明确返回空，不编造经历。
- 只查询本人经历，密级过滤与脱敏沿用现有能力。
- 卡片列表与统计必须来自工具结果，不接受模型自由发挥。

### 5.6 前端展示

对话回答不只是一段文字，建议渲染结构化经历卡片：

```
┌ 我的经历 · 近7天 ─────────────────────────┐
│ 12 条记录 · 5 份日报 · 3 张经验卡            │
│ 项目：清算数据平台                          │
├ 关键进展 ─────────────────────────────────┤
│ · 完成主从延迟排查并落地监控告警   [证据]    │
│ · 确定 Sentinel 熔断方案           [证据]    │
├ 贡献的经验卡 ─────────────────────────────┤
│ [已验证] PostgreSQL 主从延迟如何排查？       │
│ 置信度 0.86 · 验证 3 次 · 11-28             │
│ [查看卡片] [查看来源日报]                    │
│ [待验证] Sentinel 与 Hystrix 如何选型？      │
│ 置信度 0.62 · 11-28                         │
├ 继续追问 ─────────────────────────────────┤
│ [展开决策] [看踩过的坑] [对比上个月]          │
└───────────────────────────────────────────┘
```

“我的回顾”页面可以复用同一份数据：顶部放经历概览，中间放关键经历，底部放贡献卡片，素材继续折叠在二级区域。

### 5.7 验收用例

| 用例 | 预期 |
|---|---|
| 问"我这周做了什么" | 自动识别近 7 天，返回统计、关键进展与贡献卡片 |
| 问"上个月在清算项目做了什么" | 时间与项目双过滤，只返回该项目内容 |
| 问"我贡献了哪些经验卡" | 直接列出卡片，带验证分层与来源日报 |
| 问"最近有什么决策" | 返回决策列表，并绑定碎片证据 |
| 没有任何记录 | 明确返回空，不编造 |
| LLM 不可用 | 返回结构化经历卡片，对话不崩溃 |
| 查询他人经历 | 拒绝或只返回本人可见内容 |
| 选择项目后提问 | 仅项目成员可用；只召回该项目 team 卡，固定输出规避点/上线注意/已知坑；无依据写「项目经验未覆盖」 |
| 非成员访问项目卡 | 对话拒绝（project_forbidden）；搜索过滤；卡片详情/同题多解按 404 处理 |

2026-12-02 冒烟结果：[smoke_experience.py](../smoke_experience.py) 48 项断言全部通过，覆盖聚合、项目过滤、空态、时间解析、意图路由与降级渲染。

### 5.8 实现优先级

| 优先级 | 内容 | 状态 |
|---|---|---|
| P0 | experience_review 零 LLM 聚合 | ✅ 已完成 |
| P1 | 对话意图路由 | ✅ 已完成 |
| P1 | 前端经历卡片 | ✅ 已完成 |
| P1 | 真实数据覆盖与权限门禁 | 待补：当前以 mock 8 人数据为主，权限硬过滤需随 caller_id 落地 |
| P2 | LLM 叙述与追问建议 | 已有基础生成，可继续优化表达与追问 |

---

## 六、核心壁垒总结

> 不是"能总结"，而是"总结带证据、带质量、带时间锚点"。

市面个人总结工具普遍是：**抓文本 → LLM 概括 → 展示**。本项目的数据链比别人厚两层（证据锚定 + 质量/时间/冲突信号），经历总结 Agent 应吃这层红利：

- ✅ 每条论断可溯源到原始截图（创新 1）
- ✅ 总结带可信度分层，冲突并列呈现（创新 2）
- ✅ 个人能力成长有时间线证据（创新 3）
- ✅ 跨密级自动脱敏、可审计（创新 5）
- 经历回顾可直接进入对话，并把这段经历贡献的卡片一并展开（创新 8）

---

## 七、落地优先级（讨论稿）

| 优先级 | 工具 / 能力 | 前置依赖 | 价值 |
|---|---|---|---|
| **P0** | `experience_search` + `project_timeline` | ✅ **已实现**。projects 表已建表入库并联通导入（mock 8 条 + 115 碎片回填，见 [project_store.py](file:///d:/Personal/yfd/knowledge/project_store.py) + [mock_importer.py](file:///d:/Personal/yfd/knowledge/mock_importer.py)）；`experience_search` 复用 [bm25.py](file:///d:/Personal/yfd/knowledge/mcp_tools/bm25.py)（不另起 FTS5），见 [experience_search.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_search.py)；`project_timeline` 见 [experience_tools.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_tools.py) | 地基，回溯能跑 |
| **P0** | `period_report_generate`（任意期间） | ✅ **已实现**，见 [experience_tools.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_tools.py)（零 LLM 确定性渲染 + 可选 LLM 润色，均降级兜底） | 立即可用 |
| P0 | `experience_review`（对话聚合） | ✅ **已实现**，见 [experience_review.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_review.py)；依赖已有工具与卡片关联链路 | 对话可直接回答"我这周做了什么"并列出贡献卡片 |
| P1 | 对话意图路由 | ✅ **已实现**，见 [chat.py](file:///d:/Personal/yfd/knowledge/mcp_tools/chat.py) `node_route_intent` | 识别经历回顾意图与时间、项目范围 |
| P1 | 前端经历回顾卡片 | ✅ **已实现**，见 [experienceCard.js](file:///d:/Personal/yfd/knowledge/web/static/js/components/experienceCard.js) 与 [experience.py](file:///d:/Personal/yfd/knowledge/web/api/experience.py) | 统计、关键进展、贡献卡片可视化 |
| **P1** | `evidence_grounded_summary`（创新 1） | ✅ **已实现**，见 [experience_summary.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_summary.py)。LLM 结构化输出，每条论断绑真实 fragment/capture id，越界引用剔除防幻觉；LLM 不可用降级为拼接，绝不编造来源 | 差异化卖点，最快出效果 |
| **P1** | `quality_aware_summary`（创新 2） | ✅ **已实现并接通反馈**，见 [experience_summary.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_summary.py)。叠加碎片质量分 + 关联 A 类卡验证分层（verified/disputed/pending）+ 真实反馈统计；`submit_feedback` 写入即反映 | 差异化卖点 |
| **P2** | `growth_trajectory`（创新 3） | ✅ **已实现**，见 [experience_tools.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_tools.py)（按周聚合确定性渲染） | 成长画像，述职刚需 |
| **P2** | `summary_with_redaction`（创新 5） | ✅ **已实现**，见 [experience_summary.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_summary.py)（按碎片最高密级分级脱敏：全密级 PII 正则脱敏；L3+ 额外脱敏项目名；长模式优先防子串误匹配） | 全公司推广合规前提 |
| **P3** | `decision_recall`（创新 4）、`period_diff`（创新 6） | ✅ **已实现**，见 [experience_tools.py](file:///d:/Personal/yfd/knowledge/mcp_tools/experience_tools.py) | 锦上添花 |
| **P3** | dehydrate 脱水存储（创新 7） | 数据量增长后 | 远期 |

> **最快见效判断**：创新 1 与 `experience_review` 均已落地，当前主要缺口转为真实数据覆盖、权限硬过滤与表达质量优化，不再需要新增工具。

---

*本文件为设计讨论记录，所有"已具备"项均有对应代码可指认；"待实现"项标注了前置依赖与现状缺口。*

---

## 现状对齐（2026-12-03）

- 新增「项目经验卡（team 库）」链路（§5.3.1）：`report_extract --project` 产出 `library=team`、`project_refined`、带 `project_id` 的项目经验卡。
- 新增项目成员表 `project_members` 与成员权限：对话项目模式、搜索、卡片详情、同题多解均按成员校验（非成员按 404/过滤处理）。
- 修正 §5.3 旧表述「卡片本身没有 project_id」：个人贡献卡不挂项目，团队项目经验卡直接挂 `project_id`。
- 补充验收用例：项目模式固定三段输出、非成员访问按不可见处理。
