# -*- coding: utf-8 -*-
"""缺口闭环 P0 冒烟测试：采集 → 聚类 → 邀请 → 补卡 → 闭合 → 回链。

运行：python smoke_gap.py
测试会使用独立随机查询签名，结束后清理自身产生的查询流水 / 缺口 / 邀请 /
通知 / 待办 / 测试卡，并把 GapConfig 恢复为运行前的值。
"""
from __future__ import annotations

import json
import sqlite3
import time

import gap_service
import storage
from gap_store import get_gap_store, get_gap_config, set_gap_config
from notification_store import DB_PATH as NOTIFY_DB
from todo_store import DB_PATH as TODO_DB


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _cleanup(meta, signature: str, gap_id: str, card_id: str,
             users: list[str], invitee: str) -> None:
    meta.execute("DELETE FROM query_events WHERE query_signature=?", (signature,))
    if gap_id:
        meta.execute("DELETE FROM gap_invitations WHERE gap_id=?", (gap_id,))
        meta.execute("DELETE FROM knowledge_gaps WHERE gap_id=?", (gap_id,))
    meta.commit()
    if card_id:
        try:
            conn = sqlite3.connect(str(storage.DB_TEAM))
            conn.execute("DELETE FROM cards WHERE card_id=?", (card_id,))
            conn.commit()
            conn.close()
        except Exception:
            pass
        try:
            meta.execute("DELETE FROM card_locations WHERE card_id=?", (card_id,))
            meta.execute("DELETE FROM embeddings WHERE card_id=?", (card_id,))
            meta.commit()
        except Exception:
            pass
    try:
        conn = sqlite3.connect(str(NOTIFY_DB))
        for uid in list(users) + [invitee]:
            conn.execute(
                "DELETE FROM notifications WHERE user_id=? AND type IN "
                "('gap_invite','gap_resolved')", (uid,))
        conn.commit()
        conn.close()
    except Exception:
        pass
    try:
        conn = sqlite3.connect(str(TODO_DB))
        conn.execute("DELETE FROM todos WHERE source='gap' AND source_ref=?", (gap_id,))
        conn.commit()
        conn.close()
    except Exception:
        pass


def main() -> None:
    store = storage.get_store()
    gs = get_gap_store()
    original_cfg = get_gap_config().to_dict()
    set_gap_config({"_profile": "test"})

    stamp = time.strftime("%Y%m%d%H%M%S")
    topic = f"smoke 缺口测试 海豚调度器告警规则 {stamp}"
    askers = [f"smoke_a_{stamp}", f"smoke_b_{stamp}"]
    signature = gap_service.signature_of(topic)

    from project_store import get_project_store

    ps = get_project_store()
    project_id = ""
    invitee = ""
    for p in ps.list_projects(limit=50):
        members = [m["user_id"] for m in ps.list_members(p["project_id"])
                   if m.get("user_id") not in askers]
        if members:
            project_id = p["project_id"]
            invitee = members[0]
            break
    _assert(bool(project_id), "缺少可用项目（需至少 1 名成员）")

    gap_id = ""
    card_id = ""
    try:
        for uid in askers:
            gap_service.record_query("search", topic, uid, top_relevance=0.0,
                                     project_id=project_id)
        summary = gap_service.cluster_and_promote()
        _assert(summary.get("ok"), f"聚类失败: {summary}")

        gap = gs.find_gap(signature, project_id)
        _assert(gap is not None, "未生成缺口")
        gap_id = gap["gap_id"]
        _assert(gap["status"] in ("open", "inviting"), f"缺口状态异常: {gap['status']}")
        _assert(gap["distinct_users"] >= 2, "distinct_users 未累计")

        invs = gs.list_invitations(gap_id)
        _assert(bool(invs), "未生成邀请")
        _assert(any(i["invitee_id"] == invitee for i in invs), "未邀请到项目成员")

        conn = sqlite3.connect(str(NOTIFY_DB))
        row = conn.execute(
            "SELECT COUNT(1) FROM notifications WHERE user_id=? AND type='gap_invite'",
            (invs[0]["invitee_id"],)).fetchone()
        conn.close()
        _assert(int(row[0]) > 0, "未发送 gap_invite 通知")

        conn = sqlite3.connect(str(TODO_DB))
        row = conn.execute(
            "SELECT COUNT(1) FROM todos WHERE source='gap' AND source_ref=?",
            (gap_id,)).fetchone()
        conn.close()
        _assert(int(row[0]) > 0, "未创建补卡待办")

        detail = gap_service.gap_detail(gap_id, invs[0]["invitee_id"])
        _assert(detail is not None and detail["sample_queries"], "缺口详情不可读")

        sample = gap["sample_queries"][0]
        card_id = store.add_card(
            question=sample, solution="smoke 测试方案：按告警规则分组并验证。",
            key_points=["规则分组", "验证阈值"], contributor_id=invs[0]["invitee_id"],
            contributed_date=time.strftime("%Y-%m-%d"), status="published",
            library="team", project_id=project_id, visibility="team",
        )
        card = store.get_card(card_id)
        closed = gap_service.close_gaps_for_card(card)
        _assert(gap_id in closed, "新卡未闭合缺口")
        gap2 = gs.get_gap(gap_id)
        _assert(gap2["status"] == "resolved", f"缺口未 resolved: {gap2['status']}")
        _assert(gap2["resolved_card_id"] == card_id, "resolved_card_id 未回填")

        conn = sqlite3.connect(str(NOTIFY_DB))
        row = conn.execute(
            "SELECT COUNT(1) FROM notifications WHERE user_id=? AND type='gap_resolved'",
            (askers[0],)).fetchone()
        conn.close()
        _assert(int(row[0]) > 0, "提问者未收到 gap_resolved 通知")

        print(json.dumps({
            "result": "PASS", "gap_id": gap_id, "project_id": project_id,
            "invitee": invs[0]["invitee_id"], "card_id": card_id,
            "closed": closed, "summary": summary,
        }, ensure_ascii=False))
    finally:
        meta = get_gap_store()._conn()
        _cleanup(meta, signature, gap_id, card_id, askers, invitee)
        set_gap_config(original_cfg)


if __name__ == "__main__":
    main()
