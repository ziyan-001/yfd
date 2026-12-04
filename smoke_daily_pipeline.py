#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日报生产链路冒烟测试：3 个例子 → L1 种子 → L2(真实 LLM) → L3 汇总。

为什么存在：日报三层（capture-ingest / signal-extraction / daily-report-agent）
各自可独立运行，但缺一个端到端入口，也没人在运行时注入 LLM key。本脚本：
  1. 用隔离库 fragments_smoke.db（设 FRAGMENT_DB_PATH），绝不污染生产 fragments.db；
  2. 直接种 3 条 inbox 碎片（模拟 L1 产出），覆盖 progress / decision+blocker / learning，
     其中一条 >500 字以走 pending_llm_clean 分支；
  3. 调 signal-extraction 的 extract_one（真实 LLM 调用）做 L2 抽取；
  4. 调 daily-report-agent 的 build_graph().invoke 做 L3 汇总；
  5. 断言 + 打印生成的 markdown 日报。

用法：
  python smoke_daily_pipeline.py                 # 默认隔离库，跑完保留供查看
  python smoke_daily_pipeline.py --cleanup       # 跑完删隔离库
  python smoke_daily_pipeline.py --prod          # 直接用生产库 fragments.db（危险，慎用）
  python smoke_daily_pipeline.py --no-l2         # 跳过 L2，只验 L3 降级渲染
  python smoke_daily_pipeline.py --date 2026-12-01
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime

ROOT = r"d:\Personal\yfd\knowledge"
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SKILL_EXTRACT = r"d:\Personal\yfd\.trae\skills\signal-extraction\scripts\extract.py"
SKILL_AGENT = r"d:\Personal\yfd\.trae\skills\daily-report-agent\scripts\agent.py"
SMOKE_DB = os.path.join(ROOT, "fragments_smoke.db")
SMOKE_CAP_PREFIX = "smoke_cap_"
LONG_TEXT_THRESHOLD = 500

# 3 个测试碎片：覆盖不同分桶，第 3 条 >500 字触发 pending_llm_clean
EXAMPLES = [
    (
        "001",
        "progress",
        "完成用户中心接口联调，修复了 token 刷新偶发失效的问题，QA 提测通过，明天准备灰度。",
    ),
    (
        "002",
        "decision_blocker",
        "评审了熔断降级方案，决定用 Sentinel 替换 Hystrix；但灰度环境的限流阈值参数还没和运维对齐，上线暂时卡住。",
    ),
    (
        "003",
        "learning",
        "排查 Flink checkpoint 超时问题：上午监控显示生产环境某作业 checkpoint 连续失败、backpressure 升高。"
        "逐步排查后发现是 state.backend 配成了 filesystem，但指定的目标 hdfs 目录当前账号没有写权限，"
        "导致 state 写入超时进而触发 checkpoint 失败。临时改成 jobmanager 后端后 checkpoint 恢复正常，先稳住线上。"
        "后续需要找运维申请该 hdfs 目录的写权限，再切回 filesystem 以支持更大状态。记录一下：以后遇到 checkpoint 超时，"
        "先看 statebackend 目录权限和磁盘空间，别一上来就调超时参数。另外同步给了组里两位同学，避免重复踩坑。",
    ),
]


def _norm_len(text: str) -> int:
    return len("".join((text or "").split()))


def _load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    # 必须注册进 sys.modules：agent.py 用了 `from __future__ import annotations`，
    # langgraph 内部 get_type_hints 需按 __module__ 找回模块全局命名空间解析 Optional。
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def seed_examples(frag_store, fragment_store_mod, target_date: str, user_id: str) -> list[str]:
    """种 3 条 inbox 碎片（模拟 L1 产出）。返回 fragment_id 列表。"""
    # 幂等：先清掉上一轮冒烟残留
    frag_store.conn.execute(
        f"DELETE FROM fragments WHERE capture_id LIKE '{SMOKE_CAP_PREFIX}%'"
    )
    frag_store.conn.commit()

    base_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(hour=12, minute=0, second=0)
    epoch = base_dt.timestamp()
    captured_at = base_dt.isoformat(timespec="seconds")

    inserted: list[str] = []
    for idx, (_suffix, scenario, text) in enumerate(EXAMPLES):
        cap_id = f"{SMOKE_CAP_PREFIX}{idx + 1:03d}"
        ch = fragment_store_mod.content_hash(text)
        long_text = _norm_len(text) > LONG_TEXT_THRESHOLD
        fid, ok = frag_store.add_fragment(
            capture_id=cap_id,
            user_id=user_id,
            captured_at=captured_at,
            captured_epoch=epoch,
            type="text",
            source="手动输入",
            source_type="manual",
            summary=text,
            raw_content=text,
            content_hash=ch,
            status="inbox",
            clean_status="pending_llm_clean" if long_text else "clean",
            authority_level="L3",
            visibility="personal",
            meta={"__smoke__": True, "scenario": scenario},
        )
        inserted.append(fid)
        print(f"  [seed] {cap_id} scenario={scenario} clean_status="
              f"{'pending_llm_clean' if long_text else 'clean'} -> {fid} inserted={ok}")
    return inserted


def run_l2(frag_store, extract_mod) -> dict:
    """跑真实 L2：list_for_l2 → extract_one（含真实 LLM 调用）。"""
    pending = frag_store.list_for_l2(limit=50)
    print(f"[L2] 待抽取 {len(pending)} 条")
    stats = {"extracted": 0, "degraded": 0}
    for f in pending:
        outcome = extract_mod.extract_one(f, frag_store)
        stats[outcome] = stats.get(outcome, 0) + 1
        fresh = frag_store.get(f["fragment_id"])
        print(f"  [{outcome}] {f['fragment_id']} cap={f.get('capture_id')} "
              f"-> bucket={fresh.get('bucket')!r} topic={fresh.get('topic')!r} "
              f"quality={fresh.get('quality_score')}")
    return stats


def run_l3(agent_mod, target_date: str, user_id: str) -> dict:
    """跑真实 L3：LangGraph DAG 全链路。"""
    app = agent_mod.build_graph()
    return app.invoke({"date": target_date, "user_id": user_id})


def main() -> int:
    ap = argparse.ArgumentParser(description="日报生产链路冒烟测试")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD，默认今日")
    ap.add_argument("--user-id", default="self", help="碎片与日报归属，默认 self（与 capture-ingest 对齐）")
    ap.add_argument("--prod", action="store_true", help="用生产库 fragments.db（默认隔离库）")
    ap.add_argument("--no-l2", action="store_true", help="跳过 L2，只验 L3 降级渲染")
    ap.add_argument("--cleanup", action="store_true", help="跑完删除隔离库")
    args = ap.parse_args()

    target_date = args.date or datetime.now().strftime("%Y-%m-%d")

    # 隔离库：环境变量必须在 import fragment_store/daily_report_store 之前设置
    if not args.prod:
        if os.path.exists(SMOKE_DB):
            os.remove(SMOKE_DB)
        os.environ["FRAGMENT_DB_PATH"] = SMOKE_DB
        print(f"[init] 隔离库：{SMOKE_DB}")
    else:
        print("[init] 警告：使用生产库 fragments.db")

    # import 在这里发生（env 已就绪）；llm_client 的 key.txt 兜底在 import 时触发
    import fragment_store
    import daily_report_store
    import llm_client

    print(f"[init] LLM configured={llm_client.is_configured()} "
          f"model={llm_client._config()['model']}")
    if not llm_client.is_configured():
        print("[init] 警告：LLM 未配置，L2 将全部降级")

    frag_store = fragment_store.get_fragment_store()
    rep_store = daily_report_store.get_daily_report_store()

    # ---- L1 种子 ----
    print(f"\n===== L1 种子（3 例，date={target_date}）=====")
    fids = seed_examples(frag_store, fragment_store, target_date, args.user_id)
    assert len(fids) == 3, f"应种 3 条，实际 {len(fids)}"

    # ---- L2 真实抽取 ----
    print(f"\n===== L2 signal-extraction（真实 LLM）=====")
    if args.no_l2:
        print("[L2] 跳过（--no-l2）")
        l2_stats = {"extracted": 0, "degraded": 0, "skipped": 3}
    else:
        extract_mod = _load_module("sig_extract", SKILL_EXTRACT)
        l2_stats = run_l2(frag_store, extract_mod)
        print(f"[L2] 完成：{json.dumps(l2_stats, ensure_ascii=False)}")

    # ---- L3 汇总 ----
    print(f"\n===== L3 daily-report-agent（LangGraph DAG）=====")
    agent_mod = _load_module("daily_agent", SKILL_AGENT)
    state = run_l3(agent_mod, target_date, args.user_id)
    report_id = state.get("report_id")
    print(f"[L3] report_id={report_id} created={state.get('created')} "
          f"fragments={len(state.get('fragments', []))} "
          f"buckets={{ {', '.join(f'{b}:{len(v)}' for b, v in (state.get('buckets') or {}).items() if v)} }} "
          f"derived={len(state.get('derived_candidates', []))} "
          f"todos={len(state.get('todo_candidates', []))} "
          f"period={state.get('period_type')}")

    # ---- 读回 & 断言 ----
    print("\n===== 断言 =====")
    ok = True

    def fail(msg):
        nonlocal ok
        ok = False
        print("  FAIL:", msg)

    # 1) 3 条碎片都被 L2 抽取（llm_extracted_at 非空、bucket 有值）
    after = frag_store.list_fragments(status="inbox", date_from=target_date, limit=50)
    after = [r for r in after if r.get("date") == target_date]
    if len(after) != 3:
        fail(f"当日 inbox 碎片应为 3，实际 {len(after)}")
    if not args.no_l2:
        extracted = [r for r in after if r.get("llm_extracted_at")]
        if len(extracted) != 3:
            fail(f"L2 应抽取 3 条，实际 {len(extracted)}")
        for r in after:
            if not (r.get("bucket") or "").strip():
                fail(f"{r.get('capture_id')} bucket 为空")
            ev = r.get("evidence") or {}
            if not (isinstance(ev, dict) and ev):
                fail(f"{r.get('capture_id')} evidence 为空")
            if not (r.get("action_items") or r.get("decisions") or r.get("info_for_me") or True):
                pass  # 允许空，只验 evidence

    # 2) 日报已落库，summary 非空且包含分桶段 + evidence 锚
    report = rep_store.get_by_date(args.user_id, target_date)
    if not report:
        fail("daily_reports 无当日记录")
    else:
        summary = report.get("summary") or ""
        if not summary.strip():
            fail("日报 summary 为空")
        if "〔evidence:" not in summary:
            fail("日报中未发现 evidence 锚定（〔evidence: ...〕）")
        # 至少有一个分桶标题
        if not any(f"## {label}" in summary for label in
                   ["进展（Progress）", "决策（Decision）", "阻塞（Blocker）",
                    "收获（Learning）", "其他（Other）"]):
            fail("日报中未发现任何分桶标题")

    # ---- 打印日报正文 ----
    print("\n===== 生成的日报正文 =====")
    if report:
        print(report.get("summary") or "(空)")

    # ---- 打印碎片 L2 结果明细 ----
    print("\n===== 碎片 L2 抽取明细 =====")
    for r in after:
        print(f"- {r.get('capture_id')} ({r.get('fragment_id')}): "
              f"bucket={r.get('bucket')} topic={r.get('topic')!r} "
              f"q={r.get('quality_score')} clean={r.get('clean_status')}")
        print(f"    action_items={r.get('action_items')}")
        print(f"    decisions={r.get('decisions')}")
        print(f"    info_for_me={r.get('info_for_me')}")
        print(f"    evidence={r.get('evidence')}")

    print(f"\n===== 结果：{'ALL_PASS' if ok else 'SOME_FAILED'} =====")
    if not args.prod:
        print(f"隔离库位置：{SMOKE_DB}（{'将被删除' if args.cleanup else '已保留，可用 --cleanup 清理'}）")
        if args.cleanup:
            # 先关 sqlite 连接，否则 Windows 下文件句柄未释放无法删除
            for store in (frag_store, rep_store):
                try:
                    store.conn.close()
                except Exception:
                    pass
            for suffix in ("", "-wal", "-shm", "-journal"):
                p = SMOKE_DB + suffix
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] 清理 {p} 失败：{e}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
