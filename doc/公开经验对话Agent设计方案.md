# 公开经验对话 Agent · 设计方案

> **文档性质**：设计方案（2026-12-02）。在保留现有「查证模式」的前提下，新增「对话模式」——模型根据 query 自行检索卡片、结合自身知识回答、支持溯源与长程对话，并叠加 **4 项差异化创新能力**（冲突感知 / 置信度标注 / 原始证据溯源 / 跨库联动）。文中区分「已有基础」与「待实现」。
> **关联文档**：[经历总结Agent设计方案](./经历总结Agent设计方案.md) · [全链路梳理与断点排查](./全链路梳理与断点排查.md) · [模块文件索引](../模块文件索引.md)

---

## 一、定位与边界

公开经验消费侧做**双模式并列**，不互相替代：

| 模式 | 工具 | 知识来源 | 约束 | 状态 |
|---|---|---|---|---|
| 查证模式 | `knowledge_answer`（现有） | **只用卡片**，卡片外禁止 | 严格 grounded，无证据拒答，引用校验 | ✅ 已实现，**保留不动** |
| **对话模式**（本方案） | `knowledge_chat`（新增） | 卡片 + 模型自身知识 + 个人碎片/日报 | 放宽约束，可溯源，可长程对话，叠加 4 项创新 | ✅ 已实现（LangGraph 编排，见 §十） |

两个工具并列注册在 [mcp_server.py](../mcp_server.py)，由前端/调用方显式选择。对话模式不修改 `knowledge_answer` 的任何逻辑。

**差异化定位**：市面上的 RAG chatbot 普遍是「query → 召回 top-k → 拼上下文 → 生成」。本对话模式的创新不做在这条通用链路上，而是长在项目独有的资产上——`disputed` 冲突标记、`problem_cluster_id` 同题聚类、贝叶斯 `confidence` + `verify_count` 质量信号、`source_url` 原始爬取源、A/B 类（公开卡 + 个人碎片/日报）同系统。这些是普通向量库没有的结构化关系。

---

## 二、整体架构（复用为主，新增会话层 + 创新增强层）

```
用户 query
  │
  ▼
conversation_store（新建，SQLite 持久化）── 读取会话历史 / 写入本轮
  │
  ▼
query_rewrite（已有）── 用历史上文改写当前 query，解决"那这个呢"指代
  │
  ▼
┌─ 跨库检索（创新 6）─────────────────────────────────────────────┐
│  knowledge_search_ex（已有，支持 library 参数）                  │
│  ├─ 公开库 shared：A 类经验卡片                                  │
│  └─ 个人库 personal：该用户的碎片 / 日报（按 caller_id 自动隔离）│
│  两路结果合并去重 → 候选卡片列表 + top-1 相似度（分支判定用）    │
└────────────────────────────────────────────────────────────────┘
  │
  ▼
┌─ 冲突检测（创新 1）─────────────────────────────────────────────┐
│  检查候选卡片是否命中 disputed 冲突簇 / 同一 problem_cluster_id  │
│  ├─ 命中冲突 → 走「冲突呈现」分支（不混说，并排呈现相悖经验）   │
│  └─ 无冲突 → 正常三分支                                          │
└────────────────────────────────────────────────────────────────┘
  │
  ▼
┌─ 对话生成 + 标注 ───────────────────────────────────────────────┐
│  系统提示 = 卡片上下文块（含置信度/冲突/权威元信息）+ 会话历史   │
│  行为规范：三分支输出（见 §三）                                  │
│  引用标注：句末角标 [card_id]，每条附可信度标签（创新 2）        │
│  来源列表附末尾，可回源原始爬取内容（创新 3）                    │
└────────────────────────────────────────────────────────────────┘
  │
  ▼
引用校验（复用 search_answer 现有逻辑）── 剔除幻觉 [card_id] 引用
  │
  ▼
落库：本轮 message + cited_cards 快照（含置信度）→ conversation_store
```

**已具备、直接复用的能力**（无需重写）：
- 检索流水线：语义+关键词混合召回 → 融合重排 → 可解释打分 —— [search.py](../mcp_tools/search.py)；对话模式的多轮改写由独立函数完成，检索流水线内部改写关闭（见 §六）
- 跨库参数：`knowledge_search_ex(library=...)` 已支持 shared/team/personal —— 创新 6 的基础
- 引用校验：正则提取 `[card_id]`，只保留本次检索到的，剔除幻觉 —— [search_answer.py L105-L123](../mcp_tools/search_answer.py#L105-L123)
- 质量信号字段：卡片已带 `confidence` / `disputed` / `verify_count` / `authority_level` / `problem_cluster_id` —— 创新 1、2 的基础
- 原始爬取源：`crawler_qa/raw/{source}/*.md` 200+ 文件可回源 —— 创新 3 的基础
- LLM 统一入口与降级 —— [llm_client.py](../llm_client.py)
- 权限/域/密级裁剪：检索层已按 caller_id 过滤，跨库检索时个人库只返回本人数据

**待新增**：
- `conversation_store.py`（会话持久化层）
- `mcp_tools/chat.py`（对话模式生成 + 行为规范 + 三分支判定 + 4 项创新逻辑）
- `mcp_tools/source_trace.py`（原始证据回源：按 card_id → source_ref → 读取原始 markdown 高亮命中句，创新 3）
- `mcp_server.py` 注册 `knowledge_chat`、`get_card_source` 工具

---

## 三、对话模式行为规范（已确认决策）

按检索结果分**三种分支**，输出结构固定。若命中冲突簇，优先走「冲突呈现」（见 §五.1）。

> 实现上在检索前还有确定性**意图路由**（`route_intent`）：经历回顾 / 贡献卡 / 混合分别走 `experience` / `mixed` 分支，无法定位项目时走 `clarify`；选定项目时固定 `intent=knowledge`（见 §十、§十一）。

### 分支 A：强命中（top-1 相似度 ≥ 高阈值，默认 0.7）
- 模型以卡片内容为主回答，**可自然结合自身知识做推理、展开、类比**
- 正文中来自卡片的论断，句末标角标 `[card_id]`，并附可信度标签（创新 2，见 §五.2）
- 回答末尾附「参考卡片」列表：卡片 question + 相似度 + 可信度 + 来源链接
- **不强调**"模型补充"标签——模型自然融合的知识不额外标注，只把有据可查的卡片引用标出来

### 分支 B：弱命中（有召回，但 低阈值 ≤ top-1 < 高阈值，默认 0.3~0.7）
- 开头轻提示："找到 X 张相关经验卡片，但相关性一般，以下结合参考与通用知识回答"
- 正文照常标 `[card_id]` + 可信度标签，末尾附参考卡片列表
- 作用：避免"幻觉式硬答"和"过度拒答"两个极端

### 分支 C：未命中（检索为空，或 top-1 < 低阈值 0.3）
- **必须先明确声明**："未检索到相关历史经验，以下回答基于模型通用知识，仅供参考，不代表公司既有经验。"
- 声明之后**允许模型自由回答**
- 跨库联动（创新 6）下，若公开库未命中但个人库命中，应提示"公开经验未覆盖，但在你的个人记录中找到相关内容"

> 阈值（高 0.7 / 低 0.3）为初始默认值，做成可配置旋钮（见 §七）。

---

## 四、引用标注与置信度（方案 1：角标 + 末尾来源列表）

**用户决策**：采用方案 1——检索结果来源附在回答后面，类似现有大模型对话的引用样式，**不强调**"模型补充"标签。

### 标注规则
1. 正文中引用某张卡片的论断时，句末标 `[c_xxx]`（card_id）
2. 每条引用附可信度标签（创新 2）：如 `[c_xxx ✅已验证3次]` / `[c_xxx ⚠️未验证]` / `[c_xxx ⚡有冲突]`
3. 回答末尾统一渲染「参考卡片」区，字段扩展为：
   `[{card_id, question, similarity, confidence, authority_level, disputed, verify_count, source_url, source_name}]`
4. 未命中（分支 C）：无参考卡片，开头声明无依据
5. **不**在正文里贴"模型补充"字样——命中/弱命中时模型自然融合的知识不额外标记

### 校验机制（复用现有）
- 生成后用现有引用校验逻辑（[search_answer.py L105-L123](../mcp_tools/search_answer.py#L105-L123)）：正则提取所有 `[card_id]`，剔除不在本次检索结果中的幻觉引用
- 降级：若校验发现大量非法引用（说明 LLM 乱标），降级为不展示引用角标，仅末尾保留真实检索到的卡片列表，并提示"本轮引用校验未通过，请以参考卡片为准"

### 与查证模式的区别
| | 查证模式 `knowledge_answer` | 对话模式 `knowledge_chat` |
|---|---|---|
| 卡片外知识 | 禁止 | 允许（未命中时明确声明无依据） |
| 引用标注 | 强制每条论断带 `[card_id]` | 卡片论断带角标 + 可信度标签，模型融合知识不标 |
| 冲突处理 | 分别列出来源不选边 | 主动检测冲突簇，走冲突呈现（创新 1） |
| 未命中 | 拒答"未覆盖" | 声明无依据后自由回答；跨库查个人记录（创新 6） |
| 会话历史 | 无（单轮） | 有（长程） |

---

## 五、差异化增强能力（4 项创新）

> 这 4 项是本对话模式区别于普通 RAG chatbot 的核心。每项都锚定项目已有的结构化资产，不凭空造。

### 5.1 创新 1：冲突感知对话 —— 不选边，把矛盾摆到台面上

**痛点**：普通 chatbot 召回的卡片平等混合，遇到结论矛盾时要么瞎说一个，要么含糊带过。
**独有资产**：卡片带 `disputed` 标记 + `problem_cluster_id`（同题多解聚类）。mock 数据中李四推 Hystrix、张三推 Sentinel 即现成冲突样例。
**实现**：
- 检索后、生成前，增加**冲突检测**步骤：检查候选卡片中是否存在 `disputed=1`，或多张卡共享同一 `problem_cluster_id` 但 `solution_cluster_id` 不同
- 命中冲突 → 走「冲突呈现」分支，回答结构固定为：
  > 这个问题存在两条相悖经验：
  > - 方案 A：`[c_A]` 主张 X（已验证 2 次，官方文档 L1），适用于…
  > - 方案 B：`[c_B]` 主张 Y（社区经验 L2，未验证），适用于…
  > 两者适用场景不同。你想按哪个方案的思路继续？
- 用户回复"按 A"→ 后续对话锁定 A 的经验簇（solution_cluster_id）往下检索与生成；"对比一下"→ 触发并排对比表
- **不选边**：agent 不自行判定谁对，只把各自的依据、验证情况、来源权威摆出来

### 5.2 创新 2：置信度对话 —— 回答自带可信度标签

**痛点**：普通 chatbot 所有召回内容一视同仁，用户不知道该信哪句。
**独有资产**：卡片带 `confidence`（贝叶斯后验）、`verify_count`、`solved/unsolved`、`authority_level`。
**实现**：
- 参考卡片列表和正文角标都附带可信度：
  - `✅ 已验证(N次)`：verify_count > 0 且 solved 占比高
  - `⚠️ 记录未验证`：verify_count = 0
  - `📜 官方 L1` / `👥 社区 L2` / `💡 个人提炼 L3`：authority_level
  - `⚡ 有冲突`：disputed = 1
- 用户追问"这个靠谱吗"时，agent 调 `get_card_detail` 调出该卡的完整质量画像（置信度演化、验证历史、来源谱系）回答，而不是敷衍
- 低置信卡片在排序中已降权（现有 final_score），对话呈现时再显性标注，双重保险

### 5.3 创新 3：溯源到原始证据 —— 直接展示命中原文，不只是给链接

**痛点**：普通 chatbot 引用到卡片就到头，给个 source_url 让用户自己跳出去翻。
**独有资产**：卡片来自公开爬取，`source_url` + 原始 markdown 存在 `crawler_qa/raw/{source}/*.md`（200+ 文件，已确认）。
**实现**：
- 新增工具 `get_card_source(card_id)`：按卡片的 source_ref → 定位原始 markdown 文件 → 提取命中段落 → 高亮命中句子 → 返回
- 对话中点击引用角标 `[c_xxx]`，**内联展开**该卡片对应的原始问答片段（高亮命中句），而不是跳转外链
- 与经历总结 Agent 的 evidence 链打通：个人侧卡片可溯源到 capture 截图
- **价值**：真正的"可审计对话"，每句话都能追到原始出处，企业合规场景下是硬需求，普通 chatbot 给不了

### 5.4 创新 6：跨库联动对话 —— 公开经验 + 你的个人经历一起答

**痛点**：普通产品要么只查公司库，要么只查个人笔记，不会联动。
**独有资产**：A 类公开卡（shared 库）与 B 类个人碎片/日报（personal 库）同属一个系统，检索层已支持 `library` 参数。
**实现**：
- 每轮检索**并行查两路**：
  - 公开库 shared：公司经验卡片
  - 个人库 personal：当前用户的碎片（`fragment_store`）+ 日报（`daily_report_store`），按 caller_id 自动隔离
- 两路结果合并去重，统一排序
- 回答中区分来源："公司经验推荐 X `[c_xxx]`；另外你在 10-21 的订单服务项目里实际调过 Y（见你的日报 `[frag_xxx]`），两者结合建议…"
- 个人库命中走 `experience_search`（见《经历总结Agent设计方案》），与经历回溯能力复用
- **权限安全**：personal 库只返回 caller_id 本人数据，天然隔离；密级按现有 classification/visibility 裁剪

> 注：创新编号沿用讨论稿（1/2/3/6），创新 4（对话即反馈）、创新 5（对话生产新知识）、创新 7（主动式助手）本次未纳入，待后续评估。

---

## 六、长程对话（已确认决策）

### 会话持久化（长期保存）
- **用户决策**：对话历史长期保存
- 新建 `conversation_store.py`，SQLite 单文件（与 fragments.db 同域，默认 personal 可见性）
- 表结构：
  ```
  conversations:  session_id(PK) / user_id / title / created_at / updated_at / status
  messages:       message_id(PK) / session_id / role(user|assistant) / content
                  / cited_cards(JSON, 本轮引用卡片快照含置信度) / created_at
  ```
- `cited_cards` 存卡片 id + question + 置信度快照（避免卡片后续删除/修改导致历史上下文断裂）

### 多轮指代（query_rewrite）
- 每轮把「会话历史摘要 + 当前 query」喂给 `query_rewrite`，让改写理解"那这个呢""刚才说的"等指代
- 改写后的 query 才进检索，提升多轮召回准确率

### 上下文窗口管理（保留引用卡片 id）
- **用户决策**：早期历史脱水时**保留当时引用的卡片 id**
- 策略：
  - 近 N 轮（默认 6）：保留全文
  - 更早的历史：用 LLM 脱水成摘要（保留关键论断 + 当时引用的 `[card_id]` + 冲突簇锁定状态），原文可按需回源
  - 这样跨轮追问"刚才说的那张熔断卡"能找回 `c_xxx`，再走 `get_card_detail` / `get_card_source` 取详情或原始证据
- 脱水产物存回 messages（role=system_summary 或单独字段），不丢失

### 会话级卡片池（可选增强）
- 维护 session 内已引用过的卡片集合，后续轮次若再命中同卡不重复拉取详情，减少检索开销
- 支持用户显式追问某张卡："展开 c_xxx" → 直接取详情展开；"看原始出处 c_xxx" → 调 `get_card_source` 回源

---

## 七、可配置项

与现有 `search_config` 同体系，新增对话模式旋钮：

| 配置项 | 默认 | 作用 |
|---|---|---|
| `chat_high_threshold` | **0.75** | 强命中阈值，top-1 ≥ 此值走分支 A |
| `chat_low_threshold` | **0.62** | 噪声地板/未命中阈值：候选相似度 < 此值丢弃；无幸存→分支 C；中间→分支 B |
| `chat_context_turns` | 6 | 保留全文的近 N 轮 |
| `chat_max_cards` | 5 | 注入上下文的卡片数 |
| `chat_enable_rewrite` | true | 多轮查询改写开关，与检索流水线改写解耦（见《检索加速与并发改造方案》§四） |
| `chat_enable` | true | 对话模式总开关（查证模式始终可用） |
| `chat_enable_conflict` | true | 创新 1：冲突感知开关 |
| `chat_enable_confidence_label` | true | 创新 2：可信度标签开关 |
| `chat_enable_source_trace` | true | 创新 3：原始证据回源开关 |
| `chat_enable_cross_library` | true | 创新 6：跨库联动开关（关闭则只查公开库） |
| `chat_conflict_min_cards` | 2 | 判定为冲突簇的最少卡片数 |

> **阈值校准说明**：本项目的 bge 融合相关度对无关 query 存在约 **0.6 的硬噪声底**（实测无关 query 顶分恒为 0.6，真实命中 top-1 ≥ 0.73）。若沿用原设计 0.3 的未命中阈值，分支 C（未命中声明）永远不可达。故 `chat_low_threshold` 校准为 0.62 并兼作噪声地板——低于它的候选直接丢弃，丢弃后为空即判分支 C。旋钮名与本节原设计一致，均可通过 `search_config_set` 调整。其余 `chat_*` 旋钮已全部落在 [search_config.py](../mcp_tools/search_config.py) 的 `SearchConfig` 中，与检索配置同表持久化。

---

## 八、落地步骤

| 优先级 | 事项 | 依赖 | 对应创新 | 状态 |
|---|---|---|---|---|
| P0 | 新建 `conversation_store.py`（会话/消息表 + CRUD） | 无 | 长程基础 | ✅ |
| P0 | 新建 `mcp_tools/chat.py`：三分支判定 + 生成 + 引用校验复用 | conversation_store、已有 search/llm_client | 基础 | ✅ |
| P0 | `mcp_server.py` 注册 `knowledge_chat(query, session_id, ...)` | chat.py | 基础 | ✅ |
| P1 | 多轮 query_rewrite 接入历史上文 | P0 完成 | 长程 | ✅ |
| P1 | 上下文脱水（保留 card_id + 冲突簇状态） | P0 完成 | 长程 | ✅ |
| P1 | **冲突检测 + 冲突呈现分支** | P0 完成 | 创新 1 | ✅ |
| P1 | **可信度标签注入参考卡片列表 + 角标** | 卡片字段已有 | 创新 2 | ✅ |
| P2 | **新建 `source_trace.py`：card_id → 原始 markdown 回源 + 高亮** | crawler_qa/raw 已存在 | 创新 3 | ✅ |
| P2 | **跨库并行检索（shared + personal）+ 结果合并** | search library 参数已有；experience_search 已存在 | 创新 6 | ✅ |
| P2 | `get_card_source` 工具注册 + 前端内联展开 | source_trace | 创新 3 | ✅ 工具已注册（前端待接） |
| P2 | 会话级卡片池 + 显式追问卡片 | P1 完成 | 长程增强 | ⬜ 后续 |
| P3 | 前端对话 UI + 来源角标 + 可信度标签 + 冲突并排渲染 | 后端就绪 | 全部 | ⬜ 前端阶段 |

> 查证模式 `knowledge_answer` 全程不改动，回归风险为零。创新能力均可独立开关，关闭后对话模式退化为普通 RAG chat。

---

## 九、风险与边界

1. **幻觉风险**：对话模式允许模型自由回答，未命中时虽声明无依据，但用户可能仍误信为公司经验。缓解：未命中声明固定话术 + 来源区明确显示"无匹配卡片" + 可信度标签让用户自行判断。
2. **冲突误判**：创新 1 依赖 `disputed` 和 `problem_cluster_id` 的准确性，旧数据可能未打标。缓解：冲突检测只对明确打标或聚类关系清晰的触发，不强行推断；阈值可配。
3. **原始回源的覆盖度**：创新 3 依赖 `crawler_qa/raw/` 原始文件存在，部分卡片可能无原始文件（如测试卡、个人提炼卡）。缓解：`get_card_source` 返回 `available=False` 时降级为只展示 source_url，不阻塞。
4. **跨库隐私**：创新 6 查个人库必须严格按 caller_id 隔离，且密级按 classification 裁剪。缓解：复用检索层现有权限逻辑，个人库默认只返本人；对话历史默认 personal 可见性。
5. **历史脱水的信息损失**：摘要可能丢细节。缓解：保留引用 card_id，可回源取原文；脱水阈值可配。
6. **成本**：长程对话每轮都检索（跨库时两路）+ 可能脱水，LLM 调用次数上升。缓解：会话级卡片池缓存、脱水只在超窗口时触发、跨库可配开关。

---

## 十、实现摘要（2026-12-02 落地）

### LangGraph 编排
对话模式以 `StateGraph` 落地（`langgraph 1.2.24`），线性 DAG + `state.branch` 承载分支：

```
START → load_history → route_intent → rewrite → retrieve → detect → generate → validate → persist → END
```

| 节点 | 职责 | 复用/新增 |
|---|---|---|
| `load_history` | 读取会话近 N 轮全文 + 更早历史 LLM 脱水摘要（保留 card_id），载入方案簇锁定态 | conversation_store |
| `route_intent` | 确定性意图路由（knowledge / experience / card_contribution / mixed / clarify）；项目模式直接锁定 `intent=knowledge`，不进入经历聚合 | 新增（experience_review.detect_intent） |
| `rewrite` | 多轮 query 改写（结合历史解决指代），**独立函数，不改检索流水线 rewrite** | llm_client |
| `retrieve` | 公开库卡片检索（`knowledge_search_ex`，关闭内部重复改写）+ 跨库个人碎片（`experience_search`，按 user_id 隔离） | 已有 |
| `detect` | 噪声地板过滤（< low 丢弃）→ 冲突检测（disputed / 同 problem_cluster 多 solution_cluster）→ 定 branch（conflict/A/B/C） | 新增（创新 1） |
| `generate` | 按 branch 切换系统提示；卡片上下文注入可信度标签 | 新增（创新 2） |
| `validate` | 引用校验（复用 search_answer 正则逻辑，剔除幻觉角标）+ 组装 citations/references | 复用 |
| `persist` | 双写 user/assistant 消息，assistant 带 cited_cards 快照 | conversation_store |

### 新增/改动文件

| 文件 | 说明 |
|---|---|
| [conversation_store.py](../conversation_store.py) | 新建。会话/消息/脱水缓存三表，SQLite `conversations.db`，与卡片/碎片库分库隔离 |
| [mcp_tools/chat.py](../mcp_tools/chat.py) | 新建。`ChatState` + 8 节点 LangGraph 图 + 三分支 + 创新 1/2/6 + 对外 `knowledge_chat` |
| [mcp_tools/source_trace.py](../mcp_tools/source_trace.py) | 新建。`get_card_source`：card_id → `crawler_qa/raw/{source_name}/{doc_id}.md` 回源 + 中文 bigram 命中句高亮（创新 3） |
| [mcp_tools/search_config.py](../mcp_tools/search_config.py) | 改动。`SearchConfig` 追加 10 个 `chat_*` 旋钮（同表持久化，老配置自动补默认，零回归） |
| [mcp_tools/search.py](../mcp_tools/search.py) | 改动。`get_card_detail` 追加 `doc_id`；`_format_card` 追加 `solution_cluster_id`（纯追加，向后兼容） |
| [mcp_server.py](../mcp_server.py) | 改动。注册 `knowledge_chat` / `get_card_source` / `chat_lock_solution` / `chat_list_sessions` / `chat_get_messages` |

### 对外工具

- `knowledge_chat(query, session_id=None, user_id="", k=None, store=None, max_classification="L4", project_id="", stream_handler=None, cancel_event=None)` → `{ok, session_id, answer, branch, intent, experience, conflict, citations, references, top_similarity, rewritten_query, degraded, llm_available, project, meta}`
- `get_card_source(card_id, query="")` → `{available, file_path, raw_question, excerpt, highlighted_sentences, ...}`
- `chat_lock_solution(session_id, solution_cluster, problem_cluster)` — 创新 1 的方案锁定
- `chat_list_sessions(user_id)` / `chat_get_messages(session_id)`

### 验证结论

- **分支 A**（强命中）：正确引用 `[c_1b9e2207dc]`，附可信度标签 `⚠️未验证 👥社区L2`。
- **冲突分支**：命中簇 `e87f1c68`（同 problem、异 solution），并排呈现方案 A/B、不选边。
- **分支 C**（未命中）：先声明"未检索到相关历史经验……基于模型通用知识"，再自由作答。
- **跨库**：`user_id=emp_001` 命中个人碎片 `F_emp001_20261019/20/21`，回答中提示"公开经验未覆盖，但在你的个人记录中找到相关内容"并引用碎片。
- **多轮**：同会话第二轮"那它和注册表改法比哪个好"正确理解指代（改写注入历史生效），消息落库完整。
- **回源**：`c_1b9e2207dc` → `crawler_qa/raw/cnblogs_qa/100760.md`，高亮命中句正常；mock/个人提炼卡 `available=False` 优雅降级。
- **零数据污染**：测试全程 `quality_events(scene='web')` 保持 0，`A_emp001_003.confidence` 保持 0.82，卡片数 573/18/0 不变，测试会话全部清理。
- **密级一致性**：`knowledge_chat(max_classification=...)` 支持调用方密级上限，超密级卡不进入检索候选 / 上下文 / 引用；与 `/api/search`、`/api/cards` 统一走 `mcp_tools/visibility.py`（审计修复，此前对话路径绕过密级过滤）。
- **查证模式**：`knowledge_answer` 与 `query_rewrite` 检索流水线均未改动，回归风险为零。

---

## 十一、项目模式（对话限定项目，2026-12-03 补充）

在对话模式内叠加「选项目」能力：用户选定项目后，只围绕该项目的团队项目经验卡回答。查证模式不涉及。

### 11.1 触发与入口
- `knowledge_chat` 新增 `project_id` 参数；`project_id` 为空即原有全库对话行为。
- `POST /api/chat` 与 `POST /api/chat/stream` 请求体 `ChatIn` 新增 `project_id`（可选）。
- `mode=grounded`（仅依据卡片）**不使用** `project_id`，仍走 `knowledge_answer`。
- 前端聊天页控制区新增项目选择器，数据来自 `GET /api/projects?scope=me`（我参与的项目，负责人天然在内），首项为「全部知识库（不限定项目）」。

### 11.2 权限校验
- 项目模式要求携带 `user_id`，且必须是该项目成员：`project_store.is_member`（以 `project_members` 表为准，负责人创建项目时自动登记为 owner）。
- 项目不存在 → `{ok:false, error:"project_not_found"}`；缺 `user_id` 或非成员 → `{ok:false, error:"project_forbidden"}`。
- 项目卡在检索与详情侧同样按成员身份裁剪（见 11.6），非成员不可见。

### 11.3 召回范围
- 项目模式强制 `intent=knowledge`，跳过经历聚合；多轮改写只做指代补全，不改变召回范围。
- 仅召回 `cards.project_id = project_id` 且 `library=team` 的项目经验卡（`store.list_cards_by_project`），**不混入公开卡、个人卡与个人碎片**，关闭跨库联动。
- 排序：主题词命中优先（问题/方案包含主题词），其次按置信度；单项目卡量有限（通常 2~10 张），不走向量检索，单次最多返回 8 张。
- 密级过滤仍统一走 `mcp_tools/visibility.filter_by_classification`。
- 分支判定：有卡 → A，无卡 → C；项目模式不进入冲突分支。

### 11.4 提示词固定三段
选定项目后，系统提示追加：
- 只围绕该项目经验卡回答，不引入其他项目或公开卡片内容；
- 输出固定包含三段小标题：**「开发时需要规避的点」「上线注意事项」「已知坑」**；
- 有卡片依据的条目句末标 `[card_id]`；无依据的条目明确写「项目经验未覆盖」，不得编造。

用户提示注入项目背景：名称 / 负责人 `owner_id` / 域 / 描述。

### 11.5 接口字段
- 请求：`ChatIn.project_id: Optional[str]`。
- 响应：`knowledge_chat` 返回值新增 `project`：`{project_id, name}`；未选项目为 `null`。`meta` 中带 `project_id` / `project_card_count`。
- 前端参考卡对带 `project_id` 的条目显示「项目经验」标签，并展示 `project_id`。

### 11.6 项目经验卡与配套能力
- **卡生成**：`python -m mcp_tools.report_extract --project proj_001 [--project-top N] [--apply]`。从项目碎片按确定性主题规则分组提炼，写 team 库：`library=team`、`visibility=team`、`contributor_id=项目负责人`、`project_id` 必填、`source_type=project_refined`、`source_name="项目经验·项目名"`。
- **幂等键**：`project_id + problem_cluster_id`，其中 `problem_cluster_id = hash(project_id:topic)[:8]`，`topic` 由碎片规则确定性分类，重复执行不产生重复卡。
- **负责人日报**：`report_service` 渲染时追加「## 项目经验（负责人）」段（项目决策 / 需规避·注意 / 关键进展），仅 `owner_id` 命中者渲染，普通成员不出现。
- **成员与项目接口**：表 `project_members(project_id, user_id, role owner|member, joined_at)`；`GET /api/projects?scope=me|owned|all`、`GET/POST /api/projects/{pid}/members`、`DELETE /api/projects/{pid}/members/{uid}`（仅负责人，不能移除负责人）。
- **待处理聚合**：`GET /api/knowledge/todos` 现含「本人贡献的个人卡 + 本人负责项目的 team 卡」，新增分组 `key=project`「我的项目经验卡」；`GET /api/cards/{id}` 返回 `project_id`。
- **检索与详情鉴权**：`/api/search`（标题与全文两种模式）过滤非成员项目卡；`/api/cards/{id}` 与 `/alternatives` 对非成员项目卡返回 404。
- **mock 示例**：`proj_001`（交易系统 v2 高可用改造，负责人 emp_001，成员 emp_002 / emp_004）、`proj_009`（支付链路稳定性治理，负责人 emp_001，成员 emp_002 / emp_003）。

---

## 现状对齐（2026-12-03）

- 对话编排实际为 8 节点：`load_history → route_intent → rewrite → retrieve → detect → generate → validate → persist`。
- 分支除 A / B / C / conflict 外，还含 `experience` / `mixed` / `clarify`（个人经历回顾与贡献卡）。
- 新增项目模式（§十一）：`knowledge_chat.project_id` + 成员校验 + 仅 team 项目卡 + 固定三段提示词；前端项目选择器与「项目经验」标签。
- `knowledge_chat` 对外签名补齐 `store` / `max_classification` / `project_id` / `stream_handler` / `cancel_event`，返回新增 `intent` / `experience` / `project`。

---

*本方案基于已确认的 4 项基础决策（引用角标不强调模型补充 / 未命中声明后自由答 / 脱水保留 card_id / 历史长期保存）+ 本轮纳入的 4 项创新（冲突感知 / 置信度标注 / 原始证据溯源 / 跨库联动）。创新 4/5/7 待后续评估。*
