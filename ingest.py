# -*- coding: utf-8 -*-
"""knowledge_ingest：知识入库全链路入口（批量 / CLI 包装层）。

单条审核管线的**唯一实现**在 orchestrator.py（LangGraph DAG）：
  normalize → guardrail → admission → (mask) → extract → quality → dedup → cache → persist → seed
本模块只负责：把爬虫 markdown 包成 RawItem、批量调度、打印统计。
保持单一事实源，避免两套逻辑漂移。
"""
from __future__ import annotations

import glob
from pathlib import Path
from typing import Optional

from models import EntryType, RawItem
from orchestrator import review
from storage import KnowledgeStore, get_store


def ingest_to_kb(
    raw_item: RawItem,
    base_dir: str | Path,
    store: Optional[KnowledgeStore] = None,
) -> dict:
    """单条知识入库，返回决策摘要 dict（委托 orchestrator 全链路 DAG）。"""
    final = review(raw_item, base_dir, store=store)
    return final["summary"]


# ----------------------------------------------------------- 批量入库（爬虫数据）
def ingest_markdown_file(path: str | Path, store: Optional[KnowledgeStore] = None) -> dict:
    """把一个爬虫产出的 markdown 文件入库。"""
    raw = Path(path).read_text(encoding="utf-8")
    p = Path(path)
    # raw_id 用「父目录_文件名」而非纯文件名：不同子站存在同名文件（dba/1.md、quant/1.md），
    # 纯 stem 会在 cache / dedup_index / seeds 中互相覆盖，导致重跑时错误命中他人缓存。
    raw_id = f"{p.parent.name}_{p.stem}"
    raw_item = RawItem(
        raw_id=raw_id,
        entry_type=EntryType.AUTO_EXTRACT,
        raw_text=raw,
        source="",
    )
    return ingest_to_kb(raw_item, p.parent, store=store)


def batch_ingest(data_dir: str | Path, store: Optional[KnowledgeStore] = None,
                 pattern: str = "*.md") -> dict:
    """批量入库目录下所有 markdown，返回统计。"""
    store = store or get_store()
    files = sorted(glob.glob(str(Path(data_dir) / pattern)))
    stats = {"total": len(files), "persisted": 0, "merged": 0, "isolate": 0,
             "mask_required": 0, "pending": 0, "coexist": 0, "new": 0, "errors": 0}
    for f in files:
        try:
            s = ingest_markdown_file(f, store=store)
            decision = s.get("decision", "new")
            if s.get("persisted"):
                stats["persisted"] += 1
            stats[decision] = stats.get(decision, 0) + 1
            if s.get("admission") == "isolate":
                stats["isolate"] += 1
            elif s.get("admission") == "mask_required":
                stats["mask_required"] += 1
            if s.get("status") == "pending":
                stats["pending"] += 1
        except Exception as e:
            stats["errors"] += 1
            print(f"  [ERROR] {Path(f).name}: {e}")
    stats["cards_total"] = store.card_count()
    stats["items_indexed"] = store.item_count()
    return stats


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="知识入库（审核 Agent 全链路）")
    parser.add_argument("--file", help="单文件入库")
    parser.add_argument("--dir", help="批量入库目录")
    parser.add_argument("--pattern", default="*.md")
    parser.add_argument("--db", default=None,
                        help="知识库路径；默认 None → 四层库模式（shared/team/personal + meta）")
    parser.add_argument("--trace", action="store_true", help="打印单条审核决策链（--file 时生效）")
    args = parser.parse_args()

    s = get_store(args.db)
    if args.file:
        raw = Path(args.file).read_text(encoding="utf-8")
        item = RawItem(raw_id=Path(args.file).stem, entry_type=EntryType.AUTO_EXTRACT, raw_text=raw)
        final = review(item, Path(args.file).parent, store=s)
        if args.trace:
            print("=== 审核决策链 ===")
            for st in final["trace"]:
                print(f"  [{st.stage:10s}] {st.decision:14s} {st.detail}")
            print("=== 落库摘要 ===")
        print(json.dumps(final["summary"], ensure_ascii=False, indent=2))
    elif args.dir:
        print(f"批量入库: {args.dir} ({args.pattern})")
        stats = batch_ingest(args.dir, store=s, pattern=args.pattern)
        for k, v in stats.items():
            print(f"  {k}: {v}")
    else:
        print("用法: python ingest.py --file <md> [--trace] 或 --dir <dir> [--pattern *.md]")
    s.close()
