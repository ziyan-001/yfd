# -*- coding: utf-8 -*-
"""要点分层重建：规则重提取 → 质量校验 → LLM 兜底。

分层策略（详见讨论结论）：
  1. 规则层：用新版 extract_key_points 从 solution 重抽要点，过质检器；
  2. 质检层：合格则写回（source=rule），旧要点合格且新抽取不合格时保留旧要点；
  3. LLM 层：仍不合格 / 空要点的卡进入队列，一次只让它产出「要点」，不改正文；
  4. 兜底层：LLM 不可用或产出仍不合格 → 清空要点并标记 pending（前端显示待整理）。

安全约束：
  - 默认 dry-run，只读；--apply 才写库，写前自动备份 knowledge_shared.db；
  - 只改 key_points / key_points_source / key_points_model / key_points_updated_at，
    不动 solution 等正文字段；
  - 可重复执行：同输入得到同结果，已合格的卡不会反复调用 LLM。

用法：
  python -m mcp_tools.key_points_rebuild                 # 只读体检
  python -m mcp_tools.key_points_rebuild --show 10       # 预览前 10 张改写结果
  python -m mcp_tools.key_points_rebuild --apply         # 规则层写回 + 标记 pending
  python -m mcp_tools.key_points_rebuild --apply --llm --llm-limit 80
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from collections import Counter
from typing import Optional

from pydantic import BaseModel, Field

from llm_client import call_llm, is_configured, model_name
from mcp_tools.template_extract import (
    POINT_MAX_COUNT,
    _norm_point,
    assess_key_points,
    extract_key_points,
)
from storage import DB_SHARED, LIBRARY_SHARED, KnowledgeStore

_LLM_SOLUTION_MAX = 4000

_LLM_SYSTEM = (
    "你是知识库编辑，只负责为一条经验提炼「要点」，不改写正文。"
    "要求：只依据原文，不补充原文没有的信息，不编造；"
    "每条要点是简洁的中文陈述句，10~60 字，说明结论、关键配置或注意事项；"
    "不要输出代码、SQL、命令、Markdown、链接或编号前缀；"
    "原文信息不足时少给几条，不要凑数；原文主要是代码时，用中文概括代码的作用与关键配置。"
)

_LLM_PROMPT = (
    "问题：{question}\n\n原文：\n{solution}\n\n"
    "请提炼 3~6 条要点，每条 10~60 字，只陈述原文明确给出的结论、关键配置或注意事项。"
)


class KeyPointsDraft(BaseModel):
    """LLM 输出契约：只允许要点，避免模型顺手改写正文。"""

    key_points: list[str] = Field(default_factory=list, description="3~6 条要点，每条 10~60 字")


def _json_list(raw: str) -> list[str]:
    try:
        data = json.loads(raw or "[]")
        return [str(p) for p in data] if isinstance(data, list) else []
    except Exception:
        return []


def _norm_key(point: str) -> str:
    return re.sub(r"[\s\W_]+", "", _norm_point(point).lower())


def _llm_points(question: str, solution: str) -> tuple[list[str], str]:
    """调用 LLM 只产要点；返回 (合格要点, 失败原因)。"""
    if not is_configured():
        return [], "llm_unconfigured"
    prompt = _LLM_PROMPT.format(question=question or "（未提供）",
                                solution=(solution or "")[:_LLM_SOLUTION_MAX])
    res = call_llm(prompt, response_schema=KeyPointsDraft, system=_LLM_SYSTEM,
                   temperature=0.2, scene="aux")
    if not res.get("available"):
        return [], str(res.get("status") or "llm_failed")
    draft = res.get("data")
    raw = [str(p).strip() for p in getattr(draft, "key_points", []) if str(p).strip()]
    # 去重后最多保留 POINT_MAX_COUNT 条，再统一过质检
    deduped, seen = [], set()
    for p in raw:
        key = _norm_key(p)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(p)
    assessed = assess_key_points(deduped[:POINT_MAX_COUNT])
    if assessed["acceptable"]:
        return assessed["points"], ""
    # 个别条目超长/夹带噪声时，丢弃缺陷条目，保留其余合格条目（至少 2 条才采用）
    if len(assessed["clean_points"]) >= 2:
        return assessed["clean_points"][:POINT_MAX_COUNT], ""
    reasons = ",".join(d["reason"] for d in assessed["defects"][:3]) or "empty"
    return [], f"llm_output_rejected:{reasons}"


def _backup_shared_db() -> Optional[str]:
    if not DB_SHARED.exists():
        return None
    dst = DB_SHARED.with_name(
        f"{DB_SHARED.name}.bak_kp_{time.strftime('%Y%m%d_%H%M%S')}")
    shutil.copy2(DB_SHARED, dst)
    return dst.name


def _load_rows(store: KnowledgeStore, limit: int = 0, cards: Optional[list[str]] = None):
    conn = store._card_conn(LIBRARY_SHARED)  # noqa: SLF001 同包内复用连接
    sql = ("SELECT card_id, question, solution, key_points, key_points_source "
           "FROM cards")
    params: list = []
    if cards:
        sql += " WHERE card_id IN (%s)" % ",".join("?" for _ in cards)
        params.extend(cards)
    sql += " ORDER BY card_id"
    if limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def rebuild(apply: bool = False, use_llm: bool = False, llm_limit: int = 50,
            limit: int = 0, cards: Optional[list[str]] = None, show: int = 5) -> dict:
    store = KnowledgeStore()
    rows = _load_rows(store, limit=limit, cards=cards)

    stats = Counter()
    plans: list[dict] = []
    queued: list[dict] = []
    current_defects = Counter()

    # ---------- 第一层：规则重提取 + 质检 ----------
    for row in rows:
        stats["scanned"] += 1
        cid = row["card_id"]
        old = _json_list(row["key_points"])
        old_assess = assess_key_points(old)
        if old_assess["defects"]:
            stats["old_defective"] += 1
            for d in old_assess["defects"]:
                current_defects[d["reason"]] += 1

        new = extract_key_points(row["solution"] or "", row["question"] or "")
        new_assess = assess_key_points(new)

        # 已由 LLM 精炼且合格的卡：不再用规则抽取覆盖，保证重跑幂等、不降级
        if row["key_points_source"] == "llm" and old_assess["acceptable"]:
            stats["kept_llm"] += 1
            plans.append({"card_id": cid, "question": row["question"], "old": old,
                          "new": old, "source": "llm", "old_source": "llm",
                          "note": "kept_llm"})
            continue

        if new_assess["acceptable"]:
            stats["rule_ok"] += 1
            if new != old:
                stats["rule_changed"] += 1
            plans.append({"card_id": cid, "question": row["question"], "old": old,
                          "new": new, "source": "rule",
                          "old_source": row["key_points_source"] or "",
                          "note": "rule_extract"})
        elif old_assess["acceptable"]:
            # 旧要点本身合格，只是新规则抽不出更好的：保留旧值，避免回退
            stats["kept_old"] += 1
            plans.append({"card_id": cid, "question": row["question"], "old": old,
                          "new": old, "source": row["key_points_source"] or "rule",
                          "old_source": row["key_points_source"] or "",
                          "note": "kept_old"})
        else:
            stats["llm_queue"] += 1
            queued.append({"card_id": cid, "question": row["question"],
                           "old": old, "solution": row["solution"] or "",
                           "old_source": row["key_points_source"] or ""})

    # ---------- 第二层：LLM 兜底（可关闭） ----------
    if use_llm:
        if not is_configured():
            stats["llm_unconfigured"] = 1
        else:
            for item in queued[:max(0, llm_limit)]:
                points, err = _llm_points(item["question"], item["solution"])
                if points:
                    stats["llm_ok"] += 1
                    plans.append({"card_id": item["card_id"], "question": item["question"],
                                  "old": item["old"], "new": points, "source": "llm",
                                  "old_source": item["old_source"],
                                  "note": "llm_refine"})
                else:
                    stats["llm_fail"] += 1
                    stats["pending"] += 1
                    stats[f"llm_fail:{err.split(':')[0]}"] += 1
                    plans.append({"card_id": item["card_id"], "question": item["question"],
                                  "old": item["old"], "new": [], "source": "pending",
                                  "old_source": item["old_source"], "note": err})
            remaining = queued[llm_limit:]
            stats["llm_skipped_by_limit"] = len(remaining)

    # 未跑 LLM 或超限的排队卡：标记 pending（清空坏要点，前端显示待整理）
    handled = {p["card_id"] for p in plans}
    for item in queued:
        if item["card_id"] in handled:
            continue
        plans.append({"card_id": item["card_id"], "question": item["question"],
                      "old": item["old"], "new": [], "source": "pending",
                      "old_source": item["old_source"], "note": "awaiting_llm"})
        stats["pending"] += 1

    # ---------- 预览 ----------
    changed = [p for p in plans if p["new"] != p["old"] or
               (p["source"] == "pending" and p["old"])]
    for p in changed[:max(0, show)]:
        print("-" * 72)
        print(f"{p['card_id']} [{p['source']}] {str(p['question'])[:48]}")
        for x in p["old"][:3]:
            print("  旧:", str(x)[:80])
        for x in p["new"][:6]:
            print("  新:", str(x)[:100])

    # ---------- 写回 ----------
    backup = None
    if apply:
        backup = _backup_shared_db()
        now = time.time()
        for p in plans:
            if p["new"] == p["old"] and p["source"] == p["old_source"]:
                continue  # 内容与来源都未变：跳过，保留原 updated_at
            fields = {
                "key_points": json.dumps(p["new"], ensure_ascii=False),
                "key_points_source": p["source"],
                "key_points_model": model_name() if p["source"] == "llm" else "",
                "key_points_updated_at": now,
            }
            store.update_card_fields(p["card_id"], fields, library=LIBRARY_SHARED)
            stats["written"] += 1

    stats["changed"] = len(changed)
    summary = {
        "mode": "apply" if apply else "dry-run",
        "llm": use_llm,
        "backup": backup,
        "stats": dict(stats),
        "current_defect_reasons": dict(current_defects),
    }
    print("=" * 72)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="公开卡要点分层重建（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="写回数据库（自动备份）")
    ap.add_argument("--llm", action="store_true", help="对规则层失败的卡调用 LLM 兜底")
    ap.add_argument("--llm-limit", type=int, default=50, help="本轮最多调用多少次 LLM")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 张卡（调试用）")
    ap.add_argument("--card", action="append", default=[], help="只处理指定 card_id，可重复")
    ap.add_argument("--show", type=int, default=5, help="预览多少张改写结果")
    args = ap.parse_args()
    rebuild(apply=args.apply, use_llm=args.llm, llm_limit=args.llm_limit,
            limit=args.limit, cards=args.card or None, show=args.show)


if __name__ == "__main__":
    main()
