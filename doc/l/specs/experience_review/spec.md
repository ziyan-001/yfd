# 经历总结 Agent · 实现 Spec（P0 聚合 + P1 对话路由）

> 依据：[经历总结Agent设计方案](../../经历总结Agent设计方案.md) §五（5.2 返回结构 / 5.3 贡献卡口径 / 5.4 路由 / 5.5 降级）
> 目标：把「工具层已实现、对话未聚合」的缺口补齐。本 Spec 只做后端确定性能力，不引入新 LLM 依赖。

---

## 一、现状结论（已读代码确认）

| 能力 | 现状 | 结论 |
|---|---|---|
| `experience_search` / `period_report_generate` / `project_timeline` | 已实现并注册 | 复用，不改 |
| 碎片按人/项目/期间过滤 | `fragment_store.list_by_window(user_id, project_id, date_from, date_to, ...)` | 复用 |
| 碎片 L2 字段 | `bucket` / `evidence` / `decisions` / `derived_experience` / `project_id` 均已入库，`_row_to_dict` 自动解析 JSON | 复用 |
| 日报按期间 + 用户查询 | `daily_report_store.list_reports` **不支持 user_id / date_to** | 需新增 `list_by_window` |
| 卡片按贡献人查询 | `storage` 有 `get_cards_by_ids`，**无 contributor 查询** | 需新增 `list_cards_by_contributor` |
| 卡片质量信号 | `feedback.get_card_quality` / CardRecord 字段齐全（confidence/verify_count/disputed/solved） | 复用 |
| 项目字典匹配 | `project_store.list_projects` / `get` | 复用 |
| 对话意图路由 | `chat.py` 线性 DAG，无路由；`node_retrieve` 固定公开检索 + 碎片 top5 | 需新增 `node_route_intent` |
| 对话经历视图 | 无 `web/api/chat.py`，对话仅经 MCP 暴露 | 本轮不做前端页面 |
| LLM 降级 | `node_generate` 已有「LLM 未配置返回列表」 | 扩展为结构化经历渲染 |

**关键事实**：mock 数据中 `F_emp001_*` 等碎片带 `bucket`、`evidence={断言:[cap_xxx]}`、部分带 `derived_experience=A_emp001_00x`；A 类卡写入 personal 库，`contributor_id=emp_001`、`contributed_date` 与碎片日期一致；日报 `derived_experiences` 为卡片 id 列表。三条链路可并集去重。

---

## 二、改动清单（精确到文件与函数）

### 1. 新增 `knowledge/mcp_tools/experience_review.py`

零 LLM 纯函数模块，供 MCP 与 chat 共用。

**公开函数**

1. `experience_review(user_id, date_from=None, date_to=None, project_id=None, query="", include_cards=True, card_limit=10, period_label=None) -> dict`

   实现步骤：
   - `frags = fragment_store.get_fragment_store().list_by_window(user_id=user_id, project_id=project_id, date_from=date_from, date_to=date_to, limit=2000)`
   - `query` 非空时：调用 `experience_search.experience_search(query, k=500, user_id=..., project_id=..., date_from=..., date_to=...)`，用返回 `fragment_id` 集合与 `frags` 求交（保留窗口过滤，不让搜索越界）；搜索异常则忽略 query，不阻断。
   - `reports = daily_report_store.get_daily_report_store().list_by_window(user_id, date_from, date_to, report_type="daily", limit=2000)`
   - 统计：
     - `stats.fragments = len(frags)`
     - `stats.reports = len(reports)`
     - `stats.by_bucket` 固定键 `progress/decision/blocker/learning/other`，桶映射复用 `experience_tools._bucket_of` 的规则（`bucket` 优先，回退 `experience_type`：decision→decision、pitfall→blocker、result→progress、reflection→learning、其余 other）；为不依赖私有符号，在本模块内实现同名 6 行 `_bucket_of`。
     - `stats.cards = len(contributed_cards)`
   - `projects`：按 `fragment.project_id` 分组，`name` 取 `project_store.get_project_store().get(pid)["name"]`，缺失回退 pid；按碎片数降序；排除空 project_id。
   - `highlights`：优先 `bucket=="progress"` 且 `_evidence_valid(f)` 非空，不足 8 条时用任意带 evidence 的碎片补足；每条 `{text, fragment_ids:[fid], evidence:[capture_id...]}`。`text` 取 `summary`，缺省 `topic`。`evidence` 取 `frag["evidence"]` 所有 value 展平 + `frag["capture_id"]` 去重。
   - `decisions`：`bucket=="decision"`；`text` 取 `decisions[0]`（list）否则 `summary[:60]`；`{text, date, fragment_id}`。
   - `blockers`：`bucket=="blocker"`；`{text, date, fragment_id}`。
   - `contributed_cards`（§5.3 三条链路并集去重，保序）：
     1. `frags[*].derived_experience`（非空）
     2. `reports[*].derived_experiences`（list）
     3. `storage.get_store().list_cards_by_contributor(user_id, date_from, date_to)`（新方法）
     - `include_cards=False` 时跳过全部，`stats.cards=0`。
     - 用 `store.get_cards_by_ids(ids)` 取卡；**只保留真实存在的卡**（不编造）。按 `card_limit` 截断。
     - 每张卡：`{card_id, question, tier, confidence, verify_count, origin_report_id, contributed_date}`，`tier` 规则与 `experience_summary._frag_card_tier` 一致：`disputed`→`disputed`；`verify_count>0 且 solved>0`→`verified`；否则 `pending`。
   - 返回结构严格对齐 §5.2：
     ```json
     {"mode":"experience_review","period":{"from":"...","to":"...","label":"..."},
      "user_id":"emp_001","stats":{...},"projects":[...],
      "highlights":[...],"decisions":[...],"blockers":[...],
      "contributed_cards":[...],"degraded":false,"empty":false}
     ```
   - 空态：无碎片且无卡时 `empty=true`，`message="该期间暂无可回顾的经历记录"`，各列表为空、统计为 0，不调用 LLM。
   - `period`：`from/to` 原样回填；`label` 优先入参 `period_label`，否则 `f"{date_from} ~ {date_to}"`（两值都有）。

2. `resolve_period(text, now=None) -> dict | None`

   规则（`now` 默认 `datetime.now()`，便于测试注入）：
   - 今天 → `[today, today]`，label「今天」
   - 昨天 → `[today-1, today-1]`，label「昨天」
   - 本周 → 本周一~今天，label「本周」
   - 上周 → 上周一~上周日，label「上周」
   - 本月 → 本月 1 日~今天，label「本月」
   - 上个月 / 上月 → 上月 1 日~上月最后一天，label「上个月」
   - 近 N 天（正则 `近\s*(\d+)\s*天`）→ `[today-(N-1), today]`，label「近N天」
   - 本季度 / 上季度 → 对应季度首日~今天 / 上一季度首末日，label「本季度」「上季度」
   - 无命中返回 `None`

3. `match_project(text) -> dict | None`

   - 先按 `project_id` 直接命中；
   - 再遍历 `project_store.list_projects()`：项目全名在 text 中，或项目名按空白/`、`/`（`拆分后的 token（长度≥3）在 text 中；多个命中取 token 最长者，返回 `{project_id, name, matched}`。

4. `detect_intent(query, user_id) -> dict`

   规则顺序（先命中先返回）：
   1. **card_contribution**：命中 `贡献|经验卡|卡片|哪些经验` 且含 `我` → intent=`card_contribution`；时间词可选（缺省不限期间，label「全部」），`include_cards=True`。
   2. **mixed**：`resolve_period` 命中 或 命中经历词，且含 `差异|对比|区别|公开|通用|竞品` → intent=`mixed`（先经历后公开）。
   3. **experience**：`resolve_period` 命中且含经历词，或 `match_project` 命中且含经历词/`做了什么` → intent=`experience`，带 `date_from/date_to/project_id`；无时间词时默认近 7 天，label「近7天」。
   4. **clarify**：含 `项目` 且 `match_project` 为 None，且已判定 experience/mixed → intent=`clarify`，`message="未匹配到具体项目，请补充项目名称"`。
   5. 其他 → intent=`knowledge`。
   - 经历词：`做了什么|干了什么|做了哪些|完成了什么|经历|回顾|复盘|周报|月报|总结|进展|产出|工作内容|忙了什么`

### 2. `knowledge/daily_report_store.py`

新增：
```python
def list_by_window(self, user_id, date_from=None, date_to=None,
                   report_type="daily", limit=2000, offset=0) -> list[dict]
```
- SQL：`WHERE user_id=? [AND date>=?] [AND date<=?] [AND report_type=?] ORDER BY date ASC LIMIT ? OFFSET ?`
- 复用 `_row_to_dict`（JSON 列表 + contains_sensitive bool）。

### 3. `knowledge/storage.py`

新增（放在 `get_cards_by_ids` 后）：
```python
def list_cards_by_contributor(self, contributor_id, date_from=None,
                              date_to=None, library=None, limit=500) -> list[CardRecord]
```
- `library=None` 时跨 `_CARD_LIBRARIES` 合并；`_legacy` 时只查 `self.conn` 一次，避免重复。
- SQL：`WHERE contributor_id=? [AND contributed_date>=?] [AND contributed_date<=?] ORDER BY contributed_date DESC LIMIT ?`
- 结果按 `contributed_date` 降序、`card_id` 去重，截断 `limit`。

### 4. `knowledge/mcp_server.py`

- `from mcp_tools import experience_review as _experience_review`
- 在经历工具区注册：
```python
@mcp.tool()
def experience_review(user_id, date_from=None, date_to=None, project_id=None,
                      query="", include_cards=True, card_limit=10) -> dict:
    """经历回顾聚合：按人/期间/项目返回统计、项目归纳、关键进展、决策、阻塞与贡献卡片（零 LLM）。"""
```
- 透传调用 `_experience_review.experience_review(...)`。

### 5. `knowledge/mcp_tools/chat.py`

**State 新增**：`intent: str`、`experience: dict`、`needs_clarification: bool`。

**新增节点 `node_route_intent`（插在 `load_history` 之后、`rewrite` 之前）**
- `info = detect_intent(state["query"], state.get("user_id") or "")`
- `intent` 属于 `experience / card_contribution / mixed` 且 `user_id` 非空时：
  `review = experience_review(user_id, date_from=info.date_from, date_to=info.date_to, project_id=info.project_id, include_cards=True, card_limit=int(cfg.get("chat_experience_card_limit", 10)), period_label=info.period_label)`
- 返回 `{intent, experience, needs_clarification, meta}`；任何异常吞掉并降级 `intent="knowledge"`，不阻断对话。

**`node_rewrite`**：`intent` 为 `experience / card_contribution / mixed` 时直接返回原 query，不做 LLM 改写（经历回顾不依赖检索改写，也避免无谓 LLM 调用）。

**`node_retrieve`**
- `intent in ("experience","card_contribution")`：跳过 `knowledge_search_ex` 与跨库 `experience_search`，`shared_cards=[]`、`fragments=[]`（回顾数据已在 `state.experience`）。
- `intent == "mixed"`：保留 `knowledge_search_ex`；跳过跨库碎片检索（回顾已含个人碎片）。
- 其他：保持现状。

**`node_detect`**
- `needs_clarification` → `branch="clarify"`。
- `intent in ("experience","card_contribution")` → `branch="experience"`，不跑冲突检测。
- `intent == "mixed"` → `branch="mixed"`，保留 `shared_cards`（冲突检测仍可跑，但分支优先 mixed）。
- 其余保持 A/B/C/conflict。

**`node_generate`**
- `branch=="clarify"`：直接返回 `info` 的追问文案，不调 LLM。
- `branch in ("experience","mixed")`：
  - 构造结构化经历上下文（period/stats/projects/highlights/decisions/blockers/contributed_cards），system 增加硬约束：**只能基于给定事实叙述，不得新增事实或卡片，不得编造 id；引用进展/决策/阻塞标 `[fragment_id]`，引用贡献卡标 `[card_id]`**。
  - LLM 未配置或调用失败 → 调用 `_render_experience(review, intent)` 确定性渲染 markdown（含统计、项目、关键进展、决策、阻塞、贡献卡/空态），`degraded=True`。
- 其余分支保持现状。

**`node_validate`**
- `valid_frag_ids` 追加 `experience` 中 highlights/decisions/blockers 的 fragment_id；`valid_card_ids` 追加 contributed_cards 的 card_id。
- 为 experience/mixed 追加参考列表：贡献卡用 `{kind:"card", card_id, question, confidence_label}`，进展/决策/阻塞用 `{kind:"fragment", fragment_id, question=topic}`；去重。
- 其余逻辑不变。

**`build_chat_graph`**：新增边 `load_history → route_intent → rewrite`。

**`knowledge_chat` 返回值**：新增 `intent`、`experience`（原始结构化 review）；`meta` 不变。

### 6. `knowledge/smoke_experience.py`

追加只读断言（不写库、不调 LLM）：
- `experience_review("emp_001","2026-10-19","2026-11-06")`：`stats.fragments>0`、`stats.reports>0`、`by_bucket` 键齐全、`projects` 含 `proj_001`、`highlights` 非空且每条有 `fragment_ids`、`decisions` 非空、`contributed_cards` 非空且 `tier ∈ {verified,pending,disputed}`、`degraded=False`。
- 项目过滤：`experience_review("emp_001", project_id="proj_001")` 全部碎片项目一致。
- 空态：`experience_review("emp_001","2020-01-01","2020-01-02")` → `empty=True`、各列表为空。
- `resolve_period("近7天", now=datetime(2026,12,2))` → `date_to=="2026-12-02"`、`label=="近7天"`；`resolve_period("上周", now=...)` 返回周一~周日。
- `detect_intent` 五例：`我这周做了什么`→experience；`上个月在交易系统项目做了什么`→experience 且 `project_id` 非空；`我贡献了哪些经验卡`→card_contribution；`Sentinel 怎么配置`→knowledge；`我这周的熔断方案和公开经验有什么差异`→mixed。
- 路由节点：构造 `chat.node_route_intent` 入参 state（cfg 用默认配置、user_id=emp_001），断言 `intent=="experience"`、`experience.stats.fragments>0`。
- 降级渲染：断言 `chat._render_experience(review, "experience")` 含「经历回顾」且有统计行。

---

## 三、明确不做（本轮范围外）

- 不新增前端页面/路由（当前无对话 Web API，避免空做 UI）。
- 不改检索加速与并发改造既有逻辑（三态改写默认 off、读模型、缓存、单飞）。
- 不做 `dehydrate` 远期能力。
- 不修改 `knowledge/_test_two_cards.py`（历史脚本含硬编码 key，另行提醒用户，不擅动）。

---

## 四、验收与验证

1. `cd knowledge && python smoke_experience.py` → 全部 PASS（原 25 项 + 新增断言）。
2. `cd knowledge && python smoke_search.py` → 回归 PASS（检索加速无回退）。
3. 数据基线不变（只读测试）：
   - shared 卡 657 / personal 卡 18
   - `quality_events` = 0
   - `A_emp001_003.confidence` = 0.82
   - `daily_reports` = 200 / `fragments` = 102
4. 重启后台 uvicorn（端口 8000）并验证 `/api/...` 正常、MCP 工具 `experience_review` 可列出。
5. 文档回写：
   - 设计方案 §三/§五 状态：`experience_review` ✅、对话路由 ✅、前端视图仍 📋；
   - 《模块文件索引》新增 `mcp_tools/experience_review.py` 与两个 store 新方法；
   - 记录返回字段与路由规则与实现一致。

---

## 五、风险与决策

- **query 过滤语义**：`experience_review.query` 仅用于在窗口内按 BM25 收窄，绝不扩大时间范围；搜索异常时忽略 query，保证「统计不虚高、空态不误报」。
- **贡献卡缺失**：并集里若卡 id 在库中不存在，直接丢弃（不编造、不占 `stats.cards`）。
- **意图误判**：规则路由可被 `knowledge` 兜底；`mixed` 才双检索，纯经历不触发公开检索，避免答非所问。
- **LLM 不可用**：始终有确定性渲染，`degraded=true` 但内容完整。

---

## 六、项目经验卡（team 库）链路补充（2026-12-03 已实现）

在 P0/P1 聚合之外，补齐「项目经历 → 团队可复用经验」：

1. **数据**
   - `cards.project_id`：三库建表默认空串，存量库 `_NEW_CARD_COLUMNS` 补列；仅 team 项目卡写入。
   - `project_members(project_id, user_id, role owner/member, joined_at, PK(project_id,user_id))` + `idx_pm_user`；`ProjectStore` 提供 `add_member/remove_member/list_members/is_member/list_projects_for_user/list_owned_projects`。
2. **生成**
   - `python -m mcp_tools.report_extract --project proj_001 [--project-top N] [--apply]`：按项目碎片主题聚类，写 `library=team`、`visibility=team`、`contributor_id=负责人`、`project_id`、`source_type=project_refined`、`source_name="项目经验·项目名"`；幂等键 `project_id + problem_cluster_id(hash(project_id:topic))`。
   - 负责人日报（`web/report_service.py`）追加「## 项目经验（负责人）」，按项目输出项目决策 / 需规避·注意 / 关键进展，仅 `list_owned_projects` 命中者渲染，零 LLM。
3. **消费与权限**
   - `knowledge_chat(project_id=...)`：需 user_id 且为成员；意图固定 knowledge，只召回该项目 team 卡；固定输出「开发时需要规避的点」「上线注意事项」「已知坑」，无依据写「项目经验未覆盖」；返回 `project`。
   - `GET /api/projects?scope=me|owned|all&domain=`、`GET/POST /api/projects/{pid}/members`、`DELETE .../members/{uid}`（仅负责人，负责人不可移除）。
   - `/api/knowledge/todos`：本人 personal 卡 + 本人负责项目 team 卡，新增分组 `project`「我的项目经验卡」；卡片详情返回 `project_id`。
   - `/api/search`、`/api/cards/{id}`、`/api/cards/{id}/alternatives`：团队项目卡按成员校验，非成员过滤或 404。
4. **验收**
   - 非成员对话项目 → `project_forbidden`；非成员搜索不返回该项目卡；非成员直读卡片/同题多解 404。
   - 项目模式回答包含三段小标题，无依据条目含「项目经验未覆盖」。
   - 重复执行 `report_extract --project` 不产生重复卡（幂等键命中）。
   - 负责人日报含「项目经验（负责人）」段，普通成员日报不含。
