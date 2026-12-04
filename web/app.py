# -*- coding: utf-8 -*-
"""知识库 Web 前端入口（FastAPI）——薄 REST 层，直接 import 复用 mcp_tools 纯函数。

不复用 mcp_server.py：那是 MCP 协议（给 agent 用），前端调用别扭。这里单独起 REST 层，
同进程零 IPC，与《前端方案设计》§二的决策一致。

启动：  python -m uvicorn web.app:app --host 127.0.0.1 --port 8000
（从 knowledge/ 目录起，使 mcp_tools 可被 import）
"""
from __future__ import annotations

import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

_HERE = Path(__file__).resolve().parent  # knowledge/web
_KNOW = _HERE.parent  # knowledge
for p in (str(_KNOW), str(_KNOW / "mcp_tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from web.api import auth as api_auth  # noqa: E402
from web.api import capture_proxy as api_capture  # noqa: E402
from web.api import cards as api_cards  # noqa: E402
from web.api import chat as api_chat  # noqa: E402
from web.api import documents as api_documents  # noqa: E402
from web.api import experience as api_experience  # noqa: E402
from web.api import experts as api_experts  # noqa: E402
from web.api import feedback as api_feedback  # noqa: E402
from web.api import fragments as api_fragments  # noqa: E402
from web.api import gaps as api_gaps  # noqa: E402
from web.api import misc as api_misc  # noqa: E402
from web.api import notifications as api_notifications  # noqa: E402
from web.api import preplace as api_preplace  # noqa: E402
from web.api import projects as api_projects  # noqa: E402
from web.api import review as api_review  # noqa: E402
from web.api import search as api_search  # noqa: E402
from web.api import settings as api_settings  # noqa: E402
from web.api import timeline as api_timeline  # noqa: E402
from web.api import todos as api_todos  # noqa: E402

STATIC_DIR = _HERE / "static"
ASSETS_DIR = _KNOW / "crawler_qa" / "assets"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 预热 embedding（bge-large-zh 首次加载数秒）；失败则标记不可用，
    # 检索流水线会自动退化为 BM25 关键词召回兜底。
    try:
        import embedding

        embedding.get_embedder()
        app.state.embedding_available = True
    except Exception:
        app.state.embedding_available = False
    # 注入已持久化的 LLM 配置（Phase 2 config_store 写入后生效）
    try:
        from web.config_store import apply_to_env  # type: ignore

        apply_to_env()
    except Exception:
        pass
    # 日报定时自动发送飞书（30 秒轮询，设置变更无需重启）
    from web import report_scheduler

    report_scheduler.start()
    # 项目资产包自动触发（事件去抖 / 每晚签名检查 / 每周兜底）
    from web import project_pack_scheduler

    project_pack_scheduler.start()
    # 缺口闭环准实时聚类 + 夜间清理
    from web import gap_scheduler

    gap_scheduler.start()
    # 上下文感知的经验前置：每周摘要
    from web import preplace_scheduler

    preplace_scheduler.start()
    try:
        yield
    finally:
        preplace_scheduler.stop()
        gap_scheduler.stop()
        project_pack_scheduler.stop()
        report_scheduler.stop()


def _probe_capture() -> bool:
    """探测本地 capture MCP 服务是否在线（127.0.0.1:8766）。"""
    try:
        with socket.create_connection(("127.0.0.1", 8766), timeout=0.5):
            return True
    except OSError:
        return False


app = FastAPI(title="知识库 · Web 前端", version="1.1", lifespan=lifespan)


@app.middleware("http")
async def _no_cache_static(request, call_next):
    """本地工具：静态 JS/CSS 禁用缓存，避免迭代后浏览器仍加载旧模块。"""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response

app.include_router(api_auth.router)
app.include_router(api_notifications.router)
app.include_router(api_search.router)
app.include_router(api_cards.router)
app.include_router(api_fragments.router)
app.include_router(api_documents.router)
app.include_router(api_feedback.router)
app.include_router(api_settings.router)
app.include_router(api_review.router)
app.include_router(api_timeline.router)
app.include_router(api_todos.router)
app.include_router(api_capture.router)
app.include_router(api_experience.router)
app.include_router(api_projects.router)
app.include_router(api_gaps.router)
app.include_router(api_preplace.router)
app.include_router(api_experts.router)
app.include_router(api_chat.router)
app.include_router(api_misc.router)


@app.get("/api/health")
def health():
    import llm_client

    return {
        "ok": True,
        "service": "knowledge-web",
        "capabilities": {
            "embedding": getattr(app.state, "embedding_available", None),
            "llm_configured": llm_client.is_configured(),
            "capture": _probe_capture(),
        },
    }


# 静态托管 + 首页（注册在 API 路由之后，避免 /api/* 被静态吞掉）
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))
