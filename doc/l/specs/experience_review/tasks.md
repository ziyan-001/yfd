# 经历总结 Agent · 实施 Tasks

> 对应 [spec.md](./spec.md)。按顺序执行；每步完成后更新状态。

## T0 基线确认
- [x] 记录数据基线：shared 657 / personal 18 / quality_events 0 / A_emp001_003.confidence 0.82 / daily_reports 200 / fragments 102
- [x] 确认后台 uvicorn 命令 id 与端口 8000

## T1 存储层补口
- [x] `daily_report_store.py` 新增 `list_by_window(user_id, date_from, date_to, report_type, limit, offset)`
- [x] `storage.py` 新增 `list_cards_by_contributor(contributor_id, date_from, date_to, library, limit)`
- [x] 只读自检：emp_001 期间日报 >0；emp_001 贡献卡 >0

## T2 聚合工具 experience_review
- [x] 新建 `mcp_tools/experience_review.py`
- [x] 实现 `experience_review()`（stats/projects/highlights/decisions/blockers/contributed_cards/empty/period）
- [x] 实现 `resolve_period()`（今天/昨天/本周/上周/本月/上月/近N天/本季度/上季度）
- [x] 实现 `match_project()`（项目 id / 全名 / 名称 token 匹配）
- [x] 实现 `detect_intent()`（card_contribution / mixed / experience / clarify / knowledge）
- [x] 纯函数自检：emp_001 2026-10-19~2026-11-06 返回非空且字段齐全

## T3 MCP 注册
- [x] `mcp_server.py` import + `@mcp.tool() experience_review` 透传
- [x] 工具列表可见、参数签名正确

## T4 对话路由与降级
- [x] `chat.py` State 增加 `intent / experience / needs_clarification`
- [x] 新增 `node_route_intent` 并接入 DAG（load_history → route_intent → rewrite）
- [x] `node_rewrite` 对经历类意图不改写
- [x] `node_retrieve` 纯经历跳过公开检索；mixed 保留公开检索
- [x] `node_detect` 增加 experience / mixed / clarify 分支
- [x] `node_generate` 经历上下文提示词 + `_render_experience` 确定性降级
- [x] `node_validate` 允许真实 fragment/card id，并生成经历参考列表
- [x] `knowledge_chat` 返回 `intent` / `experience`

## T5 测试
- [x] 扩展 `smoke_experience.py`：聚合统计、项目过滤、空态、时间解析、意图识别、路由节点、降级渲染
- [x] 运行 `python smoke_experience.py` 全 PASS
- [x] 运行 `python smoke_search.py` 回归 PASS
- [x] 数据基线复检（只读）

## T6 服务与文档
- [x] 重启后台 uvicorn（端口 8000），验证接口可用
- [x] 回写《经历总结Agent设计方案》状态（experience_review ✅、对话路由 ✅、前端 📋）
- [x] 回写《模块文件索引》新增文件与 store 方法
- [x] 汇总变更与遗留风险（含 `_test_two_cards.py` 硬编码 key 提醒）

## T7 项目成员与项目经验卡（2026-12-03 已完成）
- [x] `project_store.py`：新增 `project_members` 表（owner/member、joined_at、PK、`idx_pm_user`）
- [x] `ProjectStore`：`add_member` / `remove_member` / `list_members` / `is_member` / `list_projects_for_user` / `list_owned_projects`；create 自动登记负责人，初始化补登存量 owner
- [x] `storage.py`：cards 三库新增 `project_id`（`_NEW_CARD_COLUMNS` 迁移）+ `list_cards_by_project`
- [x] mock_data/projects.yaml：9 条项目（新增 `proj_009`），`proj_001`/`proj_009` 带 members

## T8 生成 / 对话 / API / 前端（2026-12-03 已完成）
- [x] `mcp_tools/report_extract.py`：项目经验卡提炼（team 库 / project_refined / project_id + cluster 幂等），CLI `--project/--project-top`
- [x] `web/report_service.py`：负责人日报追加「## 项目经验（负责人）」段（零 LLM）
- [x] `mcp_tools/chat.py`：项目模式（成员校验、只召回项目 team 卡、固定三段输出、返回 project）
- [x] `web/api/chat.py`：请求体新增 `project_id`
- [x] `web/api/experience.py`：`/api/projects` 列表与成员增删接口（仅负责人、负责人不可移除）
- [x] `web/api/cards.py`：详情返回 `project_id`；todos 增加「我的项目经验卡」分组；项目卡成员校验（非成员 404）
- [x] `web/api/search.py`：team 项目卡成员校验；支持 `mode=title|fulltext`（默认 title）
- [x] 前端：概览更名并移除「待办」tab；聊天页项目选择器与「项目经验」标签；搜索模式切换
