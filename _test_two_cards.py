# -*- coding: utf-8 -*-
"""双卡片回归测试（非全量）：
  10208  stackexchange/dba  →  走「新建」路径（先清掉上一轮测试残留）
  468669 aliyun_ask         →  走「合并」路径（已存在 c_dd8edcaf82，不应产生重复行）
跑完自动断言关键字段与决策。可反复重跑。
"""
import os, sys, sqlite3, json

os.environ.setdefault("OPENAI_BASE_URL", "https://aigc.efunds.com.cn/v1")
os.environ.setdefault("OPENAI_MODEL", "deepseek-v4.1-flash")

CARD_10208 = "c_22e1cafc27"
HASH_10208 = "2226dab4b51eea13e9b24dca78c65747"
DOC_10208 = "crawler_qa/raw/stackexchange/dba/10208.md"
DOC_468669 = "crawler_qa/raw/aliyun_ask/468669.md"
FIELDS = ["card_id", "doc_id", "status", "source_type", "contributor_id",
          "contributed_date", "origin_report_id", "assets", "topic", "scene",
          "solution_type", "final_score", "propagate_zone", "disputed"]


def reset_10208():
    # 幂等：按 doc_id 抓出当前所有 10208 卡片（任意 card_id），连同 meta 痕迹一起清掉，
    # 保证重跑时 10208 一定走「新建」而非合并。
    sha = sqlite3.connect("knowledge_shared.db"); sha.row_factory = sqlite3.Row
    ids = [r["card_id"] for r in sha.execute(
        "SELECT card_id FROM cards WHERE doc_id='10208'").fetchall()]
    for i in ids:
        sha.execute("DELETE FROM cards WHERE card_id=?", (i,))
    sha.commit(); sha.close()
    meta = sqlite3.connect("knowledge_meta.db")
    meta.execute("DELETE FROM cache WHERE normalized_hash=?", (HASH_10208,))
    meta.execute("DELETE FROM dedup_index WHERE normalized_hash=?", (HASH_10208,))
    if ids:
        q = ",".join("?" * len(ids))
        meta.execute(f"DELETE FROM card_locations WHERE card_id IN ({q})", ids)
        meta.execute(f"DELETE FROM embeddings WHERE card_id IN ({q})", ids)
    meta.commit(); meta.close()
    print(f"[reset] 清理 10208 旧痕迹 cards={ids} hash={HASH_10208}")


def show_cards(doc_id):
    sha = sqlite3.connect("knowledge_shared.db"); sha.row_factory = sqlite3.Row
    rows = sha.execute(
        f"SELECT {','.join(FIELDS)} FROM cards WHERE doc_id=? ORDER BY created_at",
        (doc_id,)).fetchall()
    sha.close()
    print(f"[cards doc_id={doc_id}] count={len(rows)}")
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        print("   ", json.dumps(d, ensure_ascii=False))
    return len(rows)


def card_row(doc_id):
    sha = sqlite3.connect("knowledge_shared.db"); sha.row_factory = sqlite3.Row
    r = sha.execute(f"SELECT {','.join(FIELDS)} FROM cards WHERE doc_id=? ORDER BY created_at DESC LIMIT 1",
                    (doc_id,)).fetchone()
    sha.close()
    return r


from ingest import ingest_markdown_file

print("\n========== TEST 1 : 10208 新建 ==========")
reset_10208()
print("before:", show_cards("10208"))
s1 = ingest_markdown_file(DOC_10208)
print("[summary 10208]")
print(json.dumps(s1, ensure_ascii=False, indent=2, default=str))
after1 = show_cards("10208")

print("\n========== TEST 2 : 468669 合并 ==========")
print("before:", show_cards("468669"))
s2 = ingest_markdown_file(DOC_468669)
print("[summary 468669]")
print(json.dumps(s2, ensure_ascii=False, indent=2, default=str))
after2 = show_cards("468669")

print("\n========== 断言 ==========")
ok = True


def fail(msg):
    global ok
    ok = False
    print("  FAIL:", msg)


# 10208
if after1 != 1:
    fail(f"10208 跑完应有 1 行，实际 {after1}")
r1 = card_row("10208")
if r1:
    if r1["status"] != "published": fail(f"10208 status={r1['status']!r} 应为 published")
    if r1["source_type"] != "公开导入": fail(f"10208 source_type={r1['source_type']!r}")
    if r1["contributor_id"] != "system": fail(f"10208 contributor_id={r1['contributor_id']!r}")
    if not r1["contributed_date"]: fail("10208 contributed_date 为空")
    elif not r1["contributed_date"].startswith("20"): fail(f"10208 contributed_date 可疑：{r1['contributed_date']!r}")
    if r1["origin_report_id"] != "": fail(f"10208 origin_report_id={r1['origin_report_id']!r} 应为空")
    # 已砍字段：代码不再写入，应为列默认值（topic/scene 空串、final_score 0）
    if r1["topic"]: fail(f"10208 topic 仍被写入={r1['topic']!r}（应不写）")
    if r1["scene"]: fail(f"10208 scene 仍被写入={r1['scene']!r}（应不写）")
    if r1["solution_type"]: fail(f"10208 solution_type 仍被写入={r1['solution_type']!r}（应不写）")
    if r1["final_score"] and r1["final_score"] != 0: fail(f"10208 final_score 仍被写入={r1['final_score']}（应不写，默认0）")
    if s1.get("status") != "published": fail(f"10208 summary.status={s1.get('status')!r} 应为 published")
# 468669
if after2 != 1:
    fail(f"468669 不应产生重复行，实际 {after2} 行")
if s2.get("decision") != "merged":
    fail(f"468669 decision={s2.get('decision')!r} 应为 merged")
if s2.get("persisted"):
    fail("468669 合并时 persisted 应为 False")
if s2.get("reused_card_id") != "c_dd8edcaf82":
    fail(f"468669 reused_card_id={s2.get('reused_card_id')!r} 应为 c_dd8edcaf82")

print("\n结果:", "ALL_PASS" if ok else "SOME_FAILED")
