# 缺口闭环 P0 · 任务清单（Tasks）

> 配套：[缺口闭环P0-spec.md](./缺口闭环P0-spec.md)。按顺序执行，每项完成即自测。

## T1 配置与持久层

- [x] 新建 `knowledge/gap_store.py`
  - [x] `GapConfig` 21 个字段 + 生产默认 + `TEST_PRESET`
  - [x] `gap_config_get/set`（支持 `_profile`）
  - [x] 四表建表：`query_events` / `knowledge_gaps` / `gap_invitations` / `gap_config`
  - [x] 事件去重写入、聚类扫描、缺口 upsert/更新、邀请增查改、计数与 stats
- 验收：`python -c "import gap_store; ..."` 建表成功；`set_gap_config({'_profile':'test'})` 返回测试值。

## T2 闭环业务服务

- [x] 新建 `knowledge/gap_service.py`
  - [x] `record_query`（信号 1/2，去重）+ `kick_cluster` 去抖
  - [x] `cluster_and_promote`（聚合、升级条件、覆盖判定、优先级、状态机）
  - [x] `is_covered`（bge 原始余弦 top-1）
  - [x] `route_candidates`（项目成员 → 专家地图）
  - [x] `invite_next`（冷却/日上限/全局速率/去重/不邀请提问者）+ 通知 + 待办
  - [x] `accept_invitation` / `decline_invitation` / `mark_produced`
  - [x] `close_gaps_for_card`（覆盖 → resolved → 回链 asker）
  - [x] `cleanup`（无活动 dismiss / 邀请超时轮转）
  - [x] `gap_detail` / `gap_list`（脱敏）
- [x] `todo_store.py` 新增 `create_for_source`
- 验收：`smoke_gap.py` 全流程断言通过（PASS）。

## T3 Web API

- [x] 新建 `web/api/gaps.py`：list / detail / accept / decline / run / stats
- [x] `web/api/cards.py` 新增 `POST /api/cards`（项目权限、库路由、Q 规范化、写向量、mark_produced、闭合）
- [x] `web/api/search.py` 埋点（标题 / 全文）
- [x] `web/api/chat.py` 埋点（非流式 / 流式 / grounded）
- [x] `web/app.py` 注册 gaps 路由 + 启停 gap_scheduler
- [x] 新建 `web/gap_scheduler.py`（10 分钟聚类、每日 03:00 清理、启动预热）
- 验收：uvicorn 启动无异常；`GET /api/gaps/stats` 返回 200。

## T4 MCP 工具

- [x] `mcp_server.py` 注册 `gap_config_get` / `gap_config_set`
- 验收：`python -m py_compile mcp_server.py` 通过。

## T5 前端

- [x] `index.html` 主导航新增「项目」
- [x] `router.js` 注册 `cards` 路由
- [x] 新建 `pages/cards.js` 补卡页（gap 预填 / 项目选择 / 发布）
- [x] `pages/projects.js` 无 id 时渲染项目列表（me/all）
- [x] `components/notifications.js` 图标与跳转（gap_invite / gap_resolved）
- [x] `pages/search.js` 支持 `query.card_id`
- 验收：五导航可见；`#/projects` 列表 → `#/projects/proj_001` 详情正常（浏览器 PASS）。

## T6 端到端验证

- [x] `python -m py_compile` 全部改动文件
- [x] `python smoke_gap.py` 输出 PASS
- [x] HTTP：`GET /api/gaps/{id}`、`POST /api/cards`（返回 closed_gap_ids）、`GET /api/search` 回归
- [x] 浏览器：项目导航/列表/详情、`#/cards/new` 表单、`#/search?card_id=` 自驱抽屉均 PASS
- [x] 回归：搜索正常写事件（已清理测试事件）；`gap_enable=false` 不写事件；配置已恢复生产预设

## T7 文档回填

- [x] 在 `缺口驱动与知识补全闭环方案.md` 末尾追加「P0 落地状态」小节（实现文件、配置入口、验证方式、余弦口径说明）
