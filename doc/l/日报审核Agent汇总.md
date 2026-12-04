# 日报审核 Agent 汇总（实现现状 · 脚本文件 · 未实现与隐患 · 修复方案）

> 范围：仅覆盖**审核入库 Agent 链路**（normalize → guardrail → admission → mask → mask_verify → extract → quality → classify → dedup → cache → propagate → llm_residual → card_critic → persist）。
> **不含**消费端（生成式问答 ask / M1 引用校验）与前端可视化——那两块属于另一个范围，不在本文档内。
> 基准设计文档：[审核Agent方案.md](file:///d:/Personal/yfd/knowledge/审核Agent方案.md)
> 数据快照时间：2026-12-01

---

## 一、整体架构

审核 Agent 是一个 **LangGraph DAG**，入口 [orchestrator.py `review()`](file:///d:/Personal/yfd/knowledge/orchestrator.py#L759-L767)，图构建在 [build_graph()](file:///d:/Personal/yfd/knowledge/orchestrator.py#L701-L746)。全链路 16 个节点 + 3 个条件路由边：

```
START → normalize → guardrail → admission ──┬── isolate → isolate_end → END
                                            ├── mask → mask_verify → extract
                                            └── extract（admit 直通）
extract → quality → classify → dedup → cache ──┬── merged → END
                                                └── propagate
propagate ──┬── reject → reject_end → END
            └── llm_residual → card_critic → persist → END
```

每步决策留痕在 `state["trace"]`（`list[TraceStep]`），可回放审计。

---

## 二、已实现功能与对应脚本文件

### 2.1 编排与状态

| 功能 | 脚本文件 | 说明 |
|---|---|---|
| LangGraph DAG 编排 | [orchestrator.py](file:///d:/Personal/yfd/knowledge/orchestrator.py) | 16 节点、3 条件路由；`review()` 入口；`refine_pending_cards()` 批量回填 |
| 状态契约 | [models.py `ReviewState`](file:///d:/Personal/yfd/knowledge/models.py) | TypedDict（total=False）；**所有跨节点字段必须在此声明，否则 LangGraph 静默丢弃** |

### 2.2 链路节点（按执行顺序）

| 节点 | 功能 | 脚本文件 | 关键行 |
|---|---|---|---|
| ① normalize | 归一化为有序块（含 OCR 纯文本投影） | [mcp_tools/normalize.py](file:///d:/Personal/yfd/knowledge/mcp_tools/normalize.py) | orchestrator [n_normalize L108](file:///d:/Personal/yfd/knowledge/orchestrator.py#L108) |
| ② guardrail | 合规硬门扫描：PII / 密钥 / 注入 / 内网 / 高熵 | [mcp_tools/guardrail.py](file:///d:/Personal/yfd/knowledge/mcp_tools/guardrail.py) | [n_guardrail L122](file:///d:/Personal/yfd/knowledge/orchestrator.py#L122) |
| ③ admission | 硬门裁决（纯规则，LLM 无权覆盖） | [mcp_tools/admission.py](file:///d:/Personal/yfd/knowledge/mcp_tools/admission.py) | [n_admission L140](file:///d:/Personal/yfd/knowledge/orchestrator.py#L140) |
| ④ mask | 确定性脱敏：PII 首尾打码 / 密钥 [REDACTED] / 注入 [STRIPPED] | [mcp_tools/rule_mask.py](file:///d:/Personal/yfd/knowledge/mcp_tools/rule_mask.py) | [n_mask L153](file:///d:/Personal/yfd/knowledge/orchestrator.py#L153) |
| ④.5 mask_verify | 脱敏质量双向校验：cosine 判过度 + LLM 判残留不足，降级不阻塞 | [skills/mask_verify.py](file:///d:/Personal/yfd/knowledge/skills/mask_verify.py) | [n_mask_verify L170](file:///d:/Personal/yfd/knowledge/orchestrator.py#L170) |
| ⑤ extract | QA 模板直抽（frontmatter + 问题/答案段），零 LLM | [mcp_tools/template_extract.py](file:///d:/Personal/yfd/knowledge/mcp_tools/template_extract.py) | [n_extract L206](file:///d:/Personal/yfd/knowledge/orchestrator.py#L206) |
| ⑥ quality | 统计质量分：长度/密度/代码占比/列表/完整度/采纳权威加权 | [mcp_tools/quality_features.py](file:///d:/Personal/yfd/knowledge/mcp_tools/quality_features.py) | [n_quality L222](file:///d:/Personal/yfd/knowledge/orchestrator.py#L222) |
| ⑥.5 classify | 自动归类：L0 来源→domain/密级 + L1 关键词→category；L1 模糊时 L2 LLM 精判（无 key 兜底） | [mcp_tools/classify.py](file:///d:/Personal/yfd/knowledge/mcp_tools/classify.py) | [n_classify L240](file:///d:/Personal/yfd/knowledge/orchestrator.py#L240) |
| ⑦ dedup | 两级去重：exact-hash → MinHash-LSH；L3 embedding 近邻兜底抓同题异述 | [mcp_tools/dedup.py](file:///d:/Personal/yfd/knowledge/mcp_tools/dedup.py) | [n_dedup L262](file:///d:/Personal/yfd/knowledge/orchestrator.py#L262) |
| ⑧ cache | 语义缓存：hash_exact 持久化 + embedding_nn 语义召回（sim≥0.82） | [mcp_tools/cache_lookup.py](file:///d:/Personal/yfd/knowledge/mcp_tools/cache_lookup.py) | [n_cache L323](file:///d:/Personal/yfd/knowledge/orchestrator.py#L323) |
| ⑦.5 propagate | TF-IDF+SVD 余弦 KNN + 阻尼标签传播 + 三区路由；MID 主动学习选种 | [mcp_tools/graph_propagate.py](file:///d:/Personal/yfd/knowledge/mcp_tools/graph_propagate.py) | [n_propagate L353](file:///d:/Personal/yfd/knowledge/orchestrator.py#L353) |
| ⑧.5 llm_residual | LLM 残差回填：簇内单次 card_refine，只补空白不覆盖；同簇防重复 | [skills/card_refine.py](file:///d:/Personal/yfd/knowledge/skills/card_refine.py) | [n_llm_residual L408](file:///d:/Personal/yfd/knowledge/orchestrator.py#L408) |
| ⑧.6 card_critic | rubric 批判：低置信残差触发；blocking 缺陷标 disputed，压低排序 | [skills/card_critic.py](file:///d:/Personal/yfd/knowledge/skills/card_critic.py) | [n_card_critic L477](file:///d:/Personal/yfd/knowledge/orchestrator.py#L477) |
| ⑨ persist | 落库：新建/并列 + 登记去重索引 + 打种子 + 写贝叶斯置信 + 写语义向量 | [orchestrator.py n_persist](file:///d:/Personal/yfd/knowledge/orchestrator.py#L538) | — |
| 终局 reject_end | 传播 LOW 区丢弃（不入库、不登记索引，仅留痕） | [orchestrator.py L526](file:///d:/Personal/yfd/knowledge/orchestrator.py#L526) | — |
| 终局 isolate_end | 高危隔离（不入库，登记 dedup_index 备查，零丢失） | [orchestrator.py L661](file:///d:/Personal/yfd/knowledge/orchestrator.py#L661) | — |

### 2.3 置信度与排序

| 功能 | 脚本文件 | 说明 |
|---|---|---|
| 贝叶斯 Beta 置信 | [mcp_tools/confidence.py](file:///d:/Personal/yfd/knowledge/mcp_tools/confidence.py) | `compute_prior_c` 三因子先验 + `beta_posterior` 后验 + `apply_feedback` 用户反馈 |
| 三路排序融合 | 同上 `final_score` | `relevance × confidence × corroboration × dispute_factor`（disputed→0.5） |
| 提炼判定 | [mcp_tools/extractable.py](file:///d:/Personal/yfd/knowledge/mcp_tools/extractable.py) | B→A 可提炼判定，置信门控 <0.5 |

### 2.4 成本感知双阈值校准（§7.4）

| 功能 | 脚本文件 | 说明 |
|---|---|---|
| 期望成本求解 + ROC + 阈值持久化 | [mcp_tools/cost_calibration.py](file:///d:/Personal/yfd/knowledge/mcp_tools/cost_calibration.py) | 网格搜索最小化 `E[cost]`；`resolve_thresholds()` 热路径只读小文件 |
| 接线 graph_propagate | [orchestrator.py n_propagate L368](file:///d:/Personal/yfd/knowledge/orchestrator.py#L368) | 无配置文件回退默认 (0.8, 0.3)，行为不变 |

### 2.5 基础设施

| 功能 | 脚本文件 | 说明 |
|---|---|---|
| 长期存储 | [storage.py](file:///d:/Personal/yfd/knowledge/storage.py) | SQLite 单文件；cards / dedup_index / cache / seeds / card_locations / embeddings 六表；meta 与 shared 分库 |
| 数据模型 | [models.py](file:///d:/Personal/yfd/knowledge/models.py) | 全部 TypedDict / pydantic 契约 |
| Embedding | [embedding.py](file:///d:/Personal/yfd/knowledge/embedding.py) | `BAAI/bge-large-zh-v1.5`，GPU，`local_files_only=True`；`HF_HOME=D:\Personal\yfd\.hf_cache`；`HF_ENDPOINT=https://hf-mirror.com` |
| LLM 客户端 | [llm_client.py](file:///d:/Personal/yfd/knowledge/llm_client.py) | 懒加载单例；key 缺失用占位 key 构造（仅 `is_configured` 判定，不实际调用） |
| MCP 服务 | [mcp_server.py](file:///d:/Personal/yfd/knowledge/mcp_server.py) | 注册 14 个工具（见下） |

### 2.6 MCP 已注册工具（14 个）

`normalize_content` / `guardrail_scan` / `admission_decide` / `rule_mask` / `template_extract` / `quality_features` / `dedup_resolve` / `graph_propagate` / `cache_lookup` / `knowledge_search` / `knowledge_answer` / `get_card_detail` / `search_config_get` / `search_config_set`

> 注：`cost_calibration` 以 CLI 形式提供（`python -m mcp_tools.cost_calibration`），未注册为 MCP 工具；`mask_verify / card_critic / extractable / classify / confidence` 为内部模块，由 orchestrator 直接调用，不单独暴露。后 4 个（`knowledge_answer` / `get_card_detail` / `search_config_get` / `search_config_set`）为检索子系统新增（混合检索 / 强约束问答 / 检索配置），详见《全链路梳理与断点排查》§2.5。

---

## 三、真实数据现状（knowledge_shared.db，2026-12-02）

| 项 | 数值 |
|---|---|
| 卡片总数 | 573（572 张史前数据 + 1 张 LLM 实测卡 `c_22e1cafc27`） |
| admitted（已采纳）※ | 441 |
| pending_llm（待 LLM 补结构，零丢失滞留）※ | 131 |
| cache / dedup_index / embeddings 行数 | 各 573（一致） |
| seeds 来源 | 573 全为 rule（规则种子） |
| disputed | 旧 572 张全为 0（实测卡 =1，critic 正常触发） |
| mask_verified | 旧 572 张全为空 |
| 生产校准配置文件 | **不存在**（`resolve_thresholds()` 回退默认 0.8/0.3，路由未改动） |

※ 上表为 2026-12-02 **迁移前**快照；`admitted`→`published`、`pending_llm`→`pending` 已完成迁移（见《全链路梳理与断点排查》断点 1，✅ 已迁移），当前库不再含 `admitted` / `pending_llm` 状态。

> 说明：旧 572 张卡入库于 `mask_verify / card_critic / disputed` 等校验能力上线前（或 LLM 不可用降级），故这些字段为空/0。2026-12-02 LLM 实测新建卡 `c_22e1cafc27` 已验证：新卡 `decision_chain`（11 步）/ `propagate_zone`（mid）/ `disputed`（1）全部正确写入，证明链路通、旧数据为遗留问题（详见《全链路梳理与断点排查》§2.7）。

---

## 四、尚未实现的功能（审核 Agent 范围内）

| # | 功能 | 状态 | 说明 |
|---|---|---|---|
| F1 | LLM 实际调用 | ✅ 已实测通过 | 2026-12-02 配 key 后用 `deepseek-v4.1-flash` 端到端跑通：`card_refine` / `card_critic` 真实调用成功，新建（10208）与合并（468669）两条主路径均正确落库 / 去重。剩余 131 张 pending_llm 补结构可批量跑 `refine_pending_cards()`。 |
| F2 | 真实黄金集校准 | 🟡 工具就绪、缺标注 | `cost_calibration` CLI 已实现，但当前共享库全为 good（572/572，无负样本），代理集会退化为「全采纳」。需人工标注含正负两类的黄金集 JSON 才能真正校准路由。 |
| F3 | 冷启动内容垃圾区拦截 | ✅ 已修复 | 漏洞 1（admission 加 REJECT 态拦截空/极低质）、漏洞 2（路由口径对齐）均已修复并端到端验证，见 §五 / §六。 |

> 审核 Agent 链路的**功能清单已全部落地**，4 个漏洞已全部修复，LLM 全链路已实测通过（F1）。剩余的是「数据标注（F2，黄金集）」与「状态机迁移 / 字段对齐」（见《全链路梳理与断点排查》）。

---

## 五、已发现的隐患 / 漏洞（4 个，均已修复，修复前证据留档）

### 漏洞 1（高 · 数据污染）：空 / 极低质内容落库为垃圾卡（✅ 已修复）

**证据**（空文本跑 `review()` 的实际落库结果）：
```
decision=new  status=pending_llm  persisted=True
quality=0.0  char_count=0  propagate_zone=mid  conf=0.4
CARD question='' solution='' quality=0.0  posterior_mean=0.4  final_score=0.4
```
一张 `question='' solution=''` 的空卡片被写入库，且 `final_score=0.4`——会混进检索结果污染消费端。纯空白、纯散文（非 QA）同理滞留。

**根因**（三处叠加）：
1. [models.py Admission L112-115](file:///d:/Personal/yfd/knowledge/models.py#L112-L115) 只有 ISOLATE / MASK_REQUIRED / ADMIT，**没有拒绝态**；[admission.py L14-19](file:///d:/Personal/yfd/knowledge/mcp_tools/admission.py#L14-L19) 只看 risk_hits，空文本 0 命中 → 直接放行。
2. [graph_propagate.py L105-106](file:///d:/Personal/yfd/knowledge/mcp_tools/graph_propagate.py#L105-L106)：无相似邻居 / 无种子 / 样本不足的节点**一律判 MID**，`confidence=0.0` 也不进 LOW 丢弃区（注释："冷启动不丢弃"）。
3. [orchestrator.py n_persist L538](file:///d:/Personal/yfd/knowledge/orchestrator.py#L538) 不校验 `draft.question/solution` 非空，照写。

> 设计 §7.3 明确写"低确定垃圾区规则拒绝"，但冷启动低确定内容实际没被拒绝。

### 漏洞 2（中 · 校准失效）：graph_propagate 路由与 cost_calibration 口径不一致（✅ 已修复）

**证据**：[cost_calibration.py L108](file:///d:/Personal/yfd/knowledge/mcp_tools/cost_calibration.py#L108) 假设 `confidence ≤ τ_low → LOW 拒绝`（用于算 `false_reject_rate`），但 graph_propagate 实际只对**有过邻居传播**的节点判 LOW，冷启动无邻居节点永远 MID。

**影响**：成本校准的 `false_reject_rate` 偏乐观，且校准出的 `τ_low` 对冷启动内容**完全无效**（空文本 conf=0.0 也不会被 τ_low 拦截）——校准和实际路由是两套口径。

### 漏洞 3（中 · 健壮性）：`review()` 入口无顶层异常兜底（✅ 已修复）

**证据**：[orchestrator.py review() L759-767](file:///d:/Personal/yfd/knowledge/orchestrator.py#L759-L767) 直接 `get_graph().invoke(...)`，无 try/except。实测 8 类边界输入（空/空白/PII/密钥/散文/注入/重复 id）都没崩，但 `n_normalize / n_extract / n_quality / n_classify / n_cache / n_persist` 都没有节点级 try——任一未来异常会让整条审核向上抛，可能中断批量 ingest。设计 §11 降级模式要求链路不崩。

### 漏洞 4（低 · 一致性）：`n_persist` 多步写入无事务保护（✅ 已修复）

**证据**：[orchestrator.py n_persist L578-638](file:///d:/Personal/yfd/knowledge/orchestrator.py#L578-L638) 依次 `add_card → record_item → seed_set → embedding_set`，无事务包裹。任一中间步骤失败 → 卡片已写但索引/种子/向量缺失，数据不一致且难恢复。

---

## 六、修复实现（已落地，方案留档）

### 方案 1：空 / 极低质内容硬门拦截（修漏洞 1，优先）

**改动点**（小侵入，3 处）：

1. **[models.py](file:///d:/Personal/yfd/knowledge/models.py) Admission 枚举加 `REJECT` 态**：
   ```python
   class Admission(str, Enum):
       ISOLATE = "isolate"
       MASK_REQUIRED = "mask_required"
       ADMIT = "admit"
       REJECT = "reject"        # 新增：空/极低质内容，规则拒绝不入库
   ```

2. **[admission.py](file:///d:/Personal/yfd/knowledge/mcp_tools/admission.py) `admission_decide` 增加内容非空判定**：
   ```python
   def admission_decide(hits, work_text: str = "", min_chars: int = 10) -> Admission:
       if any(h.level == RiskLevel.HIGH for h in hits):
           return Admission.ISOLATE
       if not work_text or len(work_text.strip()) < min_chars:
           return Admission.REJECT
       if any(h.level == RiskLevel.MEDIUM for h in hits):
           return Admission.MASK_REQUIRED
       return Admission.ADMIT
   ```
   （`n_admission` 调用处传 `state["work_text"]`）

3. **[orchestrator.py](file:///d:/Personal/yfd/knowledge/orchestrator.py) 路由**：`route_after_admission` 加 `"reject": "reject_end"` 映射，复用现有终局节点（不入库、只留痕）。`build_graph` 第 723 行的 conditional_edges 字典加 `"reject": "reject_end"`。

4. **兜底**：`n_persist` 开头加 `if not (draft.question or draft.solution):` → 直接返回 `decision=rejected, persisted=False`，双保险。

**验证**：空文本 → trace 显示 admission=reject → 走 reject_end → 不落库；正常 QA 不受影响。

### 方案 2：路由口径对齐（修漏洞 2，需先定设计决策）

**待决策**：冷启动无邻居内容是「下沉 LLM」还是「低确定拒绝」？

- **选项 A（贴合设计 §7.3）**：graph_propagate 对「无邻居且 `confidence ≤ τ_low`」的节点判 LOW（当前 L105-106 改为：`not has_prop and conf <= low → LOW`）。同时 cost_calibration 的 `false_reject` 计算保持 `conf <= τ_low`，口径一致。
- **选项 B（保守）**：维持冷启动 MID，但在 admission 层（方案 1）先把空/极低质内容拦掉，cost_calibration 仅对「有邻居传播」的样本计算（过滤掉冷启动样本），避免偏乐观。

**建议**：先实施方案 1（admission 硬门）解决最严重的数据污染；方案 2 选 A 或 B 由你拍板后再改 graph_propagate + cost_calibration 两处，保持单一事实来源。

### 方案 3：顶层异常兜底（修漏洞 3）

[orchestrator.py review()](file:///d:/Personal/yfd/knowledge/orchestrator.py#L759) 包 try/except：
```python
def review(raw_item, base_dir, store=None):
    try:
        return get_graph().invoke({...})
    except Exception as e:
        logger.exception("review failed raw_id=%s", raw_item.raw_id)
        # 返回带 error 的状态，不向上抛，保证批量 ingest 不中断
        return {
            "raw_item": raw_item, "trace": [],
            "summary": {"raw_id": raw_item.raw_id, "persisted": False,
                        "decision": "error", "error": str(e)},
        }
```
同时给 `n_normalize / n_extract / n_quality / n_classify` 补节点级 try（失败时降级透传，不阻塞），与已有 `n_mask_verify / n_propagate / n_llm_residual / n_card_critic` 的降级契约对齐。

### 方案 4：持久化事务保护（修漏洞 4）

[storage.py](file:///d:/Personal/yfd/knowledge/storage.py) 增加事务上下文（meta 与 shared 两库同事务较复杂，最低限度：`add_card` 所在 shared 连接 + 紧随的 meta 写入用同一逻辑事务，失败回滚）。`n_persist` 四步写入包进 `with store.transaction():`，任一失败整体回滚，避免半写状态。

---

## 七、部署依赖项（配 key 即解锁，非代码缺口）

| 能力 | 解锁条件 | 当前状态 |
|---|---|---|
| 131 张 pending_llm 卡补结构 | 配 `OPENAI_API_KEY` 后跑 `refine_pending_cards()` | 代码就绪，key 已配，可批量跑 |
| 图传播 MID 区 LLM 裁决 | 同上 | 已实测通过 |
| card_critic 实际批判 | 同上 | 已实测通过 |
| 真实路由阈值校准 | 人工黄金集 JSON + `python -m mcp_tools.cost_calibration --samples <file>` | 工具就绪，缺标注 |
| 生产配置生效 | 校准后写 `knowledge/config/cost_calibration.json` | 当前无该文件，默认 0.8/0.3 |

---

## 八、状态速览（审核 Agent 范围内）

| 能力 | 状态 |
|---|---|
| 确定性入库过滤全链路 | ✅ 已实现并端到端验证 |
| 图传播三区路由 | ✅ 已实现并验证（冷启动口径已对齐，漏洞 2 已修） |
| 贝叶斯置信 + 三路排序 | ✅ 已实现 |
| 双阈值期望成本校准 | ✅ 工具已实现（生产未应用，待人工黄金集） |
| 三个 Skill（mask_verify / card_refine / card_critic） | ✅ 已实现（LLM 已实测通过） |
| 语义缓存 + embedding 召回 | ✅ 已实现并端到端验证（sim=0.831 命中） |
| 空/极低质内容拦截 | ✅ 已修复（漏洞 1） |
| 顶层异常兜底 | ✅ 已修复（漏洞 3） |
| 持久化事务 | ✅ 已修复（漏洞 4） |
| 消费端 ask / M1 引用校验 | ⬜ 不在本范围 |
| 前端可视化 | ⬜ 不在本范围 |

---

*本文档由代码事实 + 端到端脚本验证生成，所有文件引用可点击跳转。*
