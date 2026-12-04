# -*- coding: utf-8 -*-
"""对话模式会话持久化层（SQLite 单文件，长期保存，默认 personal 可见性）。

对应《公开经验对话Agent设计方案》§六：
  - conversations：会话元信息（含创新 1 的方案簇锁定状态）
  - messages：每轮消息，assistant 消息带 cited_cards 快照（避免卡片后续删改导致历史断裂）
  - conversation_summaries：脱水缓存（按边界 message_id 失效），长程对话不每轮重复调 LLM 总结

设计原则：
  - 与 fragments.db / knowledge_*.db 分库，不污染既有卡片 / 碎片 / 质量事件数据
  - 连接 check_same_thread=False，图节点线程可读写
  - 所有写操作即时 commit
  - LLM 脱水失败透明降级（返回空摘要，不阻塞主流程）
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

_PKG_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("CONVERSATION_DB_PATH", _PKG_DIR / "conversations.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    locked_problem_cluster TEXT NOT NULL DEFAULT '',
    locked_solution_cluster TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at);

CREATE TABLE IF NOT EXISTS messages (
    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,            -- user | assistant
    content TEXT NOT NULL,
    cited_cards TEXT,              -- JSON：本轮引用卡片/碎片快照（含置信度）
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, created_at);

CREATE TABLE IF NOT EXISTS conversation_summaries (
    session_id TEXT NOT NULL,
    boundary_msg_id INTEGER NOT NULL,   -- 摘要覆盖到的最大 message_id（含）
    summary TEXT NOT NULL,
    cited_refs TEXT NOT NULL DEFAULT '[]',  -- JSON：保留的 card_id / fragment_id 列表
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, boundary_msg_id)
);
"""

# 从历史文本里抽取引用 id（用于脱水时保留锚点）
_REF_RE = re.compile(r"\[([A-Za-z0-9_\-]+)\]")
_CARD_PREFIXES = ("c_", "A_", "frag_", "F_", "DR_")


def _now() -> float:
    return time.time()


class ConversationStore:
    def __init__(self, db_path: str | Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(messages)")}
        if "timings" not in cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN timings TEXT")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ----------------------------------------------------------- sessions
    def create_session(self, user_id: str = "", title: str = "") -> str:
        import uuid
        session_id = "s_" + uuid.uuid4().hex[:12]
        now = _now()
        self.conn.execute(
            "INSERT INTO conversations(session_id, user_id, title, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (session_id, user_id or "", title or "", now, now),
        )
        self.conn.commit()
        return session_id

    def get_session(self, session_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM conversations WHERE session_id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_or_create_session(self, session_id: Optional[str], user_id: str = "",
                              title: str = "") -> dict:
        if session_id:
            sess = self.get_session(session_id)
            if sess:
                return sess
            # 传入的 session_id 已失效（过期或不存在），新建会话而不是沿用非法 ID
        sid = self.create_session(user_id=user_id, title=title)
        return self.get_session(sid)  # type: ignore[return-value]

    def list_sessions(self, user_id: Optional[str] = None, limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM conversations"
        params: list[Any] = []
        if user_id:
            sql += " WHERE user_id=?"
            params.append(user_id)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def touch_session(self, session_id: str, title: str = "") -> None:
        sets = ["updated_at=?"]
        params: list[Any] = [_now()]
        if title:
            sets.append("title=?")
            params.append(title)
        params.append(session_id)
        self.conn.execute(
            f"UPDATE conversations SET {', '.join(sets)} WHERE session_id=?", params
        )
        self.conn.commit()

    def set_lock(self, session_id: str, problem_cluster: str = "",
                 solution_cluster: str = "") -> None:
        """创新 1：用户选定某方案后锁定该簇，后续轮次优先检索同簇。"""
        self.conn.execute(
            "UPDATE conversations SET locked_problem_cluster=?, locked_solution_cluster=?, "
            "updated_at=? WHERE session_id=?",
            (problem_cluster or "", solution_cluster or "", _now(), session_id),
        )
        self.conn.commit()

    def delete_session(self, session_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM conversations WHERE session_id=?", (session_id,))
        self.conn.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
        self.conn.execute("DELETE FROM conversation_summaries WHERE session_id=?", (session_id,))
        self.conn.commit()
        return cur.rowcount > 0

    # ----------------------------------------------------------- messages
    def add_message(self, session_id: str, role: str, content: str,
                    cited_cards: Optional[list[dict]] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO messages(session_id, role, content, cited_cards, created_at) "
            "VALUES (?,?,?,?,?)",
            (session_id, role, content or "",
             json.dumps(cited_cards, ensure_ascii=False) if cited_cards is not None else None,
             _now()),
        )
        self.conn.commit()
        # 首条用户消息自动做会话标题
        if role == "user":
            row = self.conn.execute(
                "SELECT title FROM conversations WHERE session_id=?", (session_id,)
            ).fetchone()
            if row and not row["title"]:
                self.touch_session(session_id, title=(content or "")[:40])
        else:
            self.touch_session(session_id)
        return int(cur.lastrowid)

    def get_messages(self, session_id: str, limit: Optional[int] = None) -> list[dict]:
        sql = "SELECT * FROM messages WHERE session_id=? ORDER BY created_at ASC"
        params: list[Any] = [session_id]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["cited_cards"] = json.loads(d["cited_cards"]) if d["cited_cards"] else None
            except (json.JSONDecodeError, TypeError):
                d["cited_cards"] = None
            try:
                d["timings"] = json.loads(d["timings"]) if d.get("timings") else None
            except (json.JSONDecodeError, TypeError):
                d["timings"] = None
            out.append(d)
        return out

    def set_last_message_timings(self, session_id: str, timings: dict) -> None:
        """把本轮耗时写到最近一条助手消息，切换会话后仍可回看。"""
        row = self.conn.execute(
            "SELECT message_id FROM messages WHERE session_id=? AND role='assistant' "
            "ORDER BY message_id DESC LIMIT 1", (session_id,)).fetchone()
        if not row:
            return
        self.conn.execute(
            "UPDATE messages SET timings=? WHERE message_id=?",
            (json.dumps(timings, ensure_ascii=False), row["message_id"]))
        self.conn.commit()

    # ----------------------------------------------------------- context window
    def get_context(self, session_id: str, turns: int = 6,
                    allow_llm_summary: bool = False) -> dict:
        """取会话上下文：近 N 轮全文 + 更早历史的摘要（保留引用 id）。

        allow_llm_summary=False 时只用确定性摘要，避免每轮问答都多一次模型调用。
        """
        msgs = self.get_messages(session_id)
        sess = self.get_session(session_id) or {}
        window = max(1, int(turns)) * 2  # user+assistant 算一轮
        recent_msgs = msgs[-window:] if len(msgs) > window else msgs
        older_msgs = msgs[:-window] if len(msgs) > window else []

        summary: Optional[str] = None
        if older_msgs:
            summary = self._get_or_make_summary(session_id, older_msgs) \
                if allow_llm_summary else None
            if not summary:
                summary = self._condense(older_msgs)

        return {
            "recent": [{"role": m["role"], "content": m["content"]} for m in recent_msgs],
            "summary": summary,
            "locked_problem_cluster": sess.get("locked_problem_cluster", "") or "",
            "locked_solution_cluster": sess.get("locked_solution_cluster", "") or "",
        }

    def _extract_refs(self, msgs: list[dict]) -> list[str]:
        refs: list[str] = []
        seen: set[str] = set()
        for m in msgs:
            for tok in _REF_RE.findall(m.get("content") or ""):
                if any(tok.startswith(p) for p in _CARD_PREFIXES) and tok not in seen:
                    seen.add(tok)
                    refs.append(tok)
            cc = m.get("cited_cards")
            if isinstance(cc, list):
                for c in cc:
                    cid = c.get("card_id") or c.get("fragment_id") or c.get("id")
                    if cid and cid not in seen:
                        seen.add(cid)
                        refs.append(str(cid))
        return refs

    def _condense(self, msgs: list[dict]) -> str:
        """确定性压缩更早历史：保留最近几条提问，零模型调用。"""
        asks = [str(m.get("content") or "").strip() for m in msgs
                if m.get("role") == "user"]
        asks = [a[:40] for a in asks[-5:] if a]
        return "此前问到过：" + "；".join(asks) if asks else ""

    def _get_or_make_summary(self, session_id: str, older_msgs: list[dict]) -> Optional[str]:
        if not older_msgs:
            return None
        boundary = older_msgs[-1]["message_id"]
        row = self.conn.execute(
            "SELECT summary FROM conversation_summaries WHERE session_id=? AND boundary_msg_id=?",
            (session_id, boundary),
        ).fetchone()
        if row:
            return row["summary"] or None

        refs = self._extract_refs(older_msgs)
        transcript = "\n".join(
            f"[{m['role']}] {m['content']}" for m in older_msgs
        )
        prompt = (
            "请把以下对话历史压缩成一段不超过 200 字的摘要，保留关键论断、"
            "已达成的结论，以及所有出现过的引用锚点 id（形如 [c_xxx] / [frag_xxx]，必须原样保留）。\n"
            f"已知引用锚点：{', '.join(refs) if refs else '无'}\n\n"
            f"历史：\n{transcript[:4000]}"
        )
        try:
            import llm_client
            if not llm_client.is_configured():
                return None
            res = llm_client.call_llm(prompt, system="你是对话摘要助手，只输出摘要文本。",
                                      temperature=0.2, scene="aux")
            summary = str(res.get("data") or "").strip() if res.get("available") else ""
            if summary:
                self.conn.execute(
                    "INSERT OR REPLACE INTO conversation_summaries"
                    "(session_id, boundary_msg_id, summary, cited_refs, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (session_id, boundary, summary,
                     json.dumps(refs, ensure_ascii=False), _now()),
                )
                self.conn.commit()
                return summary
        except Exception:
            pass
        return None


# ----------------------------------------------------------- 模块级单例
_store: Optional[ConversationStore] = None


def get_conversation_store(db_path: str | Path | None = None) -> ConversationStore:
    global _store
    if _store is None or db_path is not None:
        _store = ConversationStore(db_path or DB_PATH)
    return _store
