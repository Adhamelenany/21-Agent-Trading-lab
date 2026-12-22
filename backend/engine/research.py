"""Research Validation Lab (v1.3): ablation, walk-forward, Monte Carlo.

These run on an ISOLATED copy of the agents (engine.run_research) and
never touch live state. They exist to answer the external review's
central question: does each analyst family add OUT-OF-SAMPLE,
risk-adjusted value AFTER costs - or is the extra complexity just shaped
noise?

- ablation(): builds the system up family by family (baseline -> +momentum
  -> +reversion -> +flow -> full) and compares risk-adjusted results. A
  family that only degrades Sharpe after costs is exposed here; that is
  a discovery, not a failure.
- walk_forward(): splits the common timeline into contiguous folds and
  replays each fold with a FRESH portfolio - no fold ever sees another
  fold's data. The pipeline is rule-based (no fitted parameters), so this
  measures performance STABILITY across periods rather than fitting.
- monte_carlo(): stationary block bootstrap over the strategy's per-step
  returns -> distribution of max drawdown and total return, so a single
  lucky equity curve cannot be mistaken for skill.

v1.4 (review Table 7 - the two missing robustness tests):
- cost_stress(): replays the SAME backtest at 1x / 1.5x / 2x the base
  commission+slippage. A strategy that only "works" at frictionless
  costs has no edge; the sweep shows how much of the result is really
  execution-cost margin.
- regime_breakdown(): buckets the per-step strategy returns by the
  regime classifier's label per symbol (trending up/down, ranging, high
  volatility) - "where does it work and where does it fail" per asset
  and regime, instead of one blended Sharpe.
"""
import numpy as np

from .agents.agent_20_backtest import WARMUP, _align
from .agents.agent_21_report import compute_metrics

# Cumulative build-up: each stage enables exactly these families.
ABLATION_STAGES = [
    ("baseline_trend_only", []),
    ("plus_momentum_family", ["momentum_family"]),
    ("plus_reversion_family", ["momentum_family", "reversion_family"]),
    ("plus_flow_family", ["momentum_family", "reversion_family", "flow_family"]),
    ("full_system", None),  # None = all families vote
]


def _run_backtest(agents, frames, enabled_families=None, warmup=None):
    ctx = {"mode": "backtest", "symbols": frames, "agents": agents}
    if enabled_families is not None:
        ctx["enabled_families"] = enabled_families
    if warmup is not None:
        ctx["warmup"] = warmup
    return agents["backtest"].process(ctx)


def _summary(metrics, n_trades):
    return {"sharpe_per_bar": metrics.get("sharpe_per_bar"),
            "sharpe": metrics.get("sharpe"),
            "total_return_pct": metrics.get("total_return_pct"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct"),
            "profit_factor": metrics.get("profit_factor"),
            "win_rate_pct": metrics.get("win_rate_pct"),
            "total_commission": metrics.get("total_commission"),
            "n_trades": n_trades}


def ablation(agents, frames):
    """Cumulative family build-up: does each family add value after costs?"""
    results = []
    for name, fams in ABLATION_STAGES:
        out = _run_backtest(agents, frames, enabled_families=fams)
        results.append({"stage": name,
                        "families": "all" if fams is None else fams,
                        **_summary(out.get("strategy", {}), out.get("n_trades", 0))})
    return results


def walk_forward(agents, frames, n_folds=4):
    """Sequential out-of-sample folds with a fresh portfolio per fold."""
    aligned, common = _align({s: df.copy() for s, df in frames.items()})
    n = len(common)
    if n < WARMUP + 50:
        return {"error": f"not enough bars ({n}) for walk-forward "
                         f"(need >= {WARMUP + 50})"}
    folds = np.array_split(np.arange(WARMUP, n), n_folds)
    lookback = 400
    symbols = list(aligned.keys())
    bpy = agents["backtest"].config.bars_per_year_portfolio(symbols)
    results = []
    chain_returns = []
    for k, idx in enumerate(folds):
        start, end = int(idx[0]), int(idx[-1])
        seg_start = max(0, start - lookback)
        seg = {s: df.iloc[seg_start:end + 1] for s, df in aligned.items()}
        warmup = start - seg_start  # pre-fold bars = indicator lookback only
        out = _run_backtest(agents, seg, warmup=warmup)
        eq = out.get("equity_full") or []
        if len(eq) > 1:
            arr = np.asarray(eq, dtype=float)
            chain_returns.append(np.diff(arr) / arr[:-1])
        results.append({"fold": k + 1,
                        "bars": end - start + 1,
                        "metrics": out.get("strategy", {}),
                        "n_trades": out.get("n_trades", 0)})
    oos = {"note": "not enough data"}
    if chain_returns:
        all_rets = np.concatenate(chain_returns)
        eq_agg = list(100.0 * np.cumprod(1.0 + all_rets))
        oos = compute_metrics(eq_agg, [], bpy)
    return {"n_folds": int(n_folds), "folds": results,
            "out_of_sample": oos,
            "annualized_on": f"{int(bpy)} bars/year (common timeline)"}


def monte_carlo(equity, n=1000, block=20, seed=42):
    """Stationary block bootstrap of the equity curve's per-step returns:
    distribution of max drawdown and total return over n resampled paths."""
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 30:
        return {"error": f"not enough equity points ({len(eq)})"}
    rets = np.diff(eq) / eq[:-1]
    m = len(rets)
    rng = np.random.default_rng(seed)
    mdds, finals = [], []
    for _ in range(int(n)):
        sampled = []
        while len(sampled) < m:
            i = int(rng.integers(0, m))
            L = int(rng.integers(1, max(2, block * 2)))
            sampled.extend(rets[i:i + L])
        r = np.asarray(sampled[:m])
        curve = 100.0 * np.cumprod(1.0 + r)
        mdds.append(float((curve / np.maximum.accumulate(curve) - 1.0).min()))
        finals.append(float(curve[-1] / 100.0 - 1.0))

    def pct(a, q):
        return round(float(np.percentile(a, q)) * 100, 3)

    return {"n_paths": int(n), "block": int(block),
            "max_drawdown_pct": {"p5": pct(mdds, 5), "p50": pct(mdds, 50),
                                 "p95": pct(mdds, 95)},
            "total_return_pct": {"p5": pct(finals, 5), "p50": pct(finals, 50),
                                 "p95": pct(finals, 95)}}


def cost_stress(agents, frames, mults=(1.0, 1.5, 2.0)):
    """Replay the identical backtest at escalating execution costs.

    config.cost_multiplier scales every commission and slippage rate, so
    2.0x means paying double on every fill (entries, exits, stops). The
    agents share ONE config object, so a temporary attribute change is
    seen by every cost_for() call - and is restored in a finally block."""
    config = agents["backtest"].config
    prev = float(getattr(config, "cost_multiplier", 1.0))
    results = []
    try:
        for m in mults:
            config.cost_multiplier = float(m)
            out = _run_backtest(agents, frames)
            results.append({"cost_multiplier": float(m),
                            **_summary(out.get("strategy", {}),
                                       out.get("n_trades", 0))})
    finally:
        config.cost_multiplier = prev
    degraded = None
    if len(results) >= 2 and results[0]["sharpe_per_bar"] is not None:
        s0, sN = results[0]["sharpe_per_bar"], results[-1]["sharpe_per_bar"]
        degraded = (sN < s0) if sN is not None else None
    return {"stages": results, "sharpe_degrades_with_costs": degraded}


def regime_breakdown(agents, frames):
    """Bucket the per-step portfolio returns by the regime label of EACH
    symbol at that step (review Table 7: report by regime AND symbol).

    Equity point j+1 corresponds to cycle warmup+j+1, so return j is
    attributed to the regime recorded at that cycle."""
    out = _run_backtest(agents, frames)
    eq = np.asarray(out.get("equity_full") or [], dtype=float)
    log = out.get("regime_log") or []
    symbols = out.get("symbols") or []
    if len(eq) < 3 or not log:
        return {"error": "not enough data for a regime breakdown"}
    rets = np.diff(eq) / eq[:-1]
    # rets[j] closes at equity point j+1 -> cycle = warmup + j + 1
    warmup = int(out.get("warmup", WARMUP))
    cycle_of_ret = warmup + 1 + np.arange(len(rets))
    reg_by_cycle = {int(e["cycle"]): e.get("regimes", {}) for e in log}
    per_symbol = {}
    for s in symbols:
        buckets = {}
        for j, r in enumerate(rets):
            label = reg_by_cycle.get(int(cycle_of_ret[j]), {}).get(s, "unknown")
            b = buckets.setdefault(label, {"n_bars": 0, "sum_ret": 0.0,
                                           "pos_bars": 0})
            b["n_bars"] += 1
            b["sum_ret"] += float(r)
            if r > 0:
                b["pos_bars"] += 1
        rows = {}
        for label, b in sorted(buckets.items()):
            rows[label] = {
                "n_bars": b["n_bars"],
                "cumulative_return_pct": round(b["sum_ret"] * 100, 3),
                "mean_return_bps": round(b["sum_ret"] / b["n_bars"] * 1e4, 3),
                "hit_ratio_pct": round(100.0 * b["pos_bars"] / b["n_bars"], 2)}
        per_symbol[s] = rows
    return {"warmup": warmup, "n_steps": int(len(rets)),
            "per_symbol": per_symbol}


def run_research_suite(config, agents, frames):
    """Full suite on an isolated agent copy: baseline backtest + ablation
    + walk-forward + Monte Carlo + cost stress + regime breakdown.

    v1.4: the Monte Carlo / walk-forward knobs come from the config file
    (mc_paths, mc_block, wf_folds) with the same defaults as before, so a
    deployment can trade resolution against runtime without touching code.
    """
    full = _run_backtest(agents, frames)
    return {
        "full_backtest": {"strategy": full.get("strategy", {}),
                          "buy_hold": full.get("buy_hold", {}),
                          "comparison": full.get("comparison", {}),
                          **_summary(full.get("strategy", {}),
                                     full.get("n_trades", 0))},
        "ablation": ablation(agents, frames),
        "walk_forward": walk_forward(
            agents, frames, n_folds=int(getattr(config, "wf_folds", 4))),
        "monte_carlo": monte_carlo(full.get("equity_full") or [],
                                   n=int(getattr(config, "mc_paths", 1000)),
                                   block=int(getattr(config, "mc_block", 20))),
        "cost_stress": cost_stress(agents, frames),
        "regime_breakdown": regime_breakdown(agents, frames),
    }
