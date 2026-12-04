# -*- coding: utf-8 -*-
"""日报提炼冒烟测试（只读，不写库）。

取 3 份不同类型的日报（回测框架选型 / 因子有效性检验 / 仓位管理），
走 report_extract 的单主题提炼，断言：
  - should_extract 为真且未被质检拒绝；
  - key_points 2~6 条，且全部通过 assess_key_points 质检；
  - question / solution 非空，无代码块与 Markdown 噪声。

用法（knowledge 目录）：python smoke_report_extract.py
"""
from __future__ import annotations

import sys

import llm_client
from mcp_tools import report_extract as rx
from mcp_tools.template_extract import assess_key_points

CASES = [
    ("回测框架选型", "DR_emp006_20261021"),
    ("因子有效性检验", "DR_emp006_20261029"),
    ("仓位管理", "DR_emp007_20261029"),
]


def _check(card: dict) -> list[str]:
    problems = []
    if not card.get("question"):
        problems.append("question 为空")
    if not card.get("solution"):
        problems.append("solution 为空")
    if "```" in card.get("solution", ""):
        problems.append("solution 含代码块")
    points = card.get("key_points") or []
    if not (2 <= len(points) <= 6):
        problems.append(f"key_points 数量 {len(points)} 不在 2~6")
    assessed = assess_key_points(points)
    if assessed["defects"]:
        problems.append(f"要点质检未通过: {assessed['defects'][:2]}")
    return problems


def main() -> int:
    print(f"LLM 已配置: {llm_client.is_configured()}｜模型: {llm_client.model_name()}")
    failures = 0
    for label, rid in CASES:
        print("\n" + "-" * 72)
        print(f"[{label}] {rid}")
        reports = rx.load_reports(report_ids=[rid])
        if not reports:
            print("  FAIL: 未找到日报")
            failures += 1
            continue
        report = reports[0]
        topic = rx.classify_topic(report.get("summary") or "")
        domain = rx.employee_domain(report["user_id"])
        result = rx.extract_group(topic, [report], report["user_id"], domain)
        if result["status"] != "ok":
            print(f"  FAIL: status={result['status']} reason={result.get('reason', '')}")
            failures += 1
            continue
        card = result["card"]
        rx._print_card(card)
        problems = _check(card)
        if problems:
            print(f"  FAIL: {'; '.join(problems)}")
            failures += 1
        else:
            print("  PASS")
    print("\n" + "=" * 72)
    if failures:
        print(f"冒烟测试失败：{failures}/{len(CASES)} 个用例不通过")
        return 1
    print(f"冒烟测试通过：{len(CASES)}/{len(CASES)} 个用例全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
