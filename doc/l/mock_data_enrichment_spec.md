# Mock 数据丰富方案（员工 / 专家 / 卡片反馈）

## 1. 背景与目标

当前 mock 数据规模偏小，演示与联调时「专家太少、内部经验卡太薄、卡片没有反馈流水」的问题明显：

- 员工 8 人、专家画像 8 人，仅 4 人可见（`expert_map.DEMO_CONSENT`）
- 内部 A 类卡 27 张，内容只有「topic + 一句话摘要」，无 `key_points / tags / category / applicable_scene`
- 内部 A 类卡 `embeddings` 为 0，语义检索命中不到
- `quality_events` 仅 3 条，卡片没有「反馈 / 验证 / 争议」的演示素材

目标（一次导入到位，幂等可重跑）：

| 指标 | 现状 | 目标 |
| --- | --- | --- |
| 员工 / 用户画像 | 8 | 16 |
| 专家画像 | 8 | 16 |
| 专家可见（published + 接单） | 4 | ≥ 12 |
| 内部 A 类卡 | 27 | ≈ 75 |
| A 类卡 embedding 覆盖 | 0% | 100% |
| A 类卡结构化字段 | 仅 5 列 | 全字段（key_points/tags/category/scene/last_verified_at） |
| quality_events | 3 | ≥ 300（A 卡 + shared 抽样） |
| mock 项目 | 9 | 13 |

约束：

- 只改 mock 范围，`purge_mock` 仍只清 `emp_%` 与 `source='mock'`，零丢失
- 不新增数据库表；复用 `quality_events / embeddings / card_question_norm`
- 全部数据确定性生成（哈希 / 固定值），重跑结果一致
- `python mock_importer.py` 与 `--verify` 保持兼容

## 2. 现状关键事实

- 导入器：[mock_importer.py](file:///d:/Personal/yfd/knowledge/mock_importer.py)，`run()` 顺序为
  purge → employees → projects → fragments → daily_reports → 短日报 → A 类卡 → verify
- `load_mock_a_cards` 目前把 `question=topic`、`solution=summary`，直接 SQL 插入 personal 库 cards 与 meta.card_locations，无 embedding、无 question_norm、无反馈
- 员工/画像来源：`mock_data/employees.yaml` + `user_profiles/emp_*.yaml`
- 经历来源：`mock_data/experiences/emp_*.yaml`（`a_class_links` 的 `resolved/unresolved/authority` 决定卡片质量信号）
- 项目来源：`mock_data/projects.yaml`（`source='mock'`）
- 专家可见性：`expert_map.DEMO_CONSENT` 只对 001/002/004/006 生效；`rebuild_all()` 只给「尚无画像」的人套默认值
- 分类枚举：`taxonomy.CATEGORIES`（IT 10 类 / investment 9 类 + 其他）
- 卡片存储：`storage.get_store()`；personal/team/shared 三库 `cards`；meta 库 `card_locations / card_question_norm / embeddings / quality_events`

## 3. 数据设计

### 3.1 新增 8 名员工（emp_009 ~ emp_016）

| id | 姓名 | 部门 | domain | 方向 | 所属项目 | 角色 |
| --- | --- | --- | --- | --- | --- | --- |
| emp_009 | 陈一 | 后端技术部 | it | 后端 | proj_010 支付对账平台 | owner / 后端负责人 |
| emp_010 | 林二 | 后端技术部 | it | 后端 | proj_010 | member |
| emp_011 | 黄三 | 前端技术部 | it | 前端 | proj_011 前端监控与体验治理 | owner / 前端负责人 |
| emp_012 | 徐四 | 前端技术部 | it | 前端 | proj_011 | member |
| emp_013 | 马五 | 运维部 | it | 运维 | proj_012 云原生基础设施与安全 | owner / 运维负责人 |
| emp_014 | 朱六 | 基础设施部 | it | 基础设施 | proj_012 | member |
| emp_015 | 胡七 | 量化研究部 | investment | 量化研究 | proj_013 多因子组合与实盘风控 | owner / 研究员 |
| emp_016 | 郭八 | 量化交易部 | investment | 量化交易 | proj_013 | member |

每人在 `employees.yaml` 中补齐：`stats.total_contributions=6`（与 6 条 `a_class_links` 一致）、`avg_solved_rate`、`best_record`、`employment`（status active，start 2026-10-19，end 2026-12-03，workdays 34）、`created_at`、`expert_consent`。

`expert_consent` 字段（全部 16 人补齐，仅当 expert_profiles 无记录时写入，已有画像以本人设置为准）：

```yaml
expert_consent:
  visibility: company        # company / public / private
  accept_requests: true
  profile_status: published  # published / draft
  contact_preference: im
  anonymous: false
```

分配：新增 8 人 + 现有 emp_003/007/008 全部 `published/company/accept_requests=true`；emp_005 保持不发布（新人无战绩）；emp_001/002/004/006 保持现有 consent。

### 3.2 新增 4 个项目（projects.yaml）

| id | 名称 | owner | members | domain |
| --- | --- | --- | --- | --- |
| proj_010 | 支付对账平台 | emp_009 | emp_010 | it |
| proj_011 | 前端监控与体验治理 | emp_011 | emp_012 | it |
| proj_012 | 云原生基础设施与安全 | emp_013 | emp_014 | it |
| proj_013 | 多因子组合与实盘风控 | emp_015 | emp_016 | investment |

字段与现有项目一致：`role / start_date 2026-10-19 / end_date 2026-12-03 / description / sensitivity_notes`。

### 3.3 新增 8 份经历与 8 份画像

`user_profiles/emp_009..016_*.yaml`：

- `user_id / nickname / domain / role / active`
- `expert_topics`：每人 6 个（见下表）
- `representative_track_record`：取每人第 1 个 topic，`resolved/unresolved/authority` 与经历文件一致
- `total_resolved/total_unresolved/avg_resolve_rate/influence_score/avatar_description/has_private_origin:false/generated_at`

`experiences/emp_009..016_*.yaml`：

- 头部：`user_id / name / project_id`
- `a_class_links`：6 条，`knowledge_id = A_empNNN_001..006`，`resolved / unresolved / authority` 交替（4 条已验证、1 条有争议、1 条待验证）
- `weeks`：1 周（2026-W48），8 条 fragments，`type/topic/experience_type/summary` 具体可读；其中 6 条带 `derived_experience: A_empNNN_00X`，与 a_class_links 一一对应
- 不写 `conflicts`（除 emp_015 与 emp_007 在「择时策略框架」上保留一条冲突演示）

专家主题分配（全部有模板，见 3.4）：

| 员工 | 6 个主题 |
| --- | --- |
| emp_009 | 分布式事务、幂等与防重、消息积压治理、死信与重试、消息队列削峰、数据库慢查询治理 |
| emp_010 | 服务注册与发现、配置中心、限流降级、熔断、灰度发布与回滚、链路压测与容量评估 |
| emp_011 | 前端监控、组件库治理、构建提速、懒加载优化、首屏性能、单元测试 |
| emp_012 | 前端监控、组件库治理、构建提速、懒加载优化、首屏性能、单元测试 |
| emp_013 | 容器化部署、K8s排障、告警治理、权限最小化、密钥管理、审计留痕 |
| emp_014 | K8s排障、容器化部署、配置中心、服务注册与发现、告警治理、日志规范 |
| emp_015 | 过拟合防范、组合优化、因子有效性检验、回测框架选型、交易成本分析、风控止损 |
| emp_016 | 交易成本分析、风控止损、仓位管理、择时策略框架、组合优化、过拟合防范 |

> emp_011 与 emp_012 主题重复，靠 `a_class_links` 的 resolved/unresolved 与 summary 差异化，形成「同主题不同结论」的检索排序样本。

### 3.4 卡片内容模板（新建 mock_data/card_content.yaml）

结构：

```yaml
topics:
  熔断:
    category: 分布式与架构设计
    question: 交易链路峰值突增时，如何选择熔断方案并设置阈值？
    solution: |
      1) 先按依赖分组，核心/非核心链路分开配置
      2) 指标选错误率 + 慢调用比例，窗口 ≥ 10s，避免瞬时抖动误触发
      3) 半开探测按 5% 流量放行，连续 3 个窗口成功率 > 95% 再恢复
      4) 降级返回兜底数据，并打点记录触发次数与恢复时延
    key_points: [错误率+慢调用双指标, 半开探测, 兜底返回, 触发与恢复打点]
    tags: [sentinel, 熔断, 高可用]
    applicable_scene: 核心交易链路、第三方依赖不稳定、峰值流量突增
```

覆盖范围：

- 现有 20 个主题：熔断、连接池、缓存穿透、限流降级、分库分表、幂等与防重、消息队列削峰、灰度发布与回滚、数据库慢查询治理、链路压测与容量评估、线程池隔离、构建提速、懒加载优化、日志规范、回测框架选型、择时策略框架、仓位管理、回测数据清洗、微前端拆分、首屏性能
- 新增 17 个主题：分布式事务、服务注册与发现、配置中心、消息积压治理、死信与重试、前端监控、组件库治理、容器化部署、K8s排障、告警治理、权限最小化、密钥管理、审计留痕、过拟合防范、组合优化、交易成本分析、风控止损、因子有效性检验

兜底规则：主题未命中模板时，用 `_fallback_template(topic, summary)` 生成
`question = "在{topic}上，有哪些可复用的处理经验？"`，
`solution = 原 summary + 通用四段（场景→步骤→判断标准→注意事项）`，
`category` 按 `taxonomy.CATEGORY_KEYWORDS` 做关键词命中，未命中归 `其他`。

### 3.5 反馈事件（quality_events）设计

统一约束：`scene='mock'`，事件 id 确定性生成（`QE_mock_<card_id>_<i>`，`INSERT OR REPLACE`），重跑前先删 `scene='mock'`（A 卡额外按 `card_id LIKE 'A_emp%'` 兜底），保证幂等。

A 类卡：

- 事件条数 = `min(resolved + unresolved, 12)`，类型按比例分配 `solved / unsolved`
- `disputed=1` 的卡额外补 1 条 `disputed` 事件（note 写冲突对象，如 `与 A_emp002_001 结论相悖`）
- 事件用户：从 16 名员工确定性取模分配；时间散布在 `contributed_date` 之后 60 天内
- 卡片字段（solved/unsolved/verify_count/confidence/posterior_mean/alpha/beta/disputed/last_verified_at）**直接按 a_class_links 聚合写入**，不由事件累加，避免二次计数

shared 库：

- 确定性抽样：`md5(card_id) % 100 < 20`，约 150 张（以实际 shared 总数校准到 ≈150）
- 每张 1~6 条事件（`md5(card_id)[:4] % 6 + 1`），solved 为主，约 15% 插入 unsolved，5% 插入 disputed
- 事件写完后用 `storage` 现有质量更新入口刷新该卡的 `solved/unsolved/verify_count/confidence/posterior_mean/last_verified_at`
- 跳过 `source_type='mock'` 的卡（A_emp 已在上一段处理）

时间分布：近 60 天（2026-10-04 ~ 2026-12-03），按事件序号递增，保证 `last_verified_at` 有意义。

## 4. 导入器改造（函数级）

### 4.1 `load_employees`

- 读取 `employee.get("expert_consent")`
- 在 `user_profile_store.upsert` 之后，调用 `expert_store`（实现时读取 `mcp_tools/expert_map.py` / 对应 store 的 `insert_profile/list_profiles` 签名）：
  - 若该 `user_id` 尚无 expert_profile → 按 consent 写入 `visibility / accept_requests / profile_status / contact_preference / anonymous`
  - 若已有 → 不改（尊重本人设置）
- 返回员工数不变

### 4.2 新增 `apply_expert_visibility()`

- `run()` 末尾调用 `expert_map.rebuild_all()`，让新画像进入检索索引
- 打印 `expert_profiles` 总数与 `profile_status='published' AND accept_requests=1` 的可见数

### 4.3 重写 `load_mock_a_cards`

输入不变（fragments 的 `derived_experience / topic / summary / user_id / date`），变化：

1. 加载 `card_content.yaml` 模板 + 兜底函数
2. 卡片写入字段扩展为：
   `question / solution / key_points / tags / category / classification / applicable_scene / last_verified_at`
   （question 用模板 question；solution 用模板 solution；原 summary 作为 `applicable_scene` 后的「本条实践记录」附注或 tags 说明，不丢信息）
3. `category` 取模板；缺失时按 `taxonomy` 关键词兜底
4. 质量字段沿用现有 a_class_links 聚合逻辑；`last_verified_at = max(事件时间, contributed_date)`
5. 写入 embedding：
   - 优先用 storage 现有 embedding 生成入口；若 `embedding_set` 需要向量，按 `embeddings` 表现有维度生成确定性归一化向量（`hashlib` 产生种子 → 固定长度）
   - `store.embedding_set(card_id, vec, LIBRARY_PERSONAL, domain, category)`
6. 写入 question_norm：
   `question_norm_store.get_question_norm_store().upsert(card_id, question, clean, clean, [], 0.0, "fallback", "rule")`
7. 清理范围扩展：`cards / card_locations / embeddings / card_question_norm / quality_events(scene='mock')`

### 4.4 新增 `load_feedback_seeds()`

- 实现 3.5 两段逻辑（A 卡 + shared 抽样）
- 供 `run()` 在 `load_mock_a_cards` 之后调用
- 返回 `(a_events, shared_events, shared_cards)` 供打印

### 4.5 `run()` 与 `verify()`

`run()` 新顺序：

```
purge → employees → projects → fragments → daily_reports → 短日报
→ A 类卡 → 反馈事件 → apply_expert_visibility → verify → 打印统计
```

`verify()` 增加（仅 `db_path == DB_PATH` 时）：

- `user_profiles` 应为 16；`projects` 应为 13
- `A_emp%` 卡数 ≥ 70，且 `embeddings` 覆盖 100%
- `quality_events`（`scene='mock'`）≥ 300
- `expert_profiles` 可见数 ≥ 12
- 原有 6 项检查全部保留

新增打印：员工数、项目数、碎片数、日报数、A 卡数、embedding 覆盖率、事件数、专家可见数。

## 5. 验收标准

1. `python mock_importer.py` 退出码 0，末尾打印统计符合表 1
2. `python mock_importer.py --verify` 退出码 0
3. 重跑两次，各表计数完全一致（幂等）
4. 专家检索「分布式事务」能返回 emp_009；「K8s排障」能返回 emp_013/emp_014
5. 知识检索「熔断阈值」能命中 A_emp001_001（语义检索生效，证明 embedding 可用）
6. 卡片详情可见 `key_points / tags / category / applicable_scene / last_verified_at`
7. 卡片反馈区可见多条 solved/unsolved 事件（A 卡与 shared 抽样卡）
8. 项目详情 proj_010 ~ proj_013 展示负责人与成员

## 6. 风险与回滚

- 风险：storage 的 `embedding_set / update_card_quality / quality_events` 签名与假设不符 → 实施时先读 `storage.py` 与 `expert_map.py` 对应函数，按真实签名适配，不新增表
- 风险：shared 库抽样规模随真实数据变化 → 以「约 150 张」为目标，用比例 + 上限双重约束
- 回滚：`git checkout` 恢复 `mock_importer.py / mock_data / user_profiles`；数据库侧重跑一次导入即可回到原 8 人状态（只影响 mock 范围）
