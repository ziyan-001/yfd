# 经验知识库（Knowledge Experience Platform）

把个人的日常碎片沉淀为可检索、可复用、可治理的企业经验，并提供问经验对话、日报周报、项目空间与专家网络。

## 项目定位

- 输入：截图、剪贴板、选中文字、飞书消息、手写经验、项目过程记录
- 处理：清洗去重、语义抽取、卡片提炼、置信度与争议管理
- 输出：问经验对话、个人经历回顾、日报周报、项目知识资产包、知识缺口邀请

## 核心能力

| 模块 | 说明 |
| --- | --- |
| 采集 | 本地采集服务接收截图 / 文本，进入个人碎片库 |
| 提炼 | 规则 + 大模型把碎片提炼为经验卡，带证据锚点与置信度 |
| 检索 | 语义向量与 BM25 混合召回，支持本域 / 全域、个人 / 公开 / 项目库隔离 |
| 问经验 | 流式对话，区分强命中、相关性一般、无命中、相悖经验、仅依据卡片 |
| 个人经历 | “本周 / 上个月 / 10 月 21 日我做了什么”按时间与项目聚合回顾 |
| 日报周报 | 碎片汇总成日报草稿，按周按月生成周期报告并推送相关经验 |
| 知识治理 | 过时经验复核邀请、多人重复检索无结果的知识缺口邀请、争议处理 |
| 项目空间 | 项目经验卡、成员与权限申请、知识资产包 |
| 专家网络 | 按主题推荐专家，支持求助与应答 |

## 技术栈

- 后端：Python 3.11、FastAPI、Uvicorn、SQLite（WAL）
- 前端：原生 JavaScript、Hash 路由、无构建步骤
- 检索：sentence-transformers 本地向量（默认 BAAI/bge-large-zh-v1.5）+ BM25
- 生成：OpenAI 兼容网关（配置见下文）

## 目录结构

以下路径均相对本目录（knowledge/）：

```
knowledge/
├── web/                 FastAPI 入口与 REST 接口
│   ├── app.py           应用入口（挂载 API 与静态资源）
│   ├── api/             各业务 REST 路由
│   └── static/          前端页面、组件与样式
├── mcp_tools/           检索、对话、治理等纯函数模块
├── skills/              卡片提炼、评审、脱敏等能力
├── capture/             本地采集服务（:8766）
├── mock_data/           演示数据（员工、项目、经历、日报）
├── models/              本地 embedding 模型目录
├── mock_importer.py     演示数据导入
├── storage.py           卡片三库存储
├── fragment_store.py    碎片存储
├── conversation_store.py 会话与消息
├── notification_store.py 站内消息
├── gap_store.py         知识缺口
└── start.bat            一键启动 Web 与采集服务
```

## 快速开始

1. 安装依赖（无锁定文件，按需安装）：

```bash
pip install fastapi uvicorn pydantic openai pyyaml sentence-transformers torch
```

2. 准备本地 embedding 模型（首次需要下载，之后离线加载）：

```bash
huggingface-cli download BAAI/bge-large-zh-v1.5 \
  --local-dir models/bge-large-zh-v1.5
```

3. 配置大模型网关，二选一：

- 环境变量：`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`
- 本机兜底文件：项目上级目录的 `key.txt`（格式为 `API_KEY = "..."`、`BASE_URL = "..."`、`MODEL = "..."`，不要提交到仓库）

4. 启动（在本目录下执行）：

```bash
# 方式一：Windows 一键启动（Web + 采集服务）
start.bat

# 方式二：只启动 Web
python -m uvicorn web.app:app --host 127.0.0.1 --port 8000
```

5. 访问 http://127.0.0.1:8000 ，用演示账号登录（账号见 `mock_data/employees.yaml`，默认密码 `123456`，可用 `KB_DEFAULT_PASSWORD` 覆盖）。

## 主要接口

| 接口 | 用途 |
| --- | --- |
| `GET /api/health` | 健康检查 |
| `POST /api/chat/stream` | 问经验流式对话（SSE） |
| `GET /api/search` | 经验检索 |
| `GET /api/cards/{card_id}` | 卡片详情、待复核与复核入口 |
| `GET /api/notifications`、`POST /api/notifications/{id}/read` | 站内消息与已读状态 |
| `GET /api/gaps`、`GET /api/gaps/{gap_id}` | 知识缺口与补卡邀请 |
| `GET /api/reports/unreported` | 待生成日报的碎片 |
| `POST /api/reports/generate`、`POST /api/reports/period/generate` | 生成日报、周报月报 |
| `GET /api/projects`、`POST /api/projects` | 项目列表与新建 |
| `POST /api/projects/{id}/access-requests` | 非成员申请项目权限 |
| `GET /api/experts/suggest` | 按主题推荐专家 |

## 数据文件

均在本目录下：

| 文件 | 内容 |
| --- | --- |
| `knowledge_shared.db` | 公开经验卡 |
| `knowledge_personal.db` | 个人经验卡 |
| `knowledge_team.db` | 项目团队经验卡 |
| `knowledge_meta.db` | 质量事件、知识缺口、配置、曝光 |
| `fragments.db` | 个人碎片 |
| `conversations.db` | 会话与消息（含耗时、参考快照） |
| `notifications.db` | 站内消息 |

数据库文件与备份都属于本地运行产物，不要提交到版本库。

## 检索与生成链路

1. 解析意图：经历类问题走经历聚合，知识类走检索
2. 召回：项目模式只取该项目团队卡；否则公开卡 + 本人个人卡 + 本人碎片
3. 判分支：强命中 / 相关性一般 / 无命中 / 相悖经验 / 仅依据卡片
4. 组装上下文：3 张卡片、3 条碎片、最近对话摘要，均有字数上限
5. 流式生成并校验引用，回答里只保留真实存在的引用锚点

## 已知注意点

- embedding 首次加载需要数秒，服务启动时会预热；失败会退化为 BM25 关键词召回
- 大模型网关存在波动，首字延迟主要取决于网关与模型；DeepSeek 直连模型默认开启思考，客户端已对非 reasoner 模型关闭
- 周报月报包含一次同步的结构化归纳，通常需要十几到几十秒，页面上有等待提示
- 会话超过六轮后不再同步调用模型做历史摘要，改用确定性压缩，避免拖慢每轮对话

## 冒烟脚本

本目录下提供多个可重复执行的检查脚本，直接运行即可：

```bash
python smoke_search.py
python smoke_experience.py
python smoke_gap.py
python smoke_project_store.py
```
