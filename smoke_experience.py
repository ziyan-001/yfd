# -*- coding: utf-8 -*-
"""经历总结 Agent 工具冒烟测试：所有 experience_* 工具在 mock 数据上不崩溃、输出非空。

只读断言，不写库。运行：python smoke_experience.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "mcp_tools"))

from datetime import datetime

import experience_search as es
import experience_tools as et
import experience_summary as esum
import experience_review as erv
import chat as chat_mod

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


print("== P0 检索/时间线 ==")
r = es.experience_search(query="熔断", user_id="emp_001", k=5)
check("experience_search 有结果", len(r["results"]) > 0, f"got {len(r['results'])}")
check("experience_search 含 fragment_id", all("fragment_id" in x for x in r["results"]))
# 项5：BM25 归一化 0~1 + raw_score 保留
_scores = [x["score"] for x in r["results"]]
check("experience_search score 归一化 0~1", all(0 <= s <= 1 for s in _scores), f"{_scores}")
check("experience_search 最高分≈1.0", bool(_scores) and abs(max(_scores) - 1.0) < 1e-6, f"{_scores}")
check("experience_search 含 raw_score", all("raw_score" in x for x in r["results"]))

tl = et.project_timeline("emp_001", "proj_001")
check("project_timeline 非空", tl is not None and len(tl.get("fragments", [])) > 0,
      f"fragments={len(tl.get('fragments',[])) if tl else 0}")

print("== P0 期间报告 ==")
pr = et.period_report_generate("emp_001", "2026-10-19", "2026-10-25")
check("period_report markdown 非空", bool(pr.get("markdown")), "empty markdown")
check("period_report fragments>0", pr.get("fragments", 0) > 0)

print("== P2 成长轨迹 ==")
gt = et.growth_trajectory("emp_001", date_from="2026-10-01", date_to="2026-11-30")
check("growth_trajectory 非空", bool(gt.get("markdown")), "empty")
check("growth_trajectory 有周", gt.get("weeks", 0) > 0, f"weeks={gt.get('weeks')}")

print("== P3 决策回忆 / 两期对比 ==")
dr = et.decision_recall("emp_001")
check("decision_recall 不崩溃", isinstance(dr, dict))
pd_ = et.period_diff("emp_001", "2026-10-19", "2026-10-25", "2026-10-26", "2026-11-01")
check("period_diff 不崩溃", isinstance(pd_, dict))

print("== P1 证据可溯源总结 ==")
eg = esum.evidence_grounded_summary(query="熔断", user_id="emp_001", k=5)
check("evidence_grounded summary 非空", bool(eg.get("summary")), "empty summary")
check("evidence_grounded 有 claims 或 degraded", len(eg.get("claims", [])) > 0 or eg.get("degraded"))
check("evidence_grounded fragment_count>0", eg.get("fragment_count", 0) > 0)

print("== P1 质量感知 / 信任报告 ==")
# 定向传入有 derived_experience 的碎片，稳定测到 A 类卡分层（disputed + verified）
qa = esum.quality_aware_summary(fragment_ids=["F_emp001_20261020", "F_emp001_20261028"])
check("quality_aware 含 quality 字段", "quality" in qa)
_tiers = qa["quality"].get("a_card_tiers", {})
check("quality_aware 含 A 类卡分层键", set(_tiers.keys()) == {"verified", "disputed", "pending", "none"}, f"{_tiers}")
check("quality_aware A 类卡有分层（非全 none）", sum(v for k, v in _tiers.items() if k != "none") > 0, f"{_tiers}")
check("quality_aware feedback_total 为整数", isinstance(qa["quality"].get("feedback_total"), int))
tr = esum.experience_trust_report(user_id="emp_001")
check("trust_report total>0", tr.get("total", 0) > 0, f"total={tr.get('total')}")
check("trust_report markdown 非空", bool(tr.get("markdown")))
check("trust_report 含 A 类卡分层", "a_card_tiers" in tr and "a_card_linked" in tr)

print("== P2 脱敏汇总 ==")
red = esum.summary_with_redaction(query="熔断", user_id="emp_001", k=3)
check("summary_with_redaction 含 redacted", "redacted" in red)
check("redacted 有 masked 字段", "masked" in red["redacted"])
check("redacted 含密级 classification_used", "classification_used" in red["redacted"])

print("== 经历回顾聚合 experience_review ==")
er = erv.experience_review("emp_001", "2026-10-19", "2026-11-06")
check("review stats.fragments>0", er["stats"]["fragments"] > 0, f"{er['stats']}")
check("review stats.reports>0", er["stats"]["reports"] > 0, f"{er['stats']}")
check("review by_bucket 键齐全",
      set(er["stats"]["by_bucket"].keys()) == {"progress", "decision", "blocker", "learning", "other"},
      f"{er['stats']['by_bucket']}")
check("review projects 含 proj_001",
      any(p.get("project_id") == "proj_001" for p in er["projects"]), f"{er['projects']}")
check("review highlights 非空且带 fragment_ids",
      bool(er["highlights"]) and all(h.get("fragment_ids") for h in er["highlights"]), f"{er['highlights']}")
check("review decisions 非空", bool(er["decisions"]), f"{er['decisions']}")
check("review contributed_cards 非空", bool(er["contributed_cards"]), f"{er['contributed_cards']}")
check("review 卡片分层合法",
      all(c["tier"] in {"verified", "pending", "disputed"} for c in er["contributed_cards"]),
      f"{[c['tier'] for c in er['contributed_cards']]}")
check("review degraded=False", er["degraded"] is False)

er_p = erv.experience_review("emp_001", project_id="proj_001")
check("review 项目过滤生效",
      len(er_p["projects"]) == 1 and er_p["projects"][0]["project_id"] == "proj_001",
      f"{er_p['projects']}")

er_empty = erv.experience_review("emp_001", "2020-01-01", "2020-01-02")
check("review 空态 empty=True", er_empty["empty"] is True, f"{er_empty}")
check("review 空态列表为空",
      not er_empty["highlights"] and not er_empty["decisions"] and not er_empty["contributed_cards"])

print("== 时间解析 / 意图识别 ==")
p7 = erv.resolve_period("近7天", now=datetime(2026, 12, 2))
check("resolve 近7天 to=2026-12-02", p7 and p7["date_to"] == "2026-12-02", f"{p7}")
check("resolve 近7天 跨度 7 天", p7 and p7["date_from"] == "2026-11-26", f"{p7}")
plw = erv.resolve_period("上周", now=datetime(2026, 12, 2))
check("resolve 上周 周一~周日",
      plw and plw["date_from"] == "2026-11-23" and plw["date_to"] == "2026-11-29", f"{plw}")

i1 = erv.detect_intent("我这周做了什么", "emp_001")
i2 = erv.detect_intent("上个月在交易系统项目做了什么", "emp_001")
i3 = erv.detect_intent("我贡献了哪些经验卡", "emp_001")
i4 = erv.detect_intent("Sentinel 怎么配置", "emp_001")
i5 = erv.detect_intent("我这周的熔断方案和公开经验有什么差异", "emp_001")
check("intent 我这周做了什么→experience", i1["intent"] == "experience", f"{i1}")
check("intent 项目+时间→experience 且带 project_id",
      i2["intent"] == "experience" and i2["project_id"] == "proj_001", f"{i2}")
check("intent 贡献卡→card_contribution", i3["intent"] == "card_contribution", f"{i3}")
check("intent 纯知识→knowledge", i4["intent"] == "knowledge", f"{i4}")
check("intent 混合→mixed", i5["intent"] == "mixed", f"{i5}")

print("== 对话路由节点 / 降级渲染 ==")
route = chat_mod.node_route_intent({
    "query": "上个月做了什么", "user_id": "emp_001",
    "cfg": {"chat_experience_card_limit": 10}, "meta": {},
})
check("route_intent 命中 experience", route.get("intent") == "experience", f"{route.get('intent')}")
check("route_intent 带结构化经历", (route.get("experience") or {}).get("stats", {}).get("fragments", 0) > 0)
rendered = chat_mod._render_experience(er, "experience")
check("降级渲染含标题与统计", "经历回顾" in rendered and "碎片" in rendered, rendered[:80])

print(f"\n==== 结果: {PASS} PASS / {FAIL} FAIL ====")
sys.exit(1 if FAIL else 0)
