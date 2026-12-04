# -*- coding: utf-8 -*-
"""检索子系统冒烟测试：3 个例子 × 多断言，只读生产库（不写卡片）。

覆盖：混合召回 ≥ 纯语义、min_score 过滤生效、BM25 relevance 封顶、score_breakdown 可解释、
get_card_detail 完整内容、knowledge_answer 引用合法无幻觉、配置读写回环、旧签名向后兼容、
空 query 降级、改写默认关闭、读模型与 SQLite 路径一致性、精确缓存命中、单飞合并、批量取卡。

用法：
  python smoke_search.py                 # 默认关 LLM 改写，快
  python smoke_search.py --rewrite       # 强制 always 改写（验证改写链路，较慢）
  python smoke_search.py --answer        # 额外跑强约束问答（调 LLM）
退出码 0 = 全部通过。
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

_KNOWLEDGE_DIR = str(Path(__file__).resolve().parent)
if _KNOWLEDGE_DIR not in sys.path:
    sys.path.insert(0, _KNOWLEDGE_DIR)

from storage import get_store  # noqa: E402
from embedding import get_embedder  # noqa: E402
from mcp_tools.search import get_card_detail, knowledge_search, knowledge_search_ex  # noqa: E402
from mcp_tools.search_config import SearchConfig, get_config, set_config  # noqa: E402

EXAMPLES = [
    "token 刷新 接口 灰度",
    "Flink checkpoint 超时",
    "熔断 降级 sentinel",
]

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rewrite", action="store_true", help="开启 query 改写（较慢）")
    ap.add_argument("--answer", action="store_true", help="运行强约束问答测试（调 LLM）")
    ap.add_argument("--k", type=int, default=5)
    args = ap.parse_args()

    store = get_store()
    base_cfg = SearchConfig(search_rewrite_mode="always") if args.rewrite else SearchConfig()
    print(f"embeddings={store.embedding_count()}  rewrite={base_cfg.search_rewrite_mode}  k={args.k}")

    # 预热 bge 模型（一次性加载，不计入单查询耗时）
    emb = get_embedder()
    if emb.is_available:
        emb.embed_query("warmup")

    # ---- 1. 默认混合检索：每条有结果 + breakdown 可解释 ----
    print("\n== 1. 混合检索结果与可解释 breakdown ==")
    all_results = {}
    for q in EXAMPLES:
        t = time.time()
        res, meta = knowledge_search_ex(q, k=args.k, config=base_cfg, store=store, return_meta=True)
        all_results[q] = res
        check(f"{q!r} 返回 ≥1 条", len(res) >= 1, f"(got {len(res)}, sem={meta['semantic_count']} bm25={meta['bm25_count']})")
        if res:
            r = res[0]
            bd = r.get("score_breakdown")
            check(f"{q!r} top1 含 score_breakdown", isinstance(bd, dict))
            check(f"{q!r} top1 breakdown.hit_by 非空", bool(bd and bd.get("hit_by")), str(bd))
            check(f"{q!r} top1 final_score>0", (r.get("final_score") or 0) > 0)
            check(f"{q!r} top1 relevance∈[0,1]", 0 <= (r.get("similarity") or 0) <= 1)
            check(f"{q!r} 耗时<30s", time.time() - t < 30, f"({time.time()-t:.1f}s)")

    # ---- 2. BM25 补召回：混合重排会改变 top-k（这是重排的意义），故断言「BM25 召回了语义漏掉的卡」----
    print("\n== 2. BM25 补召回（语义未命中的卡被混合召回）==")
    sem_cfg = SearchConfig(enable_query_rewrite=False, enable_bm25=False)
    any_new_from_bm25 = False
    for q in EXAMPLES:
        sem_res, sem_meta = knowledge_search_ex(q, k=args.k, config=sem_cfg, store=store, return_meta=True)
        hyb_res = all_results[q]
        sem_ids = {r["card_id"] for r in sem_res}
        hyb_ids = {r["card_id"] for r in hyb_res}
        # 混合数量不应少于纯语义（重排只改顺序，截断同 k）
        check(f"{q!r} 混合数量 ≥ 纯语义", len(hyb_ids) >= len(sem_ids),
              f"hyb={len(hyb_ids)} sem={len(sem_ids)}")
        # 混合中存在 BM25 命中但语义 top-k 未覆盖的卡 → 证明 BM25 补召回生效
        new_cards = [r for r in hyb_res
                     if "bm25" in r["score_breakdown"]["hit_by"] and r["card_id"] not in sem_ids]
        if new_cards:
            any_new_from_bm25 = True
        check(f"{q!r} BM25 路径可用（hit_by 含 bm25 或语义为主）",
              any("bm25" in r["score_breakdown"]["hit_by"] for r in hyb_res) or sem_meta["semantic_count"] > 0)
    check("全部例子合计：BM25 至少召回 1 张语义漏掉的新卡", any_new_from_bm25)

    # ---- 3. min_score 同域过滤生效 ----
    print("\n== 3. min_score 过滤 ==")
    for q in EXAMPLES:
        lo_cfg = SearchConfig(enable_query_rewrite=False, min_score=0.0)
        hi_cfg = SearchConfig(enable_query_rewrite=False, min_score=0.7)
        lo, _ = knowledge_search_ex(q, k=20, config=lo_cfg, store=store, return_meta=True)
        hi, _ = knowledge_search_ex(q, k=20, config=hi_cfg, store=store, return_meta=True)
        check(f"{q!r} min_score=0.7 数量 ≤ min_score=0", len(hi) <= len(lo),
              f"hi={len(hi)} lo={len(lo)}")
        check(f"{q!r} min_score=0.7 结果全部 relevance≥0.7",
              all((r.get("similarity") or 0) >= 0.7 - 1e-6 for r in hi),
              str([r.get("similarity") for r in hi][:3]))

    # ---- 4. BM25 relevance 封顶（语义为主，BM25 不主导）----
    print("\n== 4. BM25 relevance 封顶 ==")
    cap = base_cfg.bm25_relevance_cap
    for q in EXAMPLES:
        violators = []
        for r in all_results[q]:
            bd = r["score_breakdown"]
            if bd["semantic_sim"] == 0.0 and bd["bm25_norm"] > 0:
                if (r.get("similarity") or 0) > cap + 1e-6:
                    violators.append((r["card_id"], r.get("similarity")))
        check(f"{q!r} BM25-only 命中 relevance≤{cap}", not violators, str(violators))

    # ---- 5. get_card_detail 完整内容 ----
    print("\n== 5. get_card_detail 完整内容 ==")
    sample = next((r for rs in all_results.values() for r in rs), None)
    if sample:
        detail = get_card_detail(sample["card_id"], store=store)
        check("detail 非空", detail is not None)
        if detail:
            check("detail 含完整 solution 字段", "solution" in detail and detail["solution"] is not None)
            check("detail 含 confidence", "confidence" in detail)
    else:
        check("有可查卡片", False, "无搜索结果")

    # ---- 6. 配置读写回环（写完重置，不污染生产）----
    print("\n== 6. 配置 get/set 回环 ==")
    before = get_config(store).to_dict()
    updated = set_config({"min_score": 0.123, "fusion_method": "weighted"}, store)
    check("set 后 min_score=0.123", get_config(store).min_score == 0.123)
    check("set 后 fusion=weighted", get_config(store).fusion_method == "weighted")
    # 重置回原值
    set_config({"min_score": before.get("min_score", 0.0),
                "fusion_method": before.get("fusion_method", "rrf")}, store)
    check("重置后恢复原值", get_config(store).min_score == before.get("min_score", 0.0))

    # ---- 7. 旧签名向后兼容 ----
    print("\n== 7. knowledge_search 旧签名向后兼容 ==")
    res = knowledge_search(EXAMPLES[0], k=3, store=store)
    check("旧签名返回 list", isinstance(res, list))
    if res:
        r = res[0]
        for key in ("card_id", "question", "solution", "similarity", "final_score"):
            check(f"旧签名结果含 {key}", key in r)

    # ---- 8. 空 query 降级 ----
    print("\n== 8. 空 query 降级 ==")
    check("空 query 返回 []", knowledge_search("", store=store) == [])
    check("空白 query 返回 []", knowledge_search("   ", store=store) == [])

    # ---- 9. 强约束问答（可选，调 LLM）----
    if args.answer:
        print("\n== 9. knowledge_answer 强约束问答 ==")
        from mcp_tools.search_answer import knowledge_answer
        import llm_client
        if llm_client.is_configured():
            ans = knowledge_answer(EXAMPLES[1], k=4, store=store)
            check("answer 返回 cards≥1", len(ans.get("cards") or []) >= 1)
            valid_ids = {c["card_id"] for c in ans["cards"]}
            cite_ids = {c["card_id"] for c in ans.get("citations") or []}
            check("citations ⊆ 检索到的 cards（无幻觉引用）", cite_ids.issubset(valid_ids),
                  f"extra={cite_ids - valid_ids}")
            check("answer 文本非空或明确未覆盖",
                  bool(ans.get("answer")) and ("未覆盖" in ans["answer"] or len(ans["answer"]) > 5))
            print(f"    grounded={ans.get('grounded')} citations={len(cite_ids)} "
                  f"answer={str(ans.get('answer'))[:80]!r}")
        else:
            print("    (LLM 未配置，跳过问答)")

    # ---- 10. 检索默认不改写（本轮行为变更）----
    print("\n== 10. 改写默认关闭 ==")
    check("默认 search_rewrite_mode=off", SearchConfig().search_rewrite_mode == "off")
    _, rmeta = knowledge_search_ex(EXAMPLES[0], k=3, config=SearchConfig(), store=store,
                                   return_meta=True)
    check("默认检索未触发 LLM 改写", rmeta.get("rewritten") is False, str(rmeta.get("rewrite_reason")))
    check("默认 rewrite_reason=off", rmeta.get("rewrite_reason") == "off")
    check("旧 enable_query_rewrite=True 映射 always",
          SearchConfig(enable_query_rewrite=True).search_rewrite_mode == "always")

    # ---- 11. 读模型 vs SQLite 暴力检索：结果一致 ----
    print("\n== 11. 读模型与暴力检索结果一致 ==")
    import mcp_tools.search as search_mod
    rm_cfg = SearchConfig(enable_read_model=True)
    db_cfg = SearchConfig(enable_read_model=False)
    for q in EXAMPLES:
        a, ma = knowledge_search_ex(q, k=args.k, config=rm_cfg, store=store, return_meta=True)
        b, mb = knowledge_search_ex(q, k=args.k, config=db_cfg, store=store, return_meta=True)
        check(f"{q!r} 读模型已启用", ma.get("read_model") is True)
        ids_a = [r["card_id"] for r in a]
        ids_b = [r["card_id"] for r in b]
        check(f"{q!r} top-k 顺序一致", ids_a == ids_b, f"rm={ids_a[:3]} db={ids_b[:3]}")
        if a and b:
            check(f"{q!r} top1 final_score 一致",
                  abs((a[0].get("final_score") or 0) - (b[0].get("final_score") or 0)) < 1e-6)

    # ---- 12. 精确查询缓存 ----
    print("\n== 12. 精确查询缓存 ==")
    cache_cfg = SearchConfig(enable_query_cache=True, enable_singleflight=False)
    q = EXAMPLES[1]
    _, m1 = knowledge_search_ex(q, k=3, config=cache_cfg, store=store,
                                library="shared", return_meta=True)
    _, m2 = knowledge_search_ex(q, k=3, config=cache_cfg, store=store,
                                library="shared", return_meta=True)
    check("首次未命中缓存", m1.get("cache_hit") is False)
    check("第二次命中缓存", m2.get("cache_hit") is True)
    # personal 范围不进缓存（调用者隔离）
    _, m3 = knowledge_search_ex(q, k=3, config=cache_cfg, store=store,
                                library="personal", return_meta=True)
    _, m4 = knowledge_search_ex(q, k=3, config=cache_cfg, store=store,
                                library="personal", return_meta=True)
    check("personal 范围不缓存", m4.get("cache_hit") is False)
    search_mod.clear_query_cache()

    # ---- 13. 单飞合并 ----
    print("\n== 13. 单飞合并 ==")
    orig_run = search_mod._run_pipeline
    calls = {"n": 0}

    def _slow(*a, **kw):
        calls["n"] += 1
        time.sleep(0.3)
        return orig_run(*a, **kw)

    search_mod._run_pipeline = _slow
    sf_cfg = SearchConfig(enable_query_cache=False, enable_singleflight=True,
                          singleflight_timeout_ms=5000)
    sf_results = []
    barrier = threading.Barrier(3)

    def _worker():
        barrier.wait()
        sf_results.append(knowledge_search_ex(
            EXAMPLES[2], k=3, config=sf_cfg, store=store, library="shared", return_meta=True))

    threads = [threading.Thread(target=_worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    search_mod._run_pipeline = orig_run
    joined = sum(1 for _, m in sf_results if m.get("singleflight_joined"))
    check("并发 3 次仅执行 1 次检索", calls["n"] == 1, f"calls={calls['n']}")
    check("等待者拿到合并结果", joined == 2, f"joined={joined}")
    check("合并结果一致",
          len({tuple(r["card_id"] for r in rs) for rs, _ in sf_results}) == 1)

    # ---- 14. 批量取卡 ----
    print("\n== 14. 批量取卡 ==")
    sample_ids = [r["card_id"] for r in all_results[EXAMPLES[0]]]
    batch = store.get_cards_by_ids(sample_ids, chunk_size=2)
    check("批量取卡覆盖全部 id", set(batch) == set(sample_ids), f"{len(batch)}/{len(sample_ids)}")
    check("缺失 id 自动跳过", store.get_cards_by_ids(["__not_exist__"]) == {})

    print(f"\n==== 结果: PASS={PASS} FAIL={FAIL} ====")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
