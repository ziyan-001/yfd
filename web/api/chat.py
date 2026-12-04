# -*- coding: utf-8 -*-
"""对话 REST 端点 + SSE 流式转发。

POST /api/chat                 非流式对话（对话模式 / 仅依据卡片）
POST /api/chat/stream          SSE：stage / delta / branch / citation / done / error
GET  /api/chat/sessions        会话列表
POST /api/chat/sessions        新建会话
GET  /api/chat/sessions/{sid}/messages
DELETE /api/chat/sessions/{sid}
PATCH /api/chat/sessions/{sid} 锁定方案簇

业务逻辑复用 mcp_tools.chat.knowledge_chat（含意图路由与经历聚合），
本层只做身份兜底、会话持久化与 token 流的 SSE 封装。
"""
from __future__ import annotations

import json
import queue
import threading
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from web import deps

router = APIRouter()


# ============================================================= 请求模型
class ChatIn(BaseModel):
    query: str
    session_id: Optional[str] = None
    k: Optional[int] = None
    include_personal: bool = True
    mode: str = "chat"  # chat=对话模式；grounded=仅依据卡片
    project_id: Optional[str] = None  # 选定项目（仅项目成员可用）
    model: Optional[str] = None  # 「问经验」页选择的模型（仅影响回答生成）
    domain_scope: str = "own"  # own=本域 / all=全域
    domain: Optional[str] = None  # all 模式下的显式业务域覆盖


class SessionIn(BaseModel):
    title: str = ""


class LockIn(BaseModel):
    solution_cluster: str = ""
    problem_cluster: str = ""


class RenameIn(BaseModel):
    title: str = ""


# ============================================================= 辅助
def _uid(include_personal: bool, explicit: str = "") -> str:
    if not include_personal:
        return ""
    return (explicit or deps.get_caller_id() or "").strip()


def _domain_for(scope: str, explicit: Optional[str] = None) -> str:
    """问经验检索域：默认按当前用户画像域，全域时返回空串。"""
    return deps.resolve_domain_scope(scope, explicit, deps.get_caller_id())[0]


def _persist(session_id: str, query: str, answer: str,
             refs: Optional[list[dict]] = None) -> None:
    import conversation_store

    store = conversation_store.get_conversation_store()
    try:
        store.add_message(session_id, "user", query)
        store.add_message(session_id, "assistant", answer or "",
                          cited_cards=refs or [])
    except Exception:
        pass


def _card_refs(cards: list[dict]) -> list[dict]:
    return [{
        "kind": "card",
        "card_id": c.get("card_id"),
        "question": c.get("question"),
        "similarity": c.get("similarity"),
        "confidence": c.get("confidence"),
        "authority_level": c.get("authority_level"),
        "disputed": bool(c.get("disputed")),
        "source_url": c.get("source_url"),
        "source_name": c.get("source_name"),
        "project_id": c.get("project_id") or "",
        "confidence_label": "📜公开经验",
    } for c in (cards or []) if c.get("card_id")]


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _record_gap(result: dict, query: str, uid: str) -> None:
    """隐式采集对话未命中/低相关信号（异步，失败不影响回复）。"""
    if not result or not (uid or "").strip():
        return
    refs = result.get("references") or []
    top = result.get("top_similarity")
    session_id = result.get("session_id") or ""

    def _run() -> None:
        try:
            from gap_service import record_query

            record_query(
                "chat", query, uid,
                top_relevance=float(top or 0.0),
                cited_count=len(refs),
                session_id=session_id,
            )
        except Exception:  # noqa: BLE001
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _attach_experts(result: dict, query: str, uid: str, domain: str = "") -> dict:
    """对话未命中（branch=C）时附上专家推荐，隐私过滤在 expert_map 内部完成。"""
    if not result or not result.get("ok"):
        return result
    if result.get("branch") != "C":
        return result
    try:
        import expert_map

        res = expert_map.expert_search(
            query=query, limit=3, domain=domain or None, viewer_id=uid)
        result["experts"] = res.get("experts") or []
    except Exception:  # noqa: BLE001
        result["experts"] = []
    return result


# ============================================================= 非流式对话
@router.post("/api/chat")
def api_chat(body: ChatIn):
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_query"})
    uid = _uid(body.include_personal)
    domain = _domain_for(body.domain_scope, body.domain)

    if body.mode == "grounded":
        import conversation_store
        from mcp_tools.search_answer import knowledge_answer

        sess = conversation_store.get_conversation_store().get_or_create_session(
            body.session_id, user_id=uid)
        sid = sess["session_id"]
        res = knowledge_answer(
            query, k=body.k, store=deps.get_store_dep(),
            max_classification=deps.get_user_max_classification(),
            caller_id=uid, include_personal=body.include_personal, domain=domain)
        answer = res.get("answer") or "（LLM 未配置，以下为检索到的经验卡片）"
        refs = _card_refs(res.get("cards") or [])
        _persist(sid, query, answer, refs)
        result = _attach_experts({
            "ok": True, "session_id": sid, "answer": answer,
            "branch": "grounded", "intent": "knowledge",
            "experience": {}, "conflict": None,
            "citations": res.get("citations") or [], "references": refs,
            "top_similarity": (res.get("meta") or {}).get("top_similarity"),
            "rewritten_query": query,
            "degraded": not bool(res.get("grounded")),
            "llm_available": res.get("answer") is not None,
            "meta": {"mode": "grounded", "domain": domain},
        }, query, uid, domain)
        _record_gap(result, query, uid)
        return result

    from mcp_tools.chat import knowledge_chat

    result = _attach_experts(knowledge_chat(
        query, session_id=body.session_id, user_id=uid, k=body.k,
        store=deps.get_store_dep(),
        max_classification=deps.get_user_max_classification(),
        project_id=body.project_id or "",
        model=body.model or "",
        domain=domain,
    ), query, uid, domain)
    _record_gap(result, query, uid)
    return result


# ============================================================= SSE 流式对话
@router.post("/api/chat/stream")
def api_chat_stream(body: ChatIn):
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_query"})
    uid = _uid(body.include_personal)
    domain = _domain_for(body.domain_scope, body.domain)
    t_start = time.perf_counter()
    first_mark = {"ms": None}

    def _grounded_result(session_id: Optional[str]) -> dict:
        import conversation_store
        from mcp_tools.search_answer import knowledge_answer

        sess = conversation_store.get_conversation_store().get_or_create_session(
            session_id, user_id=uid)
        sid = sess["session_id"]
        res = knowledge_answer(
            query, k=body.k, store=deps.get_store_dep(),
            max_classification=deps.get_user_max_classification(),
            caller_id=uid, include_personal=body.include_personal, domain=domain)
        answer = res.get("answer") or "（LLM 未配置，以下为检索到的经验卡片）"
        refs = _card_refs(res.get("cards") or [])
        _persist(sid, query, answer, refs)
        result = _attach_experts({
            "ok": True, "session_id": sid, "answer": answer,
            "branch": "grounded", "intent": "knowledge",
            "experience": {}, "conflict": None,
            "citations": res.get("citations") or [], "references": refs,
            "degraded": not bool(res.get("grounded")),
            "llm_available": res.get("answer") is not None,
            "meta": {"mode": "grounded", "domain": domain},
        }, query, uid, domain)
        _record_gap(result, query, uid)
        return result

    q: "queue.Queue[tuple[str, object]]" = queue.Queue()
    holder: dict = {}
    cancel = threading.Event()

    def _run() -> None:
        try:
            if body.mode == "grounded":
                holder["result"] = _grounded_result(body.session_id)
            else:
                from mcp_tools.chat import knowledge_chat

                holder["result"] = _attach_experts(knowledge_chat(
                    query, session_id=body.session_id, user_id=uid, k=body.k,
                    store=deps.get_store_dep(),
                    max_classification=deps.get_user_max_classification(),
                    project_id=body.project_id or "",
                    model=body.model or "",
                    domain=domain,
                    stream_handler=lambda text: q.put(("delta", text)),
                    cancel_event=cancel,
                ), query, uid, domain)
        except Exception as exc:  # noqa: BLE001
            holder["error"] = str(exc)
        finally:
            _record_gap(holder.get("result") or {}, query, uid)
            q.put(("__end__", None))

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()

    def _gen():
        try:
            yield _sse("stage", {"stage": "prepare",
                                 "label": "解析意图 → 聚合经历 / 检索经验"})
            generating = False
            while True:
                try:
                    kind, payload = q.get(timeout=0.2)
                except queue.Empty:
                    if not worker.is_alive() and q.empty():
                        break
                    continue
                if kind == "__end__":
                    break
                if kind == "delta" and payload:
                    if first_mark["ms"] is None:
                        first_mark["ms"] = int((time.perf_counter() - t_start) * 1000)
                    if not generating:
                        generating = True
                        yield _sse("stage", {"stage": "generating", "label": "生成回答"})
                    yield _sse("delta", {"text": str(payload)})

            result = holder.get("result") or {}
            if holder.get("error"):
                yield _sse("error", {"message": holder["error"]})
                return
            if result.get("ok") is False:
                yield _sse("error", {"message": result.get("message") or result.get("error")})
                return

            # 非流式路径（grounded / clarify / 降级）整段补发，前端统一按增量渲染
            answer = result.get("answer") or ""
            if not generating and answer:
                if first_mark["ms"] is None:
                    first_mark["ms"] = int((time.perf_counter() - t_start) * 1000)
                yield _sse("stage", {"stage": "generating", "label": "生成回答"})
                yield _sse("delta", {"text": answer})
            yield _sse("stage", {"stage": "validate", "label": "校验引用"})
            if result.get("branch"):
                yield _sse("branch", {
                    "branch": result.get("branch"),
                    "intent": result.get("intent") or "knowledge",
                    "top_similarity": result.get("top_similarity"),
                })
            for c in result.get("citations") or []:
                yield _sse("citation", c)
            result["timings"] = {
                "retrieve_ms": int((result.get("meta") or {}).get("retrieve_ms") or 0),
                "first_token_ms": first_mark["ms"] or 0,
                "total_ms": int((time.perf_counter() - t_start) * 1000),
            }
            if result.get("session_id"):
                try:
                    import conversation_store
                    conversation_store.get_conversation_store().set_last_message_timings(
                        result["session_id"], result["timings"])
                except Exception:  # noqa: BLE001
                    pass
            yield _sse("done", result)
        finally:
            cancel.set()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ============================================================= 模型目录
@router.get("/api/models")
def api_models():
    """「问经验」可选模型（已实测可用）：目录 + 默认模型。"""
    from mcp_tools.model_catalog import list_models

    return {"ok": True, **list_models()}


# ============================================================= 会话管理
@router.get("/api/chat/sessions")
def api_list_sessions(user_id: Optional[str] = Query(None), limit: int = Query(50, ge=1, le=200)):
    import conversation_store

    uid = (user_id if user_id is not None else deps.get_caller_id()) or ""
    items = conversation_store.get_conversation_store().list_sessions(
        user_id=uid or None, limit=limit)
    return {"ok": True, "sessions": items}


@router.post("/api/chat/sessions")
def api_create_session(body: SessionIn):
    import conversation_store

    sid = conversation_store.get_conversation_store().create_session(
        user_id=deps.get_caller_id(), title=body.title)
    return {"ok": True, "session_id": sid}


@router.get("/api/chat/sessions/{session_id}/messages")
def api_session_messages(session_id: str, limit: Optional[int] = Query(None, ge=1, le=1000)):
    import conversation_store

    store = conversation_store.get_conversation_store()
    sess = store.get_session(session_id)
    if not sess:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    caller = (deps.get_caller_id() or "").strip()
    if caller and sess.get("user_id") and sess["user_id"] != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    return {"ok": True, "session_id": session_id,
            "messages": store.get_messages(session_id, limit=limit)}


@router.patch("/api/chat/sessions/{session_id}")
def api_lock_session(session_id: str, body: LockIn):
    from mcp_tools.chat import chat_lock_solution

    res = chat_lock_solution(session_id, solution_cluster=body.solution_cluster,
                             problem_cluster=body.problem_cluster)
    if not res.get("ok"):
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    return res


@router.patch("/api/chat/sessions/{session_id}/rename")
def api_rename_session(session_id: str, body: RenameIn):
    """重命名会话（仅本人会话可改）。"""
    import conversation_store

    store = conversation_store.get_conversation_store()
    sess = store.get_session(session_id)
    if not sess:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    caller = (deps.get_caller_id() or "").strip()
    if caller and sess.get("user_id") and sess["user_id"] != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    title = (body.title or "").strip()[:80]
    if not title:
        raise HTTPException(400, detail={"ok": False, "reason": "empty_title"})
    store.touch_session(session_id, title=title)
    return {"ok": True, "session_id": session_id, "title": title}


@router.delete("/api/chat/sessions/{session_id}")
def api_delete_session(session_id: str):
    """删除会话及其消息（仅本人会话可删）。"""
    import conversation_store

    store = conversation_store.get_conversation_store()
    sess = store.get_session(session_id)
    if not sess:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    caller = (deps.get_caller_id() or "").strip()
    if caller and sess.get("user_id") and sess["user_id"] != caller:
        raise HTTPException(404, detail={"ok": False, "reason": "session_not_found"})
    store.delete_session(session_id)
    return {"ok": True, "session_id": session_id}
