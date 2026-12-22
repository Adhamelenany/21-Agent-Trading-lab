"""Research Validation Lab (v1.3; hardened in v1.5 - spec 4.8/4.9/5.8/6.7).

v1.5 changes:
- ablation(): the "baseline_trend_only" stage enabled ZERO families, so it
  voted nothing, traded nothing, and was presented as a trend baseline -
  a no-trade control dressed up as a strategy (spec 4.8). The ladder now
  starts from a REAL trend-only policy (the trend agent votes as its own
  family) and the family-quorum gate is relaxed to 1 during ablation
  runs, because the vote set is reduced on purpose. Every stage labels
  itself baseline vs no_trade_control.
- monte_carlo(): the v1.4 code drew block lengths UNIFORMLY and called it
  a "stationary block bootstrap" (spec 6.7's exact complaint). It is now
  the literal Politis-Romano stationary bootstrap: geometric block
  lengths with the configured mean, circular start indices.
- attribution(): the v1.4 regime_breakdown() bucketed PORTFOLIO returns
  by each symbol's regime and reported it per-symbol - portfolio-
  conditioned returns labelled as the asset's own performance (spec 4.9).
  The two outputs are now separate and explicitly labelled.
- modes have an explicit contract (spec 5.8): run_mode() runs ONLY the
  experiment its name states; the full suite is the explicit
  "research_suite" mode; unknown modes raise with the mode list.
- every experiment result carries an ExperimentManifest (spec section
  12): code version, config hash, symbols, timeframe, cost model, seed.

These run on an ISOLATED copy of the agents (engine.run_research) and
never touch live state. They exist to answer the external review's
central question: does each analyst family add OUT-OF-SAMPLE,
risk-adjusted value AFTER costs - or is the extra complexity just shaped
noise?
"""
import hashlib
import json
import time

import numpy as np

from .agents.agent_20_backtest import WARMUP, _align
from .agents.agent_21_report import compute_metrics
from .config import SEMANTICS_VERSION


def experiment_manifest(config, mode, seed=42):
    """Spec section 12: every experiment result travels with the
    conditions that produced it - code version, config hash, symbols,
    timeframe, cost model and test type. No number without provenance."""
    blob = json.dumps({
        "source": config.source, "symbols": config.symbols,
        "class_costs": config.class_costs,
        "cost_multiplier": getattr(config, "cost_multiplier", 1.0),
        "risk_per_trade": config.risk_per_trade,
        "max_position_pct": config.max_position_pct,
        "bar_minutes": config.bar_minutes,
        "wf_folds": getattr(config, "wf_folds", 4),
        "mc_paths": getattr(config, "mc_paths", 1000),
        "mc_block": getattr(config, "mc_block", 20),
        "semantics": SEMANTICS_VERSION}, sort_keys=True)
    return {"code_version": SEMANTICS_VERSION,
            "config_hash": hashlib.sha256(blob.encode()).hexdigest()[:16],
            "symbols": list(config.symbols),
            "timeframe": f"{config.bar_minutes:g}m",
            "cost_model": f"per-class bps x{getattr(config, 'cost_multiplier', 1.0):g} "
                          f"(stop slippage x{getattr(config, 'stop_slippage_mult', 2.0):g})",
            "seed": seed, "test_mode": mode,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

# Cumulative build-up: each stage enables exactly these families.
# v1.5 (spec 4.8): the ladder starts from a REAL trend-only policy. The
# old "baseline_trend_only" enabled ZERO families, so nobody voted and
# the baseline could not trade - a no-trade control, not a baseline.
ABLATION_STAGES = [
    ("baseline_trend_only", None),  # + vote_allow=["trend"]: a REAL trend-only policy
    ("plus_momentum_family", ["momentum_family"]),
    ("plus_reversion_family", ["momentum_family", "reversion_family"]),
    ("plus_flow_family", ["momentum_family", "reversion_family", "flow_family"]),
    ("full_system", None),  # None = all families vote
]


def _run_backtest(agents, frames, enabled_families=None, warmup=None,
                  vote_allow=None):
    ctx = {"mode": "backtest", "symbols": frames, "agents": agents}
    if enabled_families is not None:
        ctx["enabled_families"] = enabled_families
    if warmup is not None:
        ctx["warmup"] = warmup
    if vote_allow is not None:
        ctx["vote_allow"] = vote_allow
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
    """Cumulative family build-up: does each family add value after costs?

    v1.5: the family-quorum gate is relaxed to 1 for ablation runs only
    (the vote set is reduced on purpose; the full system keeps its quorum),
    and every stage is classified: a stage that never trades is a
    no_trade_control, never a strategic baseline."""
    config = agents["backtest"].config
    prev_quorum = getattr(config, "min_families_agree", 2)
    results = []
    try:
        config.min_families_agree = 1
        for name, fams in ABLATION_STAGES:
            va = ["trend"] if name == "baseline_trend_only" else None
            out = _run_backtest(agents, frames, enabled_families=fams,
                                vote_allow=va)
            n_trades = out.get("n_trades", 0)
            results.append({"stage": name,
                            "families": "all" if fams is None else fams,
                            "classification": "baseline" if n_trades > 0
                                              else "no_trade_control",
                            **_summary(out.get("strategy", {}), n_trades)})
    finally:
        config.min_families_agree = prev_quorum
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


def stationary_bootstrap(returns, n_paths, avg_block, seed):
    """Politis & Romano stationary bootstrap, applied literally (spec 6.7):
    block lengths are GEOMETRIC with mean avg_block (p = 1/avg_block),
    start indices uniform over the circular series; a path is the
    concatenation of blocks until it reaches len(returns). The v1.4 code
    drew uniform lengths and still used the stationary name."""
    rng = np.random.default_rng(seed)
    n = len(returns)
    p = 1.0 / max(float(avg_block), 1.0)
    paths = np.empty((n_paths, n), dtype=float)
    for k in range(n_paths):
        out = []
        while len(out) < n:
            start = int(rng.integers(0, n))
            block_len = int(rng.geometric(p))
            for j in range(block_len):
                out.append(returns[(start + j) % n])
                if len(out) >= n:
                    break
        paths[k] = out[:n]
    return paths


def monte_carlo(equity, n=1000, block=20, seed=42):
    """Stationary bootstrap (Politis-Romano) of the equity curve's
    per-step returns: distribution of max drawdown and total return.
    The algorithm, seed, paths and mean block length are all reported."""
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 30:
        return {"error": f"not enough equity points ({len(eq)})"}
    rets = np.diff(eq) / eq[:-1]
    m = len(rets)
    paths = stationary_bootstrap(rets, int(n), int(block), seed)
    curves = 100.0 * np.cumprod(1.0 + paths, axis=1)
    peaks = np.maximum.accumulate(curves, axis=1)
    mdds = (curves / peaks - 1.0).min(axis=1)
    finals = curves[:, -1] / 100.0 - 1.0

    def pct(a, q):
        return round(float(np.percentile(a, q)) * 100, 3)

    return {"n_paths": int(n), "block": int(block), "seed": int(seed),
            "algorithm": "stationary_bootstrap (Politis-Romano: geometric "
                         "block lengths with mean=block, circular starts)",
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
    """Portfolio-conditioned regime attribution (spec 4.9, output A).

    The per-step PORTFOLIO return is bucketed by the regime label of each
    symbol at that step. This is the PORTFOLIO return conditioned on a
    symbol's regime - it is NOT that symbol's own return, and the output
    says so explicitly. Per-asset P&L lives in asset_attribution()."""
    out = _run_backtest(agents, frames)
    eq = np.asarray(out.get("equity_full") or [], dtype=float)
    log = out.get("regime_log") or []
    symbols = out.get("symbols") or []
    if len(eq) < 3 or not log:
        return {"error": "not enough data for a regime breakdown"}
    rets = np.diff(eq) / eq[:-1]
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
            "per_symbol": per_symbol,
            "warning": "portfolio_regime_conditioned: the PORTFOLIO return "
                       "while a symbol's regime was X - NOT that symbol's "
                       "own return (spec 4.9)"}


def asset_attribution(agents, frames):
    """Per-asset attribution (spec 4.9, output B): realized P&L, fees and
    closed-trade counts per asset from the backtest's trade ledger -
    the asset's own performance, separate from the portfolio-conditioned
    regime slices."""
    out = _run_backtest(agents, frames)
    trades = out.get("trades_full") or []
    per_asset = {}
    for s in out.get("symbols") or []:
        recs = [t for t in trades if t.get("symbol") == s]
        closes = [t for t in recs if t.get("kind") == "close" or t.get("closed")]
        per_asset[s] = {
            "realized_pnl": round(sum(float(t.get("realized_pnl", 0.0) or 0.0) for t in recs), 2),
            "fees": round(sum(float(t.get("commission", 0.0) or 0.0) for t in recs), 2),
            "closed_trades": len(closes),
            "fills": len(recs)}
    return {"per_asset": per_asset,
            "warning": "asset P&L from the shared-portfolio ledger - "
                       "separate from the portfolio-conditioned regime slices"}


def run_research_suite(config, agents, frames):
    """Full suite on an isolated agent copy: baseline backtest + ablation
    + walk-forward + Monte Carlo + cost stress + regime breakdown.

    v1.4: the Monte Carlo / walk-forward knobs come from the config file
    (mc_paths, mc_block, wf_folds) with the same defaults as before, so a
    deployment can trade resolution against runtime without touching code."""
    full = _run_backtest(agents, frames)
    return {
        "mode": "research_suite",
        "manifest": experiment_manifest(config, "research_suite"),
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


# ---------------- explicit mode contract (spec 5.8) ----------------
# Each mode runs ONLY the experiment its name states. The full suite is
# the explicit "research_suite" mode - never a silent default.

MODE_DESCRIPTIONS = {
    "out_of_sample": "IS/OOS timestamp split of one window (frozen thresholds)",
    "walk_forward": "rolling evaluation folds only (no fitting inside a fold)",
    "monte_carlo": "stationary bootstrap of per-step strategy returns only",
    "ablation": "family ladder incl. a real trend-only baseline",
    "cost_stress": "replay with multiplied commission/slippage only",
    "regime_breakdown": "portfolio-conditioned regime slices only",
    "asset_attribution": "per-asset realized P&L + fees only",
    "research_suite": "runs ALL of the above (explicit only)",
}


def out_of_sample(agents, frames, split=0.7):
    """IS/OOS split of one window by timestamp (spec 5.8). Thresholds are
    code constants frozen before this run; they are never tuned on OOS."""
    aligned, common = _align({s: df.copy() for s, df in frames.items()})
    n = len(common)
    if n < WARMUP + 60:
        return {"error": f"not enough bars ({n}) for an IS/OOS split"}
    cut_i = int(n * float(split))
    is_frames = {s: df.iloc[:cut_i] for s, df in aligned.items()}
    oos_frames = {s: df.iloc[cut_i:] for s, df in aligned.items()}
    r_is = _run_backtest(agents, is_frames)
    r_oos = _run_backtest(agents, oos_frames)
    return {"split_at": str(common[cut_i]),
            "in_sample": _summary(r_is.get("strategy", {}),
                                  r_is.get("n_trades", 0)),
            "out_of_sample": _summary(r_oos.get("strategy", {}),
                                      r_oos.get("n_trades", 0)),
            "note": "thresholds frozen before the run; never tuned on OOS"}


def run_mode(mode, config, agents, frames):
    """Dispatch ONE named mode (spec 5.8). Unknown modes raise with the
    list of known modes and their descriptions."""
    if mode == "out_of_sample":
        return {"manifest": experiment_manifest(config, mode),
                "result": out_of_sample(agents, frames)}
    if mode == "walk_forward":
        return {"manifest": experiment_manifest(config, mode),
                "result": walk_forward(agents, frames,
                                       n_folds=int(getattr(config, "wf_folds", 4)))}
    if mode == "monte_carlo":
        full = _run_backtest(agents, frames)
        return {"manifest": experiment_manifest(config, mode),
                "result": monte_carlo(full.get("equity_full") or [],
                                      n=int(getattr(config, "mc_paths", 1000)),
                                      block=int(getattr(config, "mc_block", 20)))}
    if mode == "ablation":
        return {"manifest": experiment_manifest(config, mode),
                "result": ablation(agents, frames)}
    if mode == "cost_stress":
        return {"manifest": experiment_manifest(config, mode),
                "result": cost_stress(agents, frames)}
    if mode == "regime_breakdown":
        return {"manifest": experiment_manifest(config, mode),
                "result": regime_breakdown(agents, frames)}
    if mode == "asset_attribution":
        return {"manifest": experiment_manifest(config, mode),
                "result": asset_attribution(agents, frames)}
    if mode == "research_suite":
        return run_research_suite(config, agents, frames)
    raise ValueError("unknown research mode '%s'; known modes: %s"
                     % (mode, ", ".join(sorted(MODE_DESCRIPTIONS))))
