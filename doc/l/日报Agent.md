# 日报生产 Agent 汇总

> 范围：仅覆盖「日报生产 Agent」这块，即从碎片入库到日报草稿生成的 L3 汇总层，以及其直接依赖的 L2 信号抽取、存储层、L4 预留。不含采集端（capture-mcp）与 L1 ingestion 的实现细节（仅作链路上下文提及）。
>
> 生成日期：2026-12-01。所有功能与文件路径均以当前代码为准。

---

## 一、概述与定位

日报生产 Agent 是个人知识库「采集 → 碎片 → 日报」全链路的 **L3 汇总层**，职责是把当日经过 L2 打标的 inbox 碎片，按业务分桶聚合成带证据锚定的 markdown 日报，落库为草稿，等待用户确认。

全链路上下文：

```
capture-mcp（截图/复制，已实现）
  → capture-ingest（L1 清洗入库，已实现）→ fragments.db · inbox
  → signal-extraction（L2 语义打标，已实现）→ 回填 topic/bucket/action_items/evidence
  → daily-report-agent（L3 汇总，本文档主角）→ daily_reports.db · draft
  → [用户确认 → confirmed]（人工闭环，待前端/CLI）
  → [L4 提炼 / todo 写飞书任务 / 项目建档]（预留，依赖门控，待建）
```

设计锚定文档：[采集处理与日报生产Agent方案.md](file:///d:/Personal/yfd/knowledge/draft/采集处理与日报生产Agent方案.md) 第八章。

---

## 二、术语与边界


| 术语              | 含义                                                                       | 本项目中的实体                                        |
| ----------------- | -------------------------------------------------------------------------- | ----------------------------------------------------- |
| L1 / L2 / L3 / L4 | 知识库处理分层                                                             | L1 清洗入库、L2 语义打标、L3 汇总成日报、L4 提炼归纳  |
| Skill             | Trae 的技能单元（`.trae/skills/<name>/`），含 SKILL.md + 可执行脚本        | capture-ingest、signal-extraction、daily-report-agent |
| Agent             | 本文特指 daily-report-agent，用 LangGraph StateGraph 编排的固定 DAG 工作流 | 非自主规划 Agent，是无状态确定性编排器                |
| Fragment          | 碎片，知识库原子单元，存在 fragments 表                                    | 一条截图/复制/文本采集经 L1 后产物                    |
| Daily Report      | 日报，存在 daily_reports 表                                                | 按 user + date + report_type 唯一                     |
| report_type       | 日报类型：daily / weekly / monthly                                         | 同表共存，解决周期报与日报同日期冲突                  |
| evidence          | 证据锚定，fragment.evidence 字段，dict[断言→capture_id 列表]              | 每条断言必须绑定 capture_id，防幻觉、可溯源           |

边界说明：daily-report-agent **自身不做合规裁决、不自主调 LLM 生成正文**（L3 汇总零 LLM 是设计硬约束），它只做确定性分桶与渲染；L4 归纳需要调 LLM，但当前门控未就绪，预留节点降级为空。

---

## 三、已实现功能与对应脚本文件

### 3.1 L3 日报生成（daily-report-agent Skill）


| 功能                | 状态    | 实现文件                                                                             | 说明                                                                                                     |
| ------------------- | ------- | ------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------- |
| Skill 定义          | ✅      | [SKILL.md](file:///d:/Personal/yfd/.trae/skills/daily-report-agent/SKILL.md)         | YAML frontmatter（name/description）+ DAG 说明 + 调用方式 + 设计约束                                     |
| LangGraph 图编排    | ✅      | [agent.py](file:///d:/Personal/yfd/.trae/skills/daily-report-agent/scripts/agent.py) | `build_graph()` 用 `StateGraph` 构建，8 节点固定 DAG                                                     |
| 拉取当日碎片        | ✅      | agent.py`load_fragments`                                                             | 调`fragment_store.list_fragments(status="inbox")`，内存过滤当日 date                                     |
| 分桶聚合            | ✅      | agent.py`bucket_aggregate`                                                           | 按`fragment.bucket` 分 5 桶（progress/decision/blocker/learning/other），零 LLM；空/未知 bucket → other |
| 证据校验            | ✅      | agent.py`evidence_validate`                                                          | 丢弃未绑定 capture_id 的断言；无 evidence 的碎片保留但标注「待 L2 抽取」                                 |
| Markdown 渲染       | ✅      | agent.py`render_report` / `_render_fragment`                                         | 每句断言挂`〔evidence: cap_xxx〕`；空碎片日显示「今日无碎片」                                            |
| 落库草稿            | ✅      | agent.py`persist_draft`                                                              | 幂等：已存在则刷新 summary+碎片，不存在则`create_draft`；新建即重算敏感继承                              |
| L4 提炼候选（预留） | ✅ 骨架 | agent.py`derive_candidates`                                                          | 调`extractable_judge`，当前门控降级返回空，不产候选；图节点已就位                                        |
| todo 候选聚合       | ✅      | agent.py`todo_candidates`                                                            | 从碎片`action_items` 聚合，落库到日报 todo 字段；**不自动写飞书任务**，待用户确认                        |
| 周末/月末归并       | ✅      | agent.py`weekly_or_monthly_merge`                                                    | L3⑩：周日→周报、月末→月报，零 LLM 确定性归并当日区间所有 daily 日报，产出独立草稿                     |
| 条件路由            | ✅      | agent.py`route_after_todo`                                                           | 周期末走 merge 节点，否则直接 END                                                                        |
| 完成通知            | ✅      | agent.py`notify`                                                                     | winotify 桌面通知，缺失时静默降级                                                                        |
| CLI 入口            | ✅      | agent.py`main`                                                                       | `--date`（默认今日）、`--user-id`（默认 me），任意 cwd 可跑（写死 ROOT 自举 sys.path）                   |

**DAG 结构**（来自 agent.py `build_graph`）：

```
START
  → load_fragments
  → bucket_aggregate
  → evidence_validate
  → render_report
  → persist_draft
  → derive_candidates
  → todo_candidates
  → {周末/月末? weekly_or_monthly_merge : END}
  → END
```

### 3.1.1 负责人日报的项目经验段（web/report_service.py）

Web 侧按日生成日报时，`report_service._render()` 在常规分桶正文之后追加 `_project_experience_lines()` 产出：

- 仅当当前用户命中 `ProjectStore.list_owned_projects(user_id)`（即项目负责人）才渲染，普通成员不出现该段。
- 段标题固定 `## 项目经验（负责人）`，逐项目输出：`### {项目名}` + `- 项目决策：` / `- 需规避 / 注意：` / `- 关键进展：`（分别取该项目的 decision / blocker+learning / progress 碎片，各限 2/3/2 条）。
- 零 LLM、确定性聚合，异常时降级为空段，不影响日报正文。

### 3.1.2 项目经验卡提炼（mcp_tools/report_extract.py）

日报提炼 CLI 新增项目模式：按项目名下全部碎片做主题聚类，逐主题调 LLM 归纳为**团队项目经验卡**：

- 写入 `library=team`、`visibility=team`、`contributor_id=项目负责人`、`source_type=project_refined`、`source_name="项目经验·{项目名}"`，并带 `project_id`。
- 幂等键：`project_id + problem_cluster_id`（`problem_cluster_id = hash(project_id:topic)`），重复执行不产生重复卡。
- 默认 dry-run，`--apply` 写库前自动备份三库。

```bash
python -m mcp_tools.report_extract --project proj_001            # 单项目预览
python -m mcp_tools.report_extract --project proj_001 --project-top 5 --apply
python -m mcp_tools.report_extract                                # 全部项目 dry-run
```

### 3.2 存储层 — 日报存储

实现文件：[daily_report_store.py](file:///d:/Personal/yfd/knowledge/daily_report_store.py)

表 `daily_reports`，与 fragments 同库存放（`fragments.db`），字段锚定《数据模型与字段定义》§4.2：


| 字段                      | 类型                          | 说明                                        |
| ------------------------- | ----------------------------- | ------------------------------------------- |
| report_id                 | TEXT PK                       | `rpt_{type}_{date}_{uuid6}`                 |
| user_id                   | TEXT NOT NULL                 |                                             |
| date                      | TEXT NOT NULL                 | YYYY-MM-DD（日报）/ 周期末日期（周报/月报） |
| report_type               | TEXT NOT NULL DEFAULT 'daily' | daily / weekly / monthly                    |
| fragments                 | TEXT (JSON)                   | 引用的 fragment_id 列表                     |
| summary                   | TEXT                          | markdown 正文                               |
| derived_experiences       | TEXT (JSON)                   | L4 提炼产出的 knowledge_id 列表（预留）     |
| pushed_public_refs        | TEXT (JSON)                   | 强相关公开经验（预留）                      |
| contains_sensitive        | INTEGER                       | 由引用碎片纯继承，不独立判定                |
| todo                      | TEXT (JSON)                   | 次日待办候选（预留自动写飞书）              |
| status                    | TEXT                          | draft / confirmed / archived                |
| created_at / confirmed_at | TEXT                          |                                             |

唯一索引：`idx_daily_user_date(user_id, date, report_type)` — 三元组，允许同日期日报与周期报共存。

**接口清单**（已核实）：


| 方法                                                                   | 用途                                                               |
| ---------------------------------------------------------------------- | ------------------------------------------------------------------ |
| `get(report_id)`                                                       | 按 id 查                                                           |
| `get_by_date(user_id, date, report_type="daily")`                      | 按日期+类型查（幂等判断用）                                        |
| `list_reports(status, date_from, report_type, limit, offset)`          | 列表，支持类型过滤                                                 |
| `count(status)`                                                        | 计数                                                               |
| `create_draft(user_id, date, fragments, summary, report_type="daily")` | 幂等创建，返回 (report_id, created)；新建即调`recompute_sensitive` |
| `update_summary(report_id, summary)`                                   | 刷新正文                                                           |
| `set_fragments(report_id, fragment_ids)`                               | 重置引用碎片并重算敏感（供重跑刷新）                               |
| `add_fragments` / `add_derived` / `add_pushed_ref`                     | 追加 JSON 列表字段                                                 |
| `set_todo(report_id, todos)`                                           | 写 todo 候选                                                       |
| `recompute_sensitive(report_id)`                                       | 查同库 fragments 表，任一引用碎片敏感则日报敏感（纯继承）          |
| `confirm(report_id)` / `archive(report_id)`                            | 状态流转：draft→confirmed / →archived                            |
| `get_daily_report_store()`                                             | 模块级单例                                                         |

**迁移机制**：`_migrate(conn)` 幂等迁移旧库 — `ALTER TABLE ADD COLUMN report_type`（默认 daily，旧数据不丢）+ 重建唯一索引为三元组。真实库 `daily_reports` 为空，迁移零风险；已在临时库验证旧数据保留、索引生效、幂等。

### 3.3 存储层 — 碎片存储（L2/L3 字段扩展）

实现文件：[fragment_store.py](file:///d:/Personal/yfd/knowledge/fragment_store.py)

为支撑 L2 打标与 L3 分桶，fragments 表向后兼容扩展了 8 列（`_ensure_columns` 用 `ALTER TABLE ADD COLUMN` 迁移旧库，不重建表、不丢数据，新列全可空）：

`bucket` / `action_items`(JSON) / `decisions`(JSON) / `info_for_me`(JSON) / `evidence`(JSON) / `project_id` / `quality_score`(REAL) / `llm_extracted_at`

> 联通：`project_id` 为外键式引用，指向 `projects` 表（见《数据模型与字段定义》§4.4）；✅ projects 表已建表入库并联通导入（mock 9 条，碎片已回填 project_id，见 [project_store.py](file:///d:/Personal/yfd/knowledge/project_store.py) + [mock_importer.py](file:///d:/Personal/yfd/knowledge/mock_importer.py)）；无明确归属的碎片该列留空（不强归因），L2 回填。

新增方法：


| 方法                                                                                                                                                    | 用途                                                                                                                            |
| ------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `update_llm_fields(fragment_id, *, bucket=, action_items=, decisions=, info_for_me=, evidence=, project_id=, quality_score=, topic=, experience_type=)` | L2 回填，仅更新传入字段（None=不更新），自动置`llm_extracted_at`；L1 已有数据不被 L2 覆盖                                       |
| `list_for_l2(limit=50)`                                                                                                                                 | L2 待抽取队列查询：选`status=inbox` 且未抽取（`llm_extracted_at` 为空）的碎片，范围 = `pending_llm_clean` + `clean` 但 topic 空 |

**连接配置**：两个 store（fragment_store / daily_report_store）连接均设 `isolation_level=None`（autocommit）+ WAL + busy_timeout=5000，解决同库读写互锁（`database is locked`）。

### 3.4 L2 信号抽取（daily-report-agent 的上游依赖）

Skill：[signal-extraction](file:///d:/Personal/yfd/.trae/skills/signal-extraction/SKILL.md)，脚本 [extract.py](file:///d:/Personal/yfd/.trae/skills/signal-extraction/scripts/extract.py)

- 调 `llm_client.call_structured` 做语义抽取，回填 topic/experience_type/bucket/action_items/decisions/info_for_me/evidence/quality_score
- `pending_llm_clean` 抽取成功后转 `clean`
- evidence 后处理强制绑定当前 capture_id（防幻觉）
- LLM 降级时不覆盖碎片、保持原状态，下次重跑
- 控成本：已有 topic 的 clean 碎片不重复抽取（设计目标 LLM 调用率 ≤25%）

### 3.5 LLM 底座

实现文件：[llm_client.py](file:///d:/Personal/yfd/knowledge/llm_client.py)

- `call_structured(prompt, schema, system="", scene="aux") -> Optional[T]`：pydantic 结构化输出，降级返回 None
- `is_configured()`：预检 LLM 配置是否就绪

### 3.6 L4 提炼门控（骨架，预留）

实现文件：[mcp_tools/extractable.py](file:///d:/Personal/yfd/knowledge/mcp_tools/extractable.py)

- 契约：`ExtractableResult(should_extract: bool, reason: str, confidence: float)` + `extractable_judge(text, context=None) -> ExtractableResult`
- 当前为**降级实现**：空内容或未配置 → 返回 `should_extract=False`；有 LLM 配置时也保守返回 False（避免门控未校准前误提炼）
- 进程内 import 可用，暂未注册 MCP

---

## 四、尚未实现功能


| 功能                | 说明                                                                                                                                                                         | 依赖/前置                                |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| 日报确认闭环        | Web 已提供 `POST /api/reports/{id}/confirm`（确认 + 推送相关经验 + 写站内消息）；CLI 确认入口仍未提供                                                                                    | 前端（已具备）/ CLI（暂无）                       |
| L4 提炼真实逻辑     | `extractable_judge` 当前降级为空，高价值碎片不会被判定为可提炼                                                                                                               | LLM 门控校准 + 提炼 Agent 实现           |
| todo 自动写飞书任务 | `todo_candidates` 只落库到日报 todo 字段，不调用 lark-task 实写                                                                                                              | 飞书 API 接入 + 用户确认开关（默认全关） |
| 项目建档 | L4 项目建议节点当前为占位；项目实体已由 `project_store`（projects + project_members）承载，mock 9 条已导入，自动归纳 `summarize_projects` 仍未接通 | 项目表设计 + extractable 门控 |
| 定时触发            | 日报生成目前靠手动`python agent.py`，无日末定时调度                                                                                                                          | 系统定时任务 / Trae schedule skill       |
| 状态口径对齐        | fragments 表用捕获管线五态（inbox/pending/published/disputed/archived）+ clean_status，与《数据模型》§4.1 的`pending_summary/archived` 存在口径差异；日报拉取条件需最终敲定 | 文档对齐 + 代码确认（见隐患）            |
| 数据模型文档回写    | ✅ 已完成（2026-12-02）：L2 新字段、evidence 结构、report_type 已回写《数据模型与字段定义》§4.1 / §4.2；schema.yaml 仍待补 | — |
| 端到端真实跑通      | 代码完整、依赖齐全、import 通过，但截图/热键/Tk 浮窗的 GUI 交互未在真实桌面端到端验证过                                                                                      | 真实环境操作验证                         |

---

## 五、隐患与风险

1. **碎片状态口径未对齐**（中风险）
   fragments 表 `status` 用捕获管线五态，而设计文档《数据模型》§4.1 定义 fragment.status 为 `pending_summary/archived`；采集方案第八章写「拉取 status=processed 的碎片」（processed 实为 capture_queue 状态）。当前日报 agent 拉取条件是 `status=inbox`，与下游消费方需最终对齐，否则可能漏拉或多拉。（已记录在《全链路梳理与断点排查》§九 待确认项 6，待个人流打通前敲定统一口径。）
2. **L4 门控全降级**（中风险）
   `extractable_judge` 始终返回 False，意味着日报的 `derived_candidates` 永远为空，L4 归纳闭环实际未启用。若直接启用真实逻辑而未校准，可能误提炼低价值内容或产生幻觉断言。
3. **evidence 空断言被丢弃可能丢内容**（低风险，设计权衡）
   `evidence_validate` 丢弃无 capture_id 的断言；未跑 L2 的碎片（pending_llm_clean 且 topic 空）evidence 为空，渲染时只兜底显示 summary 前 100 字并标注「待 L2 抽取」。若用户跳过 signal-extraction 直接生成日报，日报内容会偏薄。这是有意的保守设计（宁可薄不可无证据编造），但需用户知晓。
4. **同库连接配置变更的副作用**（低风险，已验证）
   两个 store 改为 autocommit + WAL 后，单条 DML 自动提交，不再有隐式长事务。对多语句原子性要求高的场景需显式 `BEGIN/COMMIT`（目前日报生成是幂等可重跑的，可接受）。WAL 会在 db 旁生成 `-wal`/`-shm` 文件，属正常。
5. **未端到端 GUI 验证**（中风险）
   截图选区、热键、Tk 浮窗的交互逻辑代码完整，但沙箱环境限制桌面操作，无法自动验证真实链路。首次真实使用可能暴露环境兼容性问题（如 DPI 缩放、权限、热键冲突）。
6. **`contains_sensitive` 继承依赖碎片字段准确**（低风险）
   日报敏感标记纯继承自碎片 `contains_sensitive`，而碎片该字段由 capture 端 PII 预扫（guardrail）标记。若采集端漏标，日报也会漏标。日报层不做二次判定是设计决定（纯继承），需保证采集端预扫可靠。

---

## 六、实现方案

### 6.1 为什么用 LangGraph

日报生产是**固定 DAG 的确定性编排**，节点顺序和路由都是预设的，不需要自主规划。LangGraph 的 `StateGraph` 正好匹配：

- 节点即纯函数，输入输出是 `ReportState`（TypedDict），易测试、易复用
- `add_conditional_edges` 天然表达「周期末才走归并」的分支
- 编译后 `graph.invoke()` 一次跑完全流程，无状态，可重入
- 不依赖 langchain（langgraph 1.2.24 已解耦），依赖面小

吸收经验：固定工作流用 StateGraph 直连边，仅在多分支处用 conditional_edges；主图只保留调度骨架，节点逻辑独立。

### 6.2 L3 汇总为什么零 LLM

设计文档第八章明确要求 L3 汇总不调 LLM。理由：

- **可复现**：同一批碎片，分桶结果确定性唯一，便于审核与回溯
- **成本**：汇总层是高频操作（每日），零 LLM 控成本
- **证据优先**：日报每句必须锚定 evidence，LLM 生成可能引入无证据的编造；确定性渲染只搬运碎片已有断言，不新增内容

L4 才是调 LLM 的地方（归纳、提炼、项目建议），但有门控。

### 6.3 evidence 锚定策略

- L2 抽取时，`_fix_evidence` 强制每条断言的 evidence value 绑定当前 `capture_id`（防 LLM 幻觉编造来源）
- L3 渲染时，`evidence_validate` 再次校验：只保留绑定了 capture_id 的断言，无证据的不渲染为断言（仅兜底 summary 标注）
- 保证日报每句话都能溯源到原始采集，符合《数据模型》证据链要求

### 6.4 contains_sensitive 纯继承

日报是否敏感 = 其引用的碎片中任一为敏感。不在日报层独立判定，避免双重标准。实现：`recompute_sensitive` 查同库 fragments 表，`create_draft` 新建后和 `set_fragments` 后自动重算。

### 6.5 为什么引入 report_type

周报/月报与日报同表共存，且周期末当天必有日报。原唯一索引 `(user_id, date)` 会让周报覆盖日报（同 user+date 冲突）。引入 `report_type`（daily/weekly/monthly），唯一索引扩为三元组，解决冲突且语义清晰。迁移用 `_migrate` 幂等完成，旧库旧数据补默认值 daily、不丢数据。

### 6.6 日报确认闭环（待实现方案）

当前 draft 产出后无确认入口。方案：

- 提供 CLI：`python agent.py --confirm <date>` 读取 draft summary，输出到终端让用户编辑（或打开编辑器），保存后回写并调 `confirm()`
- 或前端：展示 draft markdown，编辑后 POST 回写，再调 `confirm()`
- 确认后状态 draft→confirmed，可触发 L4 提炼（对 confirmed 日报的高价值碎片调 extractable）

### 6.7 定时触发（待实现方案）

- 用 Trae 的 `schedule` skill 配置每日定时（如 23:30）调用 `python agent.py`
- 或 Windows 任务计划程序
- 触发前应先确保 signal-extraction 已跑完当日碎片（否则日报缺 L2 打标），可在 schedule 里串联：先跑 extract.py 再跑 agent.py

### 6.8 L4 启用路径（待实现方案）

1. 校准 `extractable_judge`：定义高价值碎片的判定规则（如含 decision/pitfall 类 experience_type、或 evidence 断言数 > N），先用启发式 + 小样本 LLM 验证校准
2. 校准通过后，`derive_candidates` 节点开始产出候选
3. 新增提炼 Agent（L4）：对候选碎片调 LLM 生成 `derived_experiences`，落库并关联日报
4. todo 候选经用户确认后写 lark-task（飞书开关默认关，需用户显式开启）

---

## 七、调用方式

```bash
# 生成今日日报（默认 user-id=me）
python .trae/skills/daily-report-agent/scripts/agent.py

# 指定日期
python .trae/skills/daily-report-agent/scripts/agent.py --date 2026-12-01

# 指定用户
python .trae/skills/daily-report-agent/scripts/agent.py --date 2026-12-01 --user-id me
```

幂等：同 (user_id, date, report_type) 重跑 → 刷新当日日报，不重复建。

前置依赖：先跑 `signal-extraction` 给碎片打标（否则日报 evidence 为空、内容偏薄）：

```bash
python .trae/skills/signal-extraction/scripts/extract.py --limit 50
```

---

## 八、验证记录（截至 2026-12-01）

- daily-report-agent 冒烟测试 23 项全过（evidence 分桶 / todo 落库 / 空 evidence 兜底 / 无效断言丢弃 / unknown bucket→other / 幂等 / 无碎片不崩 / 敏感继承 / 周末归并独立），临时 DB 隔离
- 旧库迁移验证：旧数据保留 + report_type 补齐 + 三元组索引生效 + 幂等
- 真实库端到端运行：非工作区 cwd 自举正常，exit 0（无碎片时产出空日报草稿，已清理测试数据）
- 诊断：agent.py / daily_report_store.py / fragment_store.py 均 0 问题
- **未验证**：GUI 真实交互（截图/热键/浮窗）端到端跑通

---

## 现状对齐（2026-12-03）

- 新增负责人日报「项目经验（负责人）」段（`web/report_service.py`）：仅 `list_owned_projects` 命中者渲染，按项目输出项目决策 / 需规避·注意 / 关键进展，零 LLM。
- 新增项目经验卡提炼（`mcp_tools/report_extract.py --project`）：team 库、`project_refined`、`contributor=负责人`、`project_id`，幂等键为 `project_id + problem_cluster_id`。
- projects 已扩为 9 条 mock（含 `proj_009`）并带成员表 `project_members`；「项目建档」不再是完全占位。
