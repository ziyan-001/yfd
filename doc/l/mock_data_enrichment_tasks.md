# Mock 数据丰富任务清单

前置：阅读 `mock_data_enrichment_spec.md`，按 T1 → T6 顺序执行；每完成一项更新状态。

## T1 新增 8 名员工与专家授权

- [x] `mock_data/employees.yaml` 追加 emp_009 ~ emp_016（姓名/部门/domain/role_direction/avatar/stats/employment/created_at）
- [x] 全部 16 名员工补 `expert_consent`：新增 8 人 + emp_003/007/008 为 `published/company/accept_requests=true`；emp_005 不发布；001/002/004/006 保持现状
- [x] `stats.total_contributions` 新员工统一 6，`best_record` 与 representative_track_record 对齐

## T2 新增 8 份画像与 8 份经历

- [x] `user_profiles/emp_009_chenyi.yaml` ~ `emp_016_guoba.yaml`（6 个 expert_topics、track_record、totals、influence_score、avatar_description）
- [x] `mock_data/experiences/emp_009_chenyi.yaml` ~ `emp_016_guoba.yaml`：
  - 6 条 `a_class_links`（A_empNNN_001..006）
  - 1 周 8 条 fragments，其中 6 条 `derived_experience` 与链接一一对应
  - 冲突演示放在 emp_016「择时策略框架」vs emp_007（因 emp_015 主题表不含择时，等价覆盖该场景）
- [x] 确保每名员工恰好归属一个项目，experience 顶部 `project_id` 正确

## T3 新增 4 个项目

- [x] `mock_data/projects.yaml` 追加 proj_010 ~ proj_013（owner/members/role/description/sensitivity_notes）

## T4 卡片内容模板

- [x] 新建 `mock_data/card_content.yaml`：39 个主题的 question/solution/key_points/tags/category/applicable_scene
- [x] solution 具体可执行（3~6 步、含阈值/命令/判断标准）
- [x] 实现 `_fallback_template()` 兜底（topic 未命中时用 summary + 通用四段）

## T5 导入器改造

- [x] `load_employees`：读取 `expert_consent`，expert_profile 不存在时写入
- [x] 新增 `apply_expert_visibility()`：调用 `expert_map.rebuild_all()`，打印画像总数与可见数
- [x] 重写 `load_mock_a_cards`：
  - 富文本字段（question/solution/key_points/tags/category/classification/last_verified_at）
  - embedding 100% 覆盖（`store.embedding_set`）
  - question_norm 写入（统一走 meta 连接，避免多连接锁）
  - 清理 embeddings / card_question_norm / quality_events(scene='mock')
- [x] 新增 `load_feedback_seeds()`：
  - A 卡按 resolved/unresolved 生成事件（上限 12）+ disputed 补充
  - shared 库确定性抽样 135 张，每张 1~6 条事件并刷新 last_verified_at
  - 全部 `scene='mock'`、确定性、可重跑
- [x] `run()` 接入新步骤并打印统计；`verify()` 增加 16 人 / 13 项目 / A 卡 ≥70 / embedding 100% / 事件 ≥300 / 专家可见 ≥12
- [x] `mcp_tools/expert_map.py` 补充新主题别名（分布式事务、K8s排障等），保证新专家可被检索命中

## T6 验证与回归

- [x] `python mock_importer.py` 退出码 0
- [x] `python mock_importer.py --verify` 退出码 0
- [x] 连续执行两次，计数一致（幂等）
- [x] SQL 统计：user_profiles=16、projects=13、A_emp 卡=75、A 卡 embedding 覆盖 75/75、quality_events=877（solved 727 / unsolved 138 / disputed 12）、published 专家 12
- [x] 专家检索「分布式事务」命中 emp_009；「K8s排障」命中 emp_013/emp_014
- [x] 知识检索「熔断阈值」在 personal 库命中 A_emp001_001（跨库融合排序被 shared 卡片压到 10 名外，属正常排序）
- [x] 卡片详情返回 key_points/tags/category/适用场景/last_verified_at；反馈接口返回 11 条事件
- [x] proj_010 ~ proj_013 成员关系落库（owner + member 各 1）
- [x] 输出最终数据量对比与验证结果
