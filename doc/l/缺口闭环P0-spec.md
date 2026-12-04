# 缺口驱动与知识补全闭环 · P0 实现规格（Spec）

> 依据：[缺口驱动与知识补全闭环方案](./缺口驱动与知识补全闭环方案.md) §十三 P0 范围。
> 本次只实现 P0 闭环骨架，P1/P2（信号 3/4、隐式反馈、引用统计、转交、后两级路由、LLM 聚类）明确不做。
> 附加用户已确认的导航调整：主导航新增一级「项目」板块（五入口：概览 / 项目 / 经验查询 / 问经验 / 我的回顾）。

## 一、目标与验收口径

实现一条可演示的完整链路：

搜索 / 对话产生未命中信号 → 异步写 `query_events` → 准实时聚类为 `knowledge_gaps` → 已覆盖判定防噪 → 优先级达标后系统自动匹配邀请人并发送通知 + 待办 → 被邀请人打开 `#/cards/new?gap=...` 补卡 → `POST /api/cards` 落库发布 → 自动判定覆盖并闭合缺口 → 回链所有提问者（通知直达卡片）。

验收必须同时满足：

1. 测试预设下，2 个不同账号对库内不存在的主题各搜索 1 次，聚类后生成 1 条 `open` 缺口；
2. 缺口优先级达标后自动产生 1 条 `gap_invitations.pending`，被邀请人收到 `type=gap_invite` 通知与一条 `source=gap` 待办；
3. 被邀请人访问 `GET /api/gaps/{gap_id}` 能拿到主题与原始问法；`POST /api/cards` 发布新卡后，缺口变为 `resolved` 并回填 `resolved_card_id`；
4. 提问者收到 `type=gap_resolved` 通知，payload 含 `card_id`，前端点击进入 `#/search?card_id=...` 并自动打开卡片抽屉；
5. 生产默认阈值保持不变（不因测试拉低），`gap_enable=false` 时全链路静默、不影响检索与对话。

## 二、数据模型（全部落在 `knowledge_meta.db`）

新建四张表，统一由 `GapStore` 建表与读写（独立 SQLite 连接，WAL，thread-local，口径与 `question_norm_store.py` 一致）。

### 2.1 `gap_config`（单行 id=1，JSON）

与 `search_config` 同构。字段与生产默认值严格取自方案 §3.4：

```
gap_enable=True
gap_signal_low_relevance=0.62
gap_signal_followup_window=3600
gap_signal_unsolved_weight=0.5
gap_signal_repeat_window=24
gap_signal_repeat_min_count=2
gap_signal_repeat_first_weight=0.5
gap_signal_repeat_next_weight=0.2
gap_signal_dedup_window=21600
gap_covered_relevance=0.65
gap_upgrade_score=3.0
gap_upgrade_min_users=2
gap_upgrade_distinct_users=3
gap_invite_priority=3.0
gap_invite_cooldown=86400
gap_invite_daily_cap=3
gap_invite_global_rate=10
gap_invite_pending_days=7
gap_resolve_relevance=0.60
gap_no_activity_days=30
gap_recency_half_life_days=14
```

测试预设（`TEST_PRESET`）按方案对照表：0.30 / 1800 / 0.5 / 6 / 2 / 0.5 / 0.2 / 3600 / 0.45 / 1.0 / 1 / 2 / 1.0 / 300 / 10 / 0 / 2 / 0.40 / 7 / 30。

读取顺序：持久化行 → 环境变量 `KNOWLEDGE_GAP_PROFILE=test` 时用测试预设 → 生产默认。`set_gap_config` 支持 `{"_profile": "test"}` 一键切换预设，未知键忽略。

### 2.2 `query_events`

字段按方案 §4.1：`id, user_id, scene, session_id, message_id, query_text, query_norm, query_signature, project_id, top_relevance, cited_count, hit, signal_tags, created_at`。
索引：`(query_signature)`、`(user_id, created_at)`、`(created_at)`。

### 2.3 `knowledge_gaps`

字段按方案 §5.2，唯一约束 `(query_signature, project_id)`；索引 `status`、`priority`。

### 2.4 `gap_invitations`

字段按方案 §7.1，唯一键 `(gap_id, invitee_id)`；`status` 允许 `pending/accepted/produced/declined/forwarded/expired`（`expired` 仅用于超时轮转）。

## 三、后端模块与函数（精确到文件）

### 3.1 新增 `knowledge/gap_store.py`

- `@dataclass GapConfig`：上述 21 个配置字段 + `updated_at`；`to_dict()` / `from_dict()`。
- `DEFAULTS = GapConfig()`；`TEST_PRESET: dict`。
- `get_gap_config()` / `set_gap_config(updates)`。
- `class GapStore`：
  - `add_event(...)`：写前按 `(user_id, query_signature, gap_signal_dedup_window)` 去重；返回写入 id 或 `None`。
  - `events_since(ts, limit=5000)`：聚类扫描。
  - `get_gap(gap_id)` / `find_gap(sig, project_id)` / `list_gaps(statuses, limit)`。
  - `upsert_gap(...)`：按 `(sig, project_id)` 插入或更新计数、加权分、样本问法、asker_ids、priority。
  - `update_gap(gap_id, **fields)`。
  - `add_invitation(gap_id, invitee_id, inviter_id="system")`（唯一键冲突返回 `None`）。
  - `list_invitations(gap_id)` / `get_invitation(gap_id, invitee_id)` / `update_invitation(...)`。
  - `count_invites_for_invitee_since(uid, ts)` / `count_invites_since(ts)` / `pending_invitations_older_than(ts)`。
  - `stats()`：缺口按状态计数（供调试接口）。
- `get_gap_store()` 单例。

### 3.2 新增 `knowledge/gap_service.py`

纯业务编排，不依赖 Web 层；所有后台线程 `daemon=True`，异常吞掉并记日志，绝不影响主请求。

- `normalize_query(text)`：复用 `mcp_tools.q_normalize.clean_question`，再做小写、去首尾标点、压缩空白。
- `signature_of(text)`：`md5(normalize_query)`。
- `record_query(scene, query, user_id, top_relevance=0.0, cited_count=0, project_id="", session_id="", message_id=None)`：
  - `gap_enable=false` 或空 query / 空 user_id 直接返回；
  - 信号 1（search）：`top_relevance < gap_signal_low_relevance` → `[{"t":"low_relevance","w":1.0}]`；
  - 信号 2（chat）：`cited_count == 0` 或 `top_relevance < gap_signal_low_relevance` → `[{"t":"no_citation","w":1.0}]`；
  - 命中则 `add_event`，随后 `kick_cluster()`（5 秒去抖后台线程）。
- `kick_cluster()`：全局锁 + 5 秒去抖，异步跑 `cluster_and_promote`。
- `is_covered(queries, cfg)`：对每条原始问法调用 `knowledge_search_ex(q, k=1, library=None)`，取最高 `similarity`；`>= gap_covered_relevance` 视为已覆盖。
- `cluster_and_promote()`：
  1. 扫最近 7 天 `query_events`，按 `(query_signature, project_id)` 聚合；
  2. 计算 `occurrence_count / weighted_score / miss_count / unsolved_count / distinct_users / asker_ids / sample_queries (最多 5 条) / topic`；
  3. 未达升级条件（`weighted_score ≥ score 且 distinct_users ≥ min_users` 或 `distinct_users ≥ distinct_users_threshold`）→ 跳过；
  4. 升级前 `is_covered`，已覆盖则只留痕、不建缺口（已有缺口则 `dismissed`）；
  5. `upsert_gap`，计算 `priority = weighted_score × log2(distinct_users+1) × exp(-age_days / half_life)`；
  6. `status=open` 且 `priority ≥ gap_invite_priority` → `invite_next(gap)`。
- `route_candidates(gap, cfg)`：
  - 有 `project_id`：`project_store.list_members`，owner 优先，其次其余成员；排除所有 `asker_ids` 与空 id；
  - 再追加 `expert_map.expert_search(query=topic, limit=5, exclude_user_id=每个 asker, viewer_id=首个 asker)` 命中的专家（内部已完成 published/accept_requests/可见性过滤）；去重、排除 asker；
  - 每项返回 `{user_id, reason}`。
- `invite_next(gap, cfg, force=False)`：
  - 冷却：`last_invited_at + gap_invite_cooldown > now` 且非 force → 跳过；
  - 过滤已邀请过的 `(gap, invitee)`；
  - 每人每日上限 `gap_invite_daily_cap`；全局每分钟上限 `gap_invite_global_rate`（0 不限）；
  - 命中候选人：写 `gap_invitations.pending`；`notification_store.notify(type="gap_invite", title="有人求助：{topic}", body=sample 摘要, payload={"kind":"gap_invite","gap_id","question","query_signature","project_id"})`；`todo_store.create_for_source(source="gap", source_ref=gap_id, due=+3天, text="补一张经验卡：{topic}")`；
  - 更新缺口 `status="inviting"`、`last_invited_at=now`。一次最多邀请 1 人（P0）。
- `accept_invitation(gap_id, uid)`：邀请 `accepted`，缺口 `assigned`。
- `decline_invitation(gap_id, uid)`：邀请 `declined`，随后 `invite_next(gap, force=True)`。
- `mark_produced(gap_id, uid, card_id)`：邀请 `produced`，缺口 `assigned`。
- `close_gaps_for_card(card)`：
  - 取 `status ∈ {open, inviting, assigned}` 的缺口（上限 200）；
  - 对每条缺口，对 `sample_queries` 调 `knowledge_search_ex(q, k=5)`，找到 `card_id` 命中且 `similarity ≥ gap_resolve_relevance` 即闭合；
  - 闭合：`resolved` + `resolved_card_id/resolved_by/resolved_at`；对应邀请标 `produced`；
  - 向 `asker_ids`（排除补卡人）发 `type="gap_resolved"` 通知，`payload={"kind":"gap_resolved","card_id","gap_id"}`。
- `cleanup()`：缺口 `gap_no_activity_days` 无活动 → `dismissed`；`pending` 邀请超 `gap_invite_pending_days` → `expired` 并尝试 `invite_next`。
- `gap_detail(gap_id, viewer)`：返回缺口展示字段 + 当前用户邀请状态；`asker_ids` 脱敏为 `asker_count`。
- `gap_list(statuses, limit)`：缺口列表（脱敏）。

### 3.3 修改 `knowledge/todo_store.py`

新增 `create_for_source(user_id, text, source, source_ref, due_date=None)`：按 `(user_id, text)` 幂等写入，`date=今天`，`source/source_ref` 由调用方指定。仅供 gap 使用，不改动既有日报同步逻辑。

### 3.4 新增 `knowledge/web/api/gaps.py`

- `GET /api/gaps`：`status`（逗号分隔，默认 open,inviting,assigned）、`limit`；脱敏列表。
- `GET /api/gaps/{gap_id}`：登录 + 权限（被邀请人 / 提问人 / 项目成员之一），否则 404。
- `POST /api/gaps/{gap_id}/accept`、`POST /api/gaps/{gap_id}/decline`：仅被邀请人可操作。
- `POST /api/gaps/run`：手动触发 `cluster_and_promote`（用于演示与测试，返回统计）。
- `GET /api/gaps/stats`：缺口状态计数。

### 3.5 修改 `knowledge/web/api/cards.py`

新增 `POST /api/cards`（放在 `GET /api/cards/{card_id}` 之前）：

- Body：`question, solution, key_points[], tags[], project_id, visibility(personal|team|public), gap_id, domain, category, classification`。
- 校验：question / solution 非空；`project_id` 必须为当前用户所属项目，否则 400；`visibility=public` 需显式传入（默认 personal）。
- 落库：`project_id` → `library=team, visibility=team`；`public` → `library=shared, visibility=public`；否则 `library=personal, visibility=personal`。
- 写入 `question_norm_store`（规则清洗，`status=fallback`，`model=rule`）。
- 若带 `gap_id`：校验邀请归属后 `mark_produced`。
- 同步调用 `gap_service.close_gaps_for_card(card)`。
- 返回 `{ok, card_id, library, visibility, closed_gap_ids}`。

### 3.6 埋点：`web/api/search.py` 与 `web/api/chat.py`

- `search.py`：`_title_search` 与全文检索两个分支结束后，异步调用 `record_query(scene="search", query, user_id=caller, top_relevance=...)`：
  - 标题模式：有结果 1.0，无结果 0.0；
  - 全文模式：过滤后第一条 `similarity`，无结果 0.0。
  - 用 `threading.Thread(daemon=True)`，异常吞掉。
- `chat.py`：`api_chat`、流式 `_run`、`_grounded_result` 完成后异步 `record_query(scene="chat", query, user_id, top_relevance=result.top_similarity or 0, cited_count=len(references), session_id)`。

### 3.7 新增 `knowledge/web/gap_scheduler.py`

- `start()`：启动守护线程；每 `GAP_CLUSTER_INTERVAL_SEC`（默认 600 秒）跑一次 `cluster_and_promote`；每天本地时间 03:00 跑一次 `cleanup`；启动 10 秒后先跑一次。
- `stop()`：置事件并 join（超时 2 秒）。
- 在 `web/app.py` lifespan 中与 `project_pack_scheduler` 一起启停。

### 3.8 修改 `knowledge/mcp_server.py`

新增两个工具：

- `gap_config_get() -> dict`
- `gap_config_set(updates: dict) -> dict`（支持 `{"_profile":"test"}`）

## 四、前端改动（精确到文件）

1. `web/static/index.html`：主导航新增 `<a class="tab" href="#/projects" data-route="projects">📁 项目</a>`，置于「概览」之后。
2. `web/static/js/router.js`：导入 `pages/cards.js`，`routes` 增加 `cards`；更新头注释。
3. 新增 `web/static/js/pages/cards.js`：
   - 路由 `#/cards/new?gap=...&from=invite` 或 `?project=...`；
   - 读 `gap` → `GET /api/gaps/{gap}` 预填问题（第一条 sample_query）、项目、上下文提示；
   - 读 `/api/projects?scope=me` 渲染项目下拉；
   - 字段：问题、方案、要点（每行一条）、标签、可见范围；
   - 提交 `POST /api/cards`，成功后 `location.hash = '#/search?card_id=' + card_id`。
4. `web/static/js/pages/projects.js`：`render` 在无 `path[1]` 时渲染「项目列表」页：
   - 调 `/api/projects?scope=me` 与 `?scope=all` 切换；
   - 卡片展示名称、领域、状态、我的角色，点击进入 `#/projects/{id}`；
   - 详情页面包屑「项目」改为指向 `#/projects`。
5. `web/static/js/components/notifications.js`：
   - `ICONS` 增加 `gap_invite: '🤝'`、`gap_resolved: '✅'`；
   - `navigateFrom`：`kind=gap_invite` → `#/cards/new?gap=...&from=invite`；`kind=gap_resolved` → `#/search?card_id=...`。
6. `web/static/js/pages/search.js`：支持 `query.card_id`，在 `query.card` 逻辑旁一并 `openDetail`。

## 五、明确不做（P1/P2）

信号 3/4、同人重复检索、隐式 solved/unsolved 推断、`card_citations`、夜间 corroboration 重算、婉拒主题 30 天记忆、转交、后两级分享路由、LLM 主题聚类、缺口仪表盘。

## 六、验证步骤

1. 静态：`python -m py_compile gap_store.py gap_service.py web/api/gaps.py web/api/cards.py web/api/search.py web/api/chat.py web/gap_scheduler.py todo_store.py mcp_server.py`。
2. 服务级：新增 `knowledge/smoke_gap.py`（测试脚本，运行后可清理）：
   - 切测试预设；
   - 两个用户各 `record_query` 一次低相关搜索；
   - `cluster_and_promote` 后断言生成缺口；
   - 断言生成邀请、通知、待办；
   - 用 `store.add_card` + `close_gaps_for_card` 断言缺口 resolved 且提问者收到通知。
3. 接口级：启动 uvicorn，`curl` 验证 `GET /api/gaps/{id}`、`POST /api/cards`、`GET /api/search?card_id=` 页面链路。
4. 浏览器：登录 emp_002 → 通知点邀请 → 补卡页预填 → 发布 → 提问者 emp_001 收到回链通知 → 点击打开抽屉；主导航「项目」列表可进入 proj_001 详情。
5. 回归：`POST /api/search` 与对话正常；`gap_enable=false` 时不写事件。

## 七、风险与降级

- embedding 不可用：覆盖判定走 `knowledge_search_ex` 的 BM25 降级，阈值仍生效；无候选则不闭合，不会误伤。
- 聚类耗时：只扫近 7 天、只对达升级门槛的组做覆盖判定、后台线程隔离。
- 邀请风暴：每日上限 + 全局速率 + 冷却 + 同缺口同人一次 + 不邀请提问者，全部在发邀请前硬校验。
- 配置缺失：全部字段有默认值，零配置可用；`gap_enable=false` 即完全静默。
