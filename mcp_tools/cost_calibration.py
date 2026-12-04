# -*- coding: utf-8 -*-
"""cost_calibration：§7.4 双阈值路由的期望成本校准。

对齐《审核Agent方案》§7.4：模糊区边界不采用经验拍值，而在小规模黄金抽检集上
对前置分类器（graph_propagate 传播置信）选取下限 τ_low 与上限 τ_high，通过
最小化期望成本求解：

    E[cost] = c_llm × P(调用 LLM) + c_err × P(误判入库) + c_reject × P(误拒好内容)

  c_reject 默认 0（严格等价设计 §7.4 两项公式）；设为正值可表达「丢弃好内容」
  的代价，避免退化为 τ_low=τ_high（零调用、把不确定样本全拒）。

路由语义（与 graph_propagate 一致）：
  confidence ≥ τ_high → HIGH（采纳，不调 LLM）
  confidence ≤ τ_low  → LOW （拒绝，不调 LLM）
  τ_low < confidence < τ_high → MID（下沉 LLM）

P(调用 LLM)   = |MID| / N
P(误判入库)   = |{i ∈ HIGH : ground_truth = bad}| / N   （坏样本未经 LLM 直采）
P(误拒好内容) = |{i ∈ LOW  : ground_truth = good}| / N  （好样本被直接丢弃）

c_llm 为配额单价，c_err 为错误入库代价，c_reject 为误拒代价；配额价格变化时
重新求解即可调整路由松紧。
求解产物（成本曲线 + ROC 曲线）作为方案评估材料留存。

能力边界：
  - 黄金集 (confidence, is_good) 由调用方提供；未提供时可用 build_golden_samples
    从存量库构建代理集（传播置信 vs 贝叶斯后验，两个独立信号，非退化），
    但代理集不等同人工标注，仅用于演示/冷启动，正式校准应换人工黄金集。
  - 无样本 / 求解失败 → resolve_thresholds 回退硬编码默认 (high=0.8, low=0.3)，
    graph_propagate 行为不变，不阻塞主链路。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import numpy as np
from pydantic import BaseModel, Field

# 与 graph_propagate 硬编码默认保持一致（无校准结果时的回退口径）
DEFAULT_HIGH = 0.8
DEFAULT_LOW = 0.3

_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
_CALIB_FILE = "cost_calibration.json"
_CURVE_FILE = "cost_calibration_curve.json"


# --------------------------------------------------------------------------- #
# 数据契约
# --------------------------------------------------------------------------- #
class CalibrationPoint(BaseModel):
    tau_low: float
    tau_high: float
    cost: float
    call_rate: float
    false_admit_rate: float


class RocPoint(BaseModel):
    threshold: float
    tpr: float
    fpr: float


class CalibrationResult(BaseModel):
    tau_low: float = Field(..., ge=0.0, le=1.0)
    tau_high: float = Field(..., ge=0.0, le=1.0)
    min_cost: float
    call_rate: float             # 最优阈值下的 LLM 调用率
    false_admit_rate: float      # 最优阈值下的误判入库率
    false_reject_rate: float = 0.0   # 最优阈值下的误拒好内容率
    n_samples: int
    n_good: int
    n_bad: int
    c_llm: float
    c_err: float
    c_reject: float = 0.0
    grid: float
    default_cost: float          # 硬编码默认 (0.3, 0.8) 下的成本（对比用）
    default_call_rate: float
    roc_auc: float
    ts: float = Field(default_factory=time.time)


# --------------------------------------------------------------------------- #
# 核心求解
# --------------------------------------------------------------------------- #
def _to_arrays(samples) -> tuple[np.ndarray, np.ndarray]:
    # 样本可能是 (conf, is_good) 或更长元组（带 propagated/is_seed），只取前两列
    conf = np.array([float(s[0]) for s in samples], dtype=float)
    good = np.array([bool(s[1]) for s in samples], dtype=bool)
    return conf, good


def _route_flags(samples) -> tuple[np.ndarray, np.ndarray]:
    """解析样本的 (propagated, is_seed) 标记；缺省 propagated=True / is_seed=False。

    样本可为 (conf, is_good)、(conf, is_good, propagated) 或
    (conf, is_good, propagated, is_seed)。人工黄金集通常只给前两项，
    默认按「已传播、非种子」口径（即阈值规则生效）。
    """
    n = len(samples)
    propagated = np.ones(n, dtype=bool)
    is_seed = np.zeros(n, dtype=bool)
    for i, s in enumerate(samples):
        if len(s) >= 3:
            propagated[i] = bool(s[2])
        if len(s) >= 4:
            is_seed[i] = bool(s[3])
    return propagated, is_seed


def _zones(conf: np.ndarray, propagated: np.ndarray, is_seed: np.ndarray,
           tau_low: float, tau_high: float) -> np.ndarray:
    """与 graph_propagate 完全一致的三区路由（graph_propagate.py L101-112）：

      is_seed                 → HIGH（恒采纳，不受阈值影响）
      not propagated（冷启动）→ MID（下沉 LLM，不丢弃）
      propagated & conf≥high  → HIGH
      propagated & conf≤low   → LOW（拒绝）
      其余                    → MID
    """
    zone = np.full(conf.shape, "mid", dtype=object)
    zone[is_seed] = "high"
    mask = propagated & (~is_seed)
    zone[mask & (conf >= tau_high)] = "high"
    zone[mask & (conf <= tau_low)] = "low"
    return zone


def expected_cost(samples, tau_low: float, tau_high: float,
                  c_llm: float, c_err: float, c_reject: float = 0.0) -> dict:
    """单点期望成本。返回 cost / call_rate / false_admit_rate / false_reject_rate / n。"""
    conf, good = _to_arrays(samples)
    n = conf.size
    if n == 0:
        return {"cost": 0.0, "call_rate": 0.0, "false_admit_rate": 0.0,
                "false_reject_rate": 0.0, "n": 0}
    propagated, is_seed = _route_flags(samples)
    zone = _zones(conf, propagated, is_seed, tau_low, tau_high)
    call = zone == "mid"
    false_admit = (zone == "high") & (~good)
    false_reject = (zone == "low") & good
    call_rate = float(call.mean())
    false_admit_rate = float(false_admit.mean())
    false_reject_rate = float(false_reject.mean())
    cost = c_llm * call_rate + c_err * false_admit_rate + c_reject * false_reject_rate
    return {"cost": cost, "call_rate": call_rate,
            "false_admit_rate": false_admit_rate,
            "false_reject_rate": false_reject_rate, "n": int(n)}


def calibrate_thresholds(samples, c_llm: float, c_err: float,
                         grid: float = 0.01, c_reject: float = 0.0) -> CalibrationResult:
    """网格搜索最小化 E[cost] 的 (τ_low, τ_high)。

    同成本平手时优先 LLM 调用率更低的阈值（配额优先）。
    """
    conf, good = _to_arrays(samples)
    n = conf.size
    n_good = int(good.sum())
    n_bad = n - n_good

    propagated, is_seed = _route_flags(samples)
    thresholds = np.round(np.linspace(0.0, 1.0, int(round(1.0 / grid)) + 1), 10)

    best = None  # (cost, call_rate, tl, th)
    for tl in thresholds:
        for th in thresholds:
            if th < tl:
                continue
            zone = _zones(conf, propagated, is_seed, tl, th)
            call = zone == "mid"
            false_admit = (zone == "high") & (~good)
            false_reject = (zone == "low") & good
            call_rate = float(call.mean())
            false_admit_rate = float(false_admit.mean())
            false_reject_rate = float(false_reject.mean())
            cost = (c_llm * call_rate + c_err * false_admit_rate
                    + c_reject * false_reject_rate)
            key = (cost, call_rate)
            if best is None or key < (best[0], best[1]):
                best = (cost, call_rate, float(tl), float(th))

    if best is None:
        best = (0.0, 0.0, DEFAULT_LOW, DEFAULT_HIGH)
    min_cost, call_rate, tl, th = best

    dflt = expected_cost(samples, DEFAULT_LOW, DEFAULT_HIGH, c_llm, c_err, c_reject)
    roc = roc_curve(samples, grid=grid)
    # 最优阈值下的误判/误拒率（按实际路由口径，与 graph_propagate 完全一致）
    opt_zone = _zones(conf, propagated, is_seed, tl, th) if n else np.array([])
    return CalibrationResult(
        tau_low=tl, tau_high=th, min_cost=min_cost,
        call_rate=call_rate,
        false_admit_rate=float(((opt_zone == "high") & (~good)).mean()) if n else 0.0,
        false_reject_rate=float(((opt_zone == "low") & good).mean()) if n else 0.0,
        n_samples=int(n), n_good=n_good, n_bad=n_bad,
        c_llm=c_llm, c_err=c_err, c_reject=c_reject, grid=grid,
        default_cost=dflt["cost"], default_call_rate=dflt["call_rate"],
        roc_auc=roc_auc(roc),
    )


def roc_curve(samples, grid: float = 0.01) -> list[RocPoint]:
    """二元分类 ROC：以 confidence ≥ t 为采纳，扫 t ∈ [0,1]。"""
    conf, good = _to_arrays(samples)
    n_good = int(good.sum())
    n_bad = int((~good).sum())
    ts = np.round(np.linspace(0.0, 1.0, int(round(1.0 / grid)) + 1), 10)
    pts: list[RocPoint] = []
    for t in ts:
        pred_pos = conf >= t
        tp = int((pred_pos & good).sum())
        fp = int((pred_pos & ~good).sum())
        pts.append(RocPoint(
            threshold=float(t),
            tpr=tp / n_good if n_good else 0.0,
            fpr=fp / n_bad if n_bad else 0.0,
        ))
    return pts


def roc_auc(roc: list[RocPoint]) -> float:
    """梯形法 ROC AUC。"""
    if len(roc) < 2:
        return 0.0
    auc = 0.0
    for i in range(1, len(roc)):
        dx = abs(roc[i].fpr - roc[i - 1].fpr)
        auc += dx * (roc[i].tpr + roc[i - 1].tpr) / 2.0
    return float(auc)


# --------------------------------------------------------------------------- #
# 持久化与解析（resolve_thresholds 只读小文件，不加载曲线，保证按次审核轻量）
# --------------------------------------------------------------------------- #
def _calib_path() -> Path:
    return _CONFIG_DIR / _CALIB_FILE


def _curve_path() -> Path:
    return _CONFIG_DIR / _CURVE_FILE


def save_calibration(result: CalibrationResult, samples,
                     grid: float = 0.01, out_dir: Optional[Path] = None) -> Path:
    """写入校准结果：小文件（阈值，供 graph_propagate 读取）+ 曲线材料文件。"""
    out = Path(out_dir) if out_dir else _CONFIG_DIR
    out.mkdir(parents=True, exist_ok=True)
    (out / _CALIB_FILE).write_text(
        json.dumps(result.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8")
    # 曲线材料：全量成本网格 + ROC（评估留存，不参与热路径读取）
    conf, good = _to_arrays(samples)
    propagated, is_seed = _route_flags(samples)
    thresholds = np.round(np.linspace(0.0, 1.0, int(round(1.0 / grid)) + 1), 10)
    cost_grid = []
    for tl in thresholds:
        for th in thresholds:
            if th < tl:
                continue
            zone = _zones(conf, propagated, is_seed, tl, th)
            cost_grid.append([round(float(tl), 4), round(float(th), 4),
                              round(float((zone == "mid").mean() * result.c_llm +
                                          ((zone == "high") & (~good)).mean() * result.c_err +
                                          ((zone == "low") & good).mean() * result.c_reject), 6)])
    curve = {
        "c_llm": result.c_llm, "c_err": result.c_err,
        "c_reject": result.c_reject, "grid": grid,
        "optimum": [result.tau_low, result.tau_high],
        "cost_grid": cost_grid,
        "roc": [p.model_dump() for p in roc_curve(samples, grid=grid)],
    }
    (out / _CURVE_FILE).write_text(
        json.dumps(curve, ensure_ascii=False), encoding="utf-8")
    return out / _CALIB_FILE


def load_calibration(path: Optional[Path] = None) -> Optional[dict]:
    p = Path(path) if path else _calib_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def resolve_thresholds() -> tuple[float, float]:
    """返回 graph_propagate 用的 (high, low)。校准文件缺失/损坏 → 硬编码默认。"""
    data = load_calibration()
    if not data:
        return DEFAULT_HIGH, DEFAULT_LOW
    try:
        high = float(data["tau_high"])
        low = float(data["tau_low"])
        if not (0.0 <= low <= high <= 1.0):
            return DEFAULT_HIGH, DEFAULT_LOW
        return high, low
    except (KeyError, TypeError, ValueError):
        return DEFAULT_HIGH, DEFAULT_LOW


# --------------------------------------------------------------------------- #
# 代理黄金集：传播置信（预测器）vs 贝叶斯后验（独立 ground truth 代理）
# --------------------------------------------------------------------------- #
def build_golden_samples(store, good_cutoff: float = 0.5) -> list[tuple[float, bool]]:
    """从存量库构建校准样本（代理集）。

    预测器 = graph_propagate 对该条目的传播置信；
    代理 ground truth = 对应卡片的贝叶斯后验均值 posterior_mean ≥ good_cutoff。
    两者独立（传播 vs 贝叶斯），不像 seeds 那样退化（种子置信被钳制为 label）。
    局限：仅已持久化卡片能映射到 posterior；若库内没有被拒/低质条目（全采纳库），
    代理集将只有 good、没有 bad，校准会退化为「全采纳」。要校准路由边界必须有
    含两类标签的样本——请用 --samples 提供人工黄金集。仅作冷启动/演示。
    """
    from mcp_tools.graph_propagate import graph_propagate  # 懒加载，避免热路径开销

    items = store.items_with_labels()
    if len(items) < 2:
        return []
    results = graph_propagate(items)
    conf_by_item = {r.item_id: r.confidence for r in results}
    res_by_item = {r.item_id: r for r in results}

    # item_id → normalized_hash → card_id → posterior_mean（Python 侧拼接，免跨库 JOIN）
    hash_by_item = {r["item_id"]: r["normalized_hash"]
                    for r in store.meta.execute(
                        "SELECT item_id, normalized_hash FROM dedup_index").fetchall()}
    card_by_hash = {r["normalized_hash"]: r["card_id"]
                    for r in store.meta.execute(
                        "SELECT normalized_hash, card_id FROM cache").fetchall()}
    conn = store._card_conn("shared")  # noqa: SLF001 — 同包内访问
    posterior_by_card = {r["card_id"]: r["posterior_mean"]
                         for r in conn.execute(
                             "SELECT card_id, posterior_mean FROM cards").fetchall()}

    samples: list[tuple] = []
    for item_id, conf in conf_by_item.items():
        h = hash_by_item.get(item_id)
        if not h:
            continue
        cid = card_by_hash.get(h)
        if cid is None:
            continue
        post = posterior_by_card.get(cid)
        if post is None:
            continue
        r = res_by_item.get(item_id)
        # 携带 propagated / is_seed，使校准路由与 graph_propagate 完全一致
        samples.append((conf, bool(post >= good_cutoff),
                        bool(r.propagated) if r else False,
                        bool(r.is_seed) if r else False))
    return samples


# --------------------------------------------------------------------------- #
# CLI：python -m mcp_tools.cost_calibration --c-llm 0.1 --c_err 5.0
# --------------------------------------------------------------------------- #
def _load_samples_file(path: str) -> list[tuple]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for row in raw:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            sample = [float(row[0]), bool(row[1])]
            if len(row) >= 3:
                sample.append(bool(row[2]))       # propagated
            if len(row) >= 4:
                sample.append(bool(row[3]))       # is_seed
            out.append(tuple(sample))
        elif isinstance(row, dict):
            sample = [float(row["confidence"]), bool(row["is_good"])]
            if "propagated" in row:
                sample.append(bool(row["propagated"]))
            if "is_seed" in row:
                sample.append(bool(row["is_seed"]))
            out.append(tuple(sample))
    return out


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="§7.4 双阈值期望成本校准")
    ap.add_argument("--c-llm", type=float, default=0.1, help="单次 LLM 调用配额成本")
    ap.add_argument("--c-err", type=float, default=5.0, help="错误入库代价")
    ap.add_argument("--c-reject", type=float, default=0.0,
                    help="误拒好内容的代价（默认 0，等价设计两项公式；设为正可防退化）")
    ap.add_argument("--grid", type=float, default=0.01, help="阈值搜索步长")
    ap.add_argument("--good-cutoff", type=float, default=0.5,
                    help="代理集 posterior_mean 判 good 的阈值")
    ap.add_argument("--samples", default=None,
                    help="人工黄金集 JSON（[[confidence, is_good], ...]）；省略则用存量库代理集")
    ap.add_argument("--store", default=None, help="库路径；默认共享库")
    ap.add_argument("--force", action="store_true",
                    help="即使黄金集单一类别也强行写入（可能退化为全采纳/全拒绝）")
    args = ap.parse_args(argv)

    if args.samples:
        samples = _load_samples_file(args.samples)
        src = args.samples
    else:
        from storage import KnowledgeStore
        store = KnowledgeStore(args.store) if args.store else KnowledgeStore()
        samples = build_golden_samples(store, good_cutoff=args.good_cutoff)
        src = "store-proxy (posterior_mean ≥ %.2f)" % args.good_cutoff
        print("[warn] 未提供 --samples，使用存量库代理集（非人工标注，仅供冷启动/演示）")

    if not samples:
        print("[error] 无可用样本，无法校准。请提供 --samples 或确保库中有已落库卡片。")
        return 2

    n_good = sum(1 for _, g in samples if g)
    n_bad = len(samples) - n_good
    if (n_good == 0 or n_bad == 0) and not args.force:
        print("[error] 黄金集单一类别（good=%d, bad=%d），无法校准路由边界；"
              "请用 --samples 提供含两类标签的人工黄金集，或加 --force 强行写入。"
              % (n_good, n_bad))
        return 1

    result = calibrate_thresholds(samples, args.c_llm, args.c_err,
                                  grid=args.grid, c_reject=args.c_reject)
    path = save_calibration(result, samples, grid=args.grid)
    print("校准完成，写入：%s" % path)
    print("样本来源: %s | n=%d (good=%d, bad=%d)"
          % (src, result.n_samples, result.n_good, result.n_bad))
    print("成本参数: c_llm=%.3f, c_err=%.3f, c_reject=%.3f, grid=%.3f"
          % (result.c_llm, result.c_err, result.c_reject, result.grid))
    print("最优阈值: τ_low=%.3f, τ_high=%.3f" % (result.tau_low, result.tau_high))
    print("  → min E[cost]=%.5f (call=%.1f%%, false_admit=%.2f%%, false_reject=%.2f%%)"
          % (result.min_cost, result.call_rate * 100, result.false_admit_rate * 100,
             result.false_reject_rate * 100))
    print("默认阈值(0.30/0.80): E[cost]=%.5f (call=%.1f%%)"
          % (result.default_cost, result.default_call_rate * 100))
    print("ROC AUC=%.4f" % result.roc_auc)
    print("曲线材料: %s" % _curve_path())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
