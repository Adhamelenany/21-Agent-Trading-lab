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


def run_research_suite(config, agents, frames):
    """Full suite on an isolated agent copy: baseline backtest + ablation
    + walk-forward + Monte Carlo."""
    full = _run_backtest(agents, frames)
    return {
        "full_backtest": {"strategy": full.get("strategy", {}),
                          "buy_hold": full.get("buy_hold", {}),
                          "comparison": full.get("comparison", {}),
                          **_summary(full.get("strategy", {}),
                                     full.get("n_trades", 0))},
        "ablation": ablation(agents, frames),
        "walk_forward": walk_forward(agents, frames),
        "monte_carlo": monte_carlo(full.get("equity_full") or []),
    }
