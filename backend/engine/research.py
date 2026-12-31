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
import math
import time

import numpy as np

from .agents.agent_01_orchestrator import ANALYTICAL_ORDER, FILL_ORDER
from .agents.agent_16_aggregator import FAMILIES
from .agents.agent_20_backtest import WARMUP, _align
from .agents.agent_21_report import compute_metrics
from .config import SEMANTICS_VERSION
from .data.audit import DATA_TIERS, audit_frames, dataset_manifest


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
        "oos_embargo_bars": getattr(config, "oos_embargo_bars", 0),
        "wf_embargo_bars": getattr(config, "wf_embargo_bars", 0),
        "data_source": getattr(config, "source", ""),
        "semantics": SEMANTICS_VERSION}, sort_keys=True)
    return {"code_version": SEMANTICS_VERSION,
            "config_hash": hashlib.sha256(blob.encode()).hexdigest()[:16],
            "symbols": list(config.symbols),
            "timeframe": f"{config.bar_minutes:g}m",
            "oos_embargo_bars": getattr(config, "oos_embargo_bars", 0),
            "wf_embargo_bars": getattr(config, "wf_embargo_bars", 0),
            "data_source": getattr(config, "source", ""),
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


def _summary(metrics, n_trades, n_closed_round_trips=None):
    d = {"sharpe_per_bar": metrics.get("sharpe_per_bar"),
         "sharpe": metrics.get("sharpe"),
         "total_return_pct": metrics.get("total_return_pct"),
         "max_drawdown_pct": metrics.get("max_drawdown_pct"),
         "profit_factor": metrics.get("profit_factor"),
         "win_rate_pct": metrics.get("win_rate_pct"),
         "total_commission": metrics.get("total_commission"),
         "n_trades": n_trades}
    # v1.6-closure (B2): the verdict counts CLOSED ROUND TRIPS, never
    # fill events. n_trades is retained for legacy readers of the summary
    # but experiment_verdict() ignores it for the sample-size rule.
    if n_closed_round_trips is not None:
        d["n_closed_round_trips"] = n_closed_round_trips
    return d


def _finite_number(x):
    """True only for a real finite number (bool excluded - True is an
    int subclass and must never masquerade as a metric)."""
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def _embargo_for(config, key, explicit):
    """v1.6-dev2 (spec P0-1): embargo bars at split/fold boundaries.

    An explicit argument wins; otherwise the configured value; otherwise
    0 (the pre-dev2 behavior, kept so historical results stay
    reproducible). The embargo removes EVALUATION bars whose trade
    horizon would straddle the boundary - indicator lookback into the
    PAST stays legal everywhere (that is exactly what a live deployment
    would see); what is forbidden is evaluating the same market window
    on both sides of a split."""
    if explicit is not None:
        return max(0, int(explicit))
    return max(0, int(getattr(config, key, 0) or 0))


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


def walk_forward(agents, frames, n_folds=4, embargo_bars=None):
    """Sequential out-of-sample folds with a fresh portfolio per fold.

    v1.6-dev2 (spec P0-1): EMBARGO BETWEEN FOLDS - every fold after the
    first drops `embargo_bars` bars from the START of its evaluation
    range, so the market window where the previous fold's terminal
    trades would still have been live is evaluated by NEITHER fold. The
    pre-fold lookback data (segment start) still reaches into the
    previous fold for INDICATOR warm-up only - that is the past, exactly
    what a live deployment would have; evaluation never overlaps."""
    aligned, common = _align({s: df.copy() for s, df in frames.items()})
    n = len(common)
    if n < WARMUP + 50:
        return {"error": f"not enough bars ({n}) for walk-forward "
                         f"(need >= {WARMUP + 50})"}
    cfg = agents["backtest"].config
    emb = _embargo_for(cfg, "wf_embargo_bars", embargo_bars)
    folds = np.array_split(np.arange(WARMUP, n), n_folds)
    lookback = 400
    symbols = list(aligned.keys())
    bpy = cfg.bars_per_year_portfolio(symbols)
    results = []
    chain_returns = []
    for k, idx in enumerate(folds):
        start, end = int(idx[0]), int(idx[-1])
        eval_start = start + (emb if k > 0 else 0)
        if eval_start > end:
            continue  # embargo consumed the whole fold - skip honestly
        seg_start = max(0, start - lookback)
        seg = {s: df.iloc[seg_start:end + 1] for s, df in aligned.items()}
        # pre-fold bars = indicator lookback only; + embargo bars are
        # dropped from EVALUATION (still visible to indicators - past data)
        warmup = eval_start - seg_start
        out = _run_backtest(agents, seg, warmup=warmup)
        eq = out.get("equity_full") or []
        if len(eq) > 1:
            arr = np.asarray(eq, dtype=float)
            chain_returns.append(np.diff(arr) / arr[:-1])
        results.append({"fold": k + 1,
                        "bars": end - eval_start + 1,
                        "embargo_bars": emb if k > 0 else 0,
                        "metrics": out.get("strategy", {}),
                        "n_trades": out.get("n_trades", 0)})
    oos = {"note": "not enough data"}
    if chain_returns:
        all_rets = np.concatenate(chain_returns)
        eq_agg = list(100.0 * np.cumprod(1.0 + all_rets))
        oos = compute_metrics(eq_agg, [], bpy)
    return {"n_folds": int(n_folds), "folds": results,
            "embargo_bars": emb,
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


COST_STRESS_LADDER = (1.0, 1.5, 2.0, 4.0, 8.0)


def cost_stress(agents, frames, mults=COST_STRESS_LADDER):
    """Replay the identical backtest at the DECLARED stress ladder.

    DATA-03: 1x / 1.5x / 2x / 4x / 8x - the higher rungs are STRESS
    probes, never a claim about real market execution costs.
    config.cost_multiplier scales every cost channel through the single
    cost contract (commission, spread and slippage are each applied
    once; stop fills additionally pay the configured stop slippage
    multiplier). The agents share ONE config object, so a temporary
    attribute change is seen by every cost_for() call - and is always
    restored in a finally block."""
    config = agents["backtest"].config
    prev = float(getattr(config, "cost_multiplier", 1.0))
    results = []
    try:
        for m in mults:
            config.cost_multiplier = float(m)
            out = _run_backtest(agents, frames)
            results.append({"cost_multiplier": float(m),
                            **_summary(out.get("strategy", {}),
                                       out.get("n_trades", 0),
                                       out.get("n_closed_round_trips"))})
    finally:
        config.cost_multiplier = prev
    degraded = None
    if len(results) >= 2 and results[0]["sharpe_per_bar"] is not None:
        s0, sN = results[0]["sharpe_per_bar"], results[-1]["sharpe_per_bar"]
        degraded = (sN < s0) if sN is not None else None
    return {"stages": results,
            "ladder": [float(m) for m in mults],
            "stress_only_note": ("4x/8x rungs are declared cost STRESS, "
                                 "not a calibrated execution-cost estimate"),
            "cost_contract": ("commission + half-spread + slippage applied "
                              "once per fill through config.cost_multiplier; "
                              "stop fills use stop_slippage_mult"),
            "sharpe_degrades_with_costs": degraded}


def data_constraints(config, frames, tier=None, dataset=None,
                     manifest=None):
    """DATA-01/02/04: explicit dataset identity + limitations that MUST
    travel with every experiment result. No research path may emit a
    number without this block: it declares the tier, whether the tier
    can support edge claims, coverage, missing data channels and the
    manifest hash of the exact frames used."""
    from .data.dataset import fresh_dataset_identity
    if tier is None:
        tier = _tier_for_source(getattr(config, "source", "simulator"))
    if dataset and dataset.get("verified") and dataset.get("frames") \
            is frames:
        tier = dataset.get("tier", tier)
    policy = DATA_TIERS.get(tier, DATA_TIERS["synthetic_experiment"])
    if manifest is None:
        manifest = dataset_manifest(
            frames=frames, tier=tier,
            source=str(getattr(config, "source", "")))
    start = end = None
    try:
        idxs = [df.index for df in (frames or {}).values()
                if df is not None and len(df)]
        if idxs:
            start = str(min(ix[0] for ix in idxs))
            end = str(max(ix[-1] for ix in idxs))
    except Exception:
        pass
    src = (manifest or {}).get("source") or \
        str(getattr(config, "source", ""))
    return {
        "data_tier": tier,
        "tier_edge_eligible": bool(policy.get("may_support_oos_claims")),
        "tier_policy": policy,
        "source_id": src,
        "coverage_start": start,
        "coverage_end": end,
        "bid_ask_history": "assumed",
        "pit_news": "unavailable",
        "survivorship_bias": "unmitigated_for_equities",
        "market_calendar": "declared_per_audit_or_unavailable",
        "volume_type": "provider_reported_tick_volume_not_centralized_fx",
        "license_reuse": (manifest or {}).get("license_note")
        or "unregistered_dataset_see_docs_DATA_SOURCES",
        "agent_count_note": ("21 agents != 21 independent evidence sources; "
                             "effective independent families are reported "
                             "in signal_independence"),
        "missing_data_summary": [
            "historical_bid_ask: unavailable (spread is assumed)",
            "historical_point_in_time_news: unavailable (sentiment abstains "
            "in replay)",
            "survivorship_free_equity_universe: unavailable",
            "historical_fundamentals_macro_orderbook: unavailable",
            "centralized_fx_volume: unavailable",
        ],
        "manifest_sha256": (manifest or {}).get("manifest_sha256"),
        "dataset_identity": fresh_dataset_identity(dataset),
    }


def _research_identity(config, mode, frames, dataset=None):
    """Common Dataset Identity envelope attached to EVERY research mode
    (DATA-01..05): manifest + data constraints + dataset identity, so no
    result can leave the engine without provenance."""
    tier = _tier_for_source(getattr(config, "source", "simulator"))
    if dataset and dataset.get("verified") and dataset.get("frames") \
            is frames:
        tier = dataset.get("tier", tier)
    if dataset and dataset.get("verified") and dataset.get("manifest"):
        ds_manifest = dataset["manifest"]
    else:
        ds_manifest = dataset_manifest(
            frames=frames, tier=tier,
            source=str(getattr(config, "source", "")))
    constraints = data_constraints(config, frames, tier=tier,
                                   dataset=dataset, manifest=ds_manifest)
    return {"data_constraints": constraints,
            "dataset_manifest": ds_manifest,
            "dataset_identity": constraints["dataset_identity"]}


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


# ---------------- signal independence (spec P1-2) ----------------
# What each analyst actually READS. Nine algorithms over the same OHLCV
# series are NOT nine independent information sources - this table is
# the honest declaration the correlation numbers below quantify.

AGENT_INFORMATION_SOURCE = {
    "trend": "price (close series)",
    "momentum": "price (close series)",
    "volatility": "price (high/low/close)",
    "volume": "volume + price (VWAP/OBV)",
    "pattern": "price (OHLC shape)",
    "mean_reversion": "price (close z-score)",
    "sentiment": "news headlines (live RSS only - abstains in replay)",
    "anomaly": "price (return z-score)",
    "regime": "price (volatility/trend state)",
}

_VOTE_NUM = {"long": 1.0, "short": -1.0, "neutral": 0.0}


def _pairwise_corr(mat):
    """Pairwise Pearson correlations of the columns of `mat`, computed on
    the rows where BOTH columns are finite (abstentions are NaN and never
    imputed - an abstention is not a neutral vote)."""
    names = list(mat.keys())
    out = {a: {} for a in names}
    vals = {a: np.asarray(mat[a], dtype=float) for a in names}
    for i, a in enumerate(names):
        for b in names[i:]:
            if a == b:
                out[a][b] = 1.0
                out[b][a] = 1.0
                continue
            xa, xb = vals[a], vals[b]
            m = np.isfinite(xa) & np.isfinite(xb)
            c = None
            if m.sum() >= 10 and np.std(xa[m]) > 0 and np.std(xb[m]) > 0:
                c = round(float(np.corrcoef(xa[m], xb[m])[0, 1]), 3)
            out[a][b] = c
            out[b][a] = c
    return out


def signal_independence(agents, frames, max_bars=600):
    """Correlation of the analysts' actual VOTES (spec P1-2).

    For every (symbol, bar) the live analyst chain runs on the same
    window the backtest would use, and each analyst's direction is
    recorded (abstain/error = NaN, never imputed). The report gives:
    - per-agent information source, vote/abstain rates;
    - the agent-vs-agent vote correlation matrix;
    - the family-vs-family correlation matrix (families are the
      aggregation the strategy actually trades on);
    - the effective number of independent families:
      n_eff = k / (1 + (k-1) * mean_pairwise_corr) - the equally-
      correlated estimate. k_eff < k means the "21 agents" evidence base
      is narrower than the agent count suggests (the project's own docs
      already describe it as closer to 2 correlated sources)."""
    aligned, common = _align({s: df.copy() for s, df in frames.items()})
    n = len(common)
    if n < WARMUP + 20:
        return {"error": f"not enough bars ({n}) for a vote-correlation "
                         f"report (need >= {WARMUP + 20})"}
    symbols = list(aligned.keys())
    start = WARMUP
    end = min(n, start + int(max_bars))
    votes = {aid: [] for aid in ANALYTICAL_ORDER}
    for i in range(start, end):
        ts = common[i]
        for s in symbols:
            j = i  # intersection alignment: symbol owns the common bar
            window = aligned[s].iloc[max(0, j - 399):j + 1]
            ctx = {"agents": agents, "cycle": i, "symbol": s,
                   "time": str(ts), "bars": window, "bars_override": True,
                   "meta_source": "replay",
                   "bar_ts": str(window.index[-1]) if len(window.index) else str(ts),
                   "bar_final": True, "replay": True, "votes": [],
                   "execution_mode": "replay", "agent_failures": [],
                   "phase": "decide"}
            for aid in FILL_ORDER:
                agents[aid].run(ctx)
            row = {}
            for aid in ANALYTICAL_ORDER:
                out = agents[aid].run(ctx)
                d = out.get("direction") if isinstance(out, dict) else None
                row[aid] = _VOTE_NUM.get(d, np.nan)
            for aid in ANALYTICAL_ORDER:
                votes[aid].append(row[aid])
    n_obs = end - start
    agent_meta = {}
    for aid in ANALYTICAL_ORDER:
        arr = np.asarray(votes[aid], dtype=float)
        agent_meta[aid] = {
            "information_source": AGENT_INFORMATION_SOURCE.get(aid, "undeclared"),
            "vote_rate": round(float(np.isfinite(arr).mean()), 3),
            "abstain_rate": round(float(1.0 - np.isfinite(arr).mean()), 3),
        }
    agent_corr = _pairwise_corr(votes)
    # family scores: mean of member votes per observation (all-abstain -> NaN)
    fam_scores = {}
    for fam, members in FAMILIES.items():
        cols = [np.asarray(votes[m], dtype=float) for m in members
                if m in votes]
        if not cols:
            continue
        m = np.vstack(cols)
        with np.errstate(invalid="ignore"):
            fam_scores[fam] = np.where(
                np.isfinite(m).any(axis=0), np.nanmean(m, axis=0), np.nan)
    fam_corr = _pairwise_corr(fam_scores)
    # effective independent families (equally-correlated estimate)
    fam_names = list(fam_scores.keys())
    k = len(fam_names)
    offdiag = [fam_corr[a][b] for i, a in enumerate(fam_names)
               for b in fam_names[i + 1:] if fam_corr[a][b] is not None]
    n_eff = None
    rho_bar = None
    if k >= 2 and offdiag:
        rho_bar = round(float(np.mean(offdiag)), 3)
        denom = 1.0 + (k - 1) * rho_bar
        if denom > 0:
            n_eff = round(k / denom, 2)
    return {
        "n_observations": int(n_obs * len(symbols)),
        "symbols": symbols,
        "agents": agent_meta,
        "agent_correlation": agent_corr,
        "family_correlation": fam_corr,
        "mean_pairwise_family_correlation": rho_bar,
        "effective_independent_families": n_eff,
        "declared_families": k,
        "interpretation": (
            "algorithmic diversity is not information diversity: 9 "
            "analysts on one OHLCV series are ~2 correlated evidence "
            "sources, and the estimate above quantifies it (spec P1-2). "
            "Adding agents without adding information sources does not "
            "add evidence."),
    }


# ---------------- explicit decision framework (spec P1-3) ----------------
# FROZEN decision rules. A verdict is a function of the recorded numbers
# under THESE constants - never a judgment call made after seeing the
# results, and never edited to turn a rejection into an acceptance.

VERDICT_RULES = {
    "min_closed_trades": 30,        # below this the sample cannot decide
    "oos_sharpe_retention_min": 0.5,  # OOS sharpe >= 50% of full-sample
    "mc_p5_total_return_min": 0.0,  # bootstrap p5 must stay above zero
}

MULTIPLE_TESTING_NOTE = (
    "Any verdict applies to the ONE frozen hypothesis recorded in its "
    "manifest. If several windows/symbols/variants were tried, this "
    "verdict is CONDITIONAL on that selection: report the number of "
    "variants tried alongside it, and do not present the best of N runs "
    "as an unbiased test (spec P1-3, multiple testing / selection bias).")


def _tier_for_source(source):
    """Map the config data source onto the audit module's data tiers.
    Only 'historical_research' data (a frozen, manifest-carrying dataset
    from the register) may support claims about market edge."""
    return {"simulator": "synthetic_experiment",
            "real": "real_exploratory_short"}.get(str(source or ""),
                                                  "synthetic_experiment")


def _stricten_rules(rules):
    """v1.6-closure (B3): caller overrides may only STRICTEN the frozen
    verdict rules, never weaken them. A lower bar than the frozen default
    is an explicit configuration error - the verdict framework must not
    be quietly loosened from a call site."""
    R = dict(VERDICT_RULES)
    for k, v in (rules or {}).items():
        if k not in R:
            raise ValueError(
                f"unknown verdict rule {k!r}; known: {sorted(R)}")
        if not _finite_number(v):
            raise ValueError(
                f"verdict rule {k}={v!r} is not a finite number")
        default = R[k]
        if v < default:
            raise ValueError(
                f"verdict rule {k}={v} weakens the frozen default "
                f"{default} - only strictening overrides are allowed")
        R[k] = v
    return R


def experiment_verdict(full=None, oos=None, mc=None,
                       tier="synthetic_experiment", rules=None):
    """accepted / rejected / inconclusive - with the deciding rule named.

    Order of evaluation (first match decides):
    1. data tier cannot support edge claims -> inconclusive;
    2. closed-trade sample too small, or the closed count is MISSING
       (fill events are NOT closed trades - v1.6-closure B2)
                                            -> inconclusive;
    3. buy-and-hold comparison MISSING or not a boolean, or any
       required metric is missing / non-finite / NaN / Inf
                                            -> inconclusive (B1: no
       missing evidence may silently count as passing);
    3b. does not beat costed buy-and-hold    -> rejected;
    4. OOS missing/invalid -> inconclusive; OOS collapse (sharpe <= 0 or
       < 50% of full-sample retention)       -> rejected / inconclusive;
    5. bootstrap p5 missing/invalid -> inconclusive; p5 <= 0 -> inconclusive;
    6. otherwise -> accepted (conditionally - see the multiple-testing
       note; acceptance is always provisional on the declared sample and
       frozen settings).

    v1.6-closure B3: `rules` may only STRICTEN the frozen defaults; a
    weakening override raises ValueError instead of being applied."""
    R = _stricten_rules(rules)
    full = full if isinstance(full, dict) else {}
    oos = oos if isinstance(oos, dict) else {}
    mc = mc if isinstance(mc, dict) else {}
    reasons = []

    if not DATA_TIERS.get(tier, {}).get("may_support_oos_claims", False):
        return {"decision": "inconclusive",
                "deciding_rule": "data_tier",
                "reasons": [f"data tier {tier!r} cannot support "
                            "out-of-sample edge claims "
                            f"({DATA_TIERS[tier]['note']})"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    # B2: the sample-size rule counts CLOSED ROUND TRIPS from the
    # portfolio ledger's trade-closed lifecycle records - never fill
    # events (a fill list doubles the sample and counts open legs).
    n_closed = full.get("n_closed_round_trips")
    if n_closed is None:
        return {"decision": "inconclusive",
                "deciding_rule": "closed_round_trips_unavailable",
                "reasons": ["closed round-trip count missing - the "
                            "sample-size rule cannot be evaluated on fill "
                            "events; the verdict refuses to treat a "
                            "missing closed-trade count as sufficient"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if not _finite_number(n_closed) or int(n_closed) < 0:
        return {"decision": "inconclusive",
                "deciding_rule": "closed_round_trips_invalid",
                "reasons": [f"closed round-trip count {n_closed!r} is not "
                            "a valid non-negative integer"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    n_closed = int(n_closed)
    if n_closed < R["min_closed_trades"]:
        return {"decision": "inconclusive",
                "deciding_rule": "min_closed_trades",
                "reasons": [f"{n_closed} closed round trips < "
                            f"{R['min_closed_trades']} - the sample "
                            "cannot distinguish edge from noise"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    # B1: the buy-and-hold comparison is MANDATORY - missing/None/non-
    # boolean evidence is inconclusive, never an implicit pass.
    bbh = (full or {}).get("beats_buy_hold")
    if not isinstance(bbh, bool):
        return {"decision": "inconclusive",
                "deciding_rule": "buy_hold_unavailable",
                "reasons": ["beats_buy_hold is missing or not a boolean - "
                            "an unevaluated baseline cannot support "
                            "acceptance"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if bbh is False:
        return {"decision": "rejected",
                "deciding_rule": "beats_buy_hold",
                "reasons": ["does not beat the costed buy-and-hold "
                            "baseline on the same window and costs"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    # B1: full-sample sharpe must be a finite number before any
    # retention comparison can mean anything.
    full_spb = full.get("sharpe_per_bar")
    if not _finite_number(full_spb):
        return {"decision": "inconclusive",
                "deciding_rule": "full_metrics_invalid",
                "reasons": [f"full-sample sharpe_per_bar {full_spb!r} is "
                            "missing or not a finite number"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    # B1: OOS evidence is mandatory and must be finite.
    oos_spb = oos.get("sharpe_per_bar")
    if "error" in oos or not oos or oos_spb is None:
        return {"decision": "inconclusive",
                "deciding_rule": "oos_unavailable",
                "reasons": ["out-of-sample result unavailable "
                            f"({oos.get('error', 'not enough data')})"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if not _finite_number(oos_spb):
        return {"decision": "inconclusive",
                "deciding_rule": "oos_invalid",
                "reasons": [f"out-of-sample sharpe_per_bar {oos_spb!r} is "
                            "not a finite number - a failed OOS computation "
                            "is not an implicit pass"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if oos_spb <= 0:
        return {"decision": "rejected",
                "deciding_rule": "oos_collapse",
                "reasons": [f"out-of-sample sharpe_per_bar {oos_spb} <= 0 "
                            "- in-sample performance did not survive"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if oos_spb < R["oos_sharpe_retention_min"] * full_spb:
        return {"decision": "inconclusive",
                "deciding_rule": "oos_retention",
                "reasons": [f"out-of-sample sharpe_per_bar {oos_spb} < "
                            f"{R['oos_sharpe_retention_min']}x in-sample "
                            f"{full_spb} - the signal did not clearly "
                            "persist out of sample"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    # B1: the Monte Carlo p5 is MANDATORY - a missing/NaN bootstrap is
    # inconclusive, never an implicit pass.
    mc_p5 = ((mc.get("total_return_pct") or {}) if isinstance(
        mc.get("total_return_pct"), dict) else {}).get("p5")
    if mc_p5 is None:
        return {"decision": "inconclusive",
                "deciding_rule": "mc_unavailable",
                "reasons": ["monte carlo p5 total return missing - the "
                            "robustness of the result was not established; "
                            "a failed bootstrap is not an implicit pass"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if not _finite_number(mc_p5):
        return {"decision": "inconclusive",
                "deciding_rule": "mc_invalid",
                "reasons": [f"monte carlo p5 total return {mc_p5!r} is not "
                            "a finite number"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}
    if mc_p5 <= R["mc_p5_total_return_min"]:
        return {"decision": "inconclusive",
                "deciding_rule": "mc_not_robust",
                "reasons": [f"bootstrap p5 total return {mc_p5}% <= "
                            f"{R['mc_p5_total_return_min']} - the result "
                            "is not robust to resampling"],
                "rules": R,
                "multiple_testing_note": MULTIPLE_TESTING_NOTE}

    return {"decision": "accepted",
            "deciding_rule": "all_rules_passed",
            "reasons": [f"beats costed buy-and-hold with {n_closed} "
                        "closed round trips, OOS retention above "
                        "threshold, bootstrap p5 above zero - ACCEPTANCE "
                        "IS PROVISIONAL on the frozen settings and the "
                        "single declared hypothesis"],
            "rules": R,
            "multiple_testing_note": MULTIPLE_TESTING_NOTE}


def run_research_suite(config, agents, frames, dataset=None):
    """Full suite on an isolated agent copy: baseline backtest + ablation
    + walk-forward + Monte Carlo + cost stress + regime breakdown +
    signal independence + data audit + an explicit verdict.

    v1.4: the Monte Carlo / walk-forward knobs come from the config file
    (mc_paths, mc_block, wf_folds) with the same defaults as before, so a
    deployment can trade resolution against runtime without touching code.

    v1.6-dev2: the suite ends in a DECISION (spec P1-3) - accepted /
    rejected / inconclusive under frozen rules - and carries the data
    audit + manifest of the exact frames it ran on (spec P0-2/P0-3), so
    the result is reproducible against the data it claims to have used.

    v1.6-closure (B4): `dataset` is an optional VERIFIED historical
    dataset (engine.data.dataset.load_historical_dataset) - when
    present the suite runs at the dataset's verified tier with its
    SAVED manifest (not a freshly built one) and stamps the result
    with the dataset identity, so nobody can present a simulator run
    as historical research (or vice versa)."""
    from .data.dataset import fresh_dataset_identity
    full = _run_backtest(agents, frames)
    tier = _tier_for_source(getattr(config, "source", "simulator"))
    if dataset and dataset.get("verified") and dataset.get("frames") \
            is frames:
        tier = dataset.get("tier", tier)
    wf = walk_forward(agents, frames,
                      n_folds=int(getattr(config, "wf_folds", 4)))
    mc = monte_carlo(full.get("equity_full") or [],
                     n=int(getattr(config, "mc_paths", 1000)),
                     block=int(getattr(config, "mc_block", 20)))
    full_summary = {"beats_buy_hold": (full.get("comparison") or {})
                    .get("beats_buy_hold"),
                    **_summary(full.get("strategy", {}),
                               full.get("n_trades", 0),
                               full.get("n_closed_round_trips"))}
    env = _research_identity(config, "research_suite", frames,
                             dataset=dataset)
    ds_manifest = env["dataset_manifest"]
    constraints = env["data_constraints"]
    manifest = experiment_manifest(config, "research_suite")
    verdict = experiment_verdict(full_summary,
                                 wf.get("out_of_sample") or {},
                                 mc, tier=tier)
    # DATA-05: the frozen verdict record binds the decision to the
    # exact config / dataset / code / cost model it was computed on.
    verdict_record = {
        "verdict": verdict,
        "hypothesis": "one frozen hypothesis declared before evaluation",
        "config_hash": manifest["config_hash"],
        "dataset_manifest_sha256": ds_manifest.get("manifest_sha256"),
        "semantics_version": SEMANTICS_VERSION,
        "code_version": manifest["code_version"],
        "cost_model": manifest["cost_model"],
        "cost_stress_ladder": list(COST_STRESS_LADDER),
        "variants_tested": 1,
        "multiple_testing_note": MULTIPLE_TESTING_NOTE,
        "closed_round_trips": full_summary.get("n_closed_round_trips"),
        "oos": wf.get("out_of_sample") or {},
        "walk_forward": {"n_folds": wf.get("n_folds"),
                         "embargo_bars": wf.get("embargo_bars")},
        "monte_carlo": mc,
        "cost_stress_ladder_note": ("cost-stress stages summarised in "
                                    "'cost_stress'; stress rungs are not "
                                    "calibrated execution estimates"),
        "verdict_rules": verdict.get("rules") or dict(VERDICT_RULES),
        "reason": "; ".join(verdict.get("reasons") or []),
    }
    result = {
        "mode": "research_suite",
        "manifest": manifest,
        "dataset": fresh_dataset_identity(dataset),
        "dataset_manifest": ds_manifest,
        "dataset_identity": env["dataset_identity"],
        "data_constraints": constraints,
        "data_audit": {"tier": tier,
                       "tier_policy": DATA_TIERS[tier],
                       "dataset_manifest": ds_manifest,
                       },
        "full_backtest": {"strategy": full.get("strategy", {}),
                          "buy_hold": full.get("buy_hold", {}),
                          "comparison": full.get("comparison", {}),
                          **_summary(full.get("strategy", {}),
                                     full.get("n_trades", 0),
                                     full.get("n_closed_round_trips"))},
        "ablation": ablation(agents, frames),
        "walk_forward": wf,
        "monte_carlo": mc,
        "cost_stress": cost_stress(agents, frames),
        "regime_breakdown": regime_breakdown(agents, frames),
        "asset_attribution": asset_attribution(agents, frames),
        "signal_independence": signal_independence(agents, frames),
        "verdict": verdict,
        "verdict_record": verdict_record,
    }
    return result


# ---------------- explicit mode contract (spec 5.8) ----------------
# Each mode runs ONLY the experiment its name states. The full suite is
# the explicit "research_suite" mode - never a silent default.

MODE_DESCRIPTIONS = {
    "out_of_sample": "IS/OOS timestamp split of one window (frozen thresholds, embargoed boundary)",
    "walk_forward": "rolling evaluation folds only (no fitting inside a fold; embargoed fold boundaries)",
    "monte_carlo": "stationary bootstrap of per-step strategy returns only",
    "ablation": "family ladder incl. a real trend-only baseline",
    "cost_stress": "replay with multiplied commission/slippage only",
    "regime_breakdown": "portfolio-conditioned regime slices only",
    "asset_attribution": "per-asset realized P&L + fees only",
    "signal_independence": "agent/family vote correlation + effective independent sources only",
    "data_audit": "per-symbol integrity audit + dataset manifest of the frames only",
    "research_suite": "runs ALL of the above (explicit only)",
}


def out_of_sample(agents, frames, split=0.7, embargo_bars=None):
    """IS/OOS split of one window by timestamp (spec 5.8). Thresholds are
    code constants frozen before this run; they are never tuned on OOS.

    v1.6-dev2 (spec P0-1): EMBARGO - the OOS segment starts
    `embargo_bars` AFTER the cut, so bars whose trade horizon straddles
    the boundary are evaluated by NEITHER side. The IS segment keeps its
    terminal liquidation (open positions are settled at IS end, v1.5
    spec 4.2) and the OOS run re-warms its indicators inside its own
    segment, so no indicator window or open trade crosses the split."""
    aligned, common = _align({s: df.copy() for s, df in frames.items()})
    n = len(common)
    if n < WARMUP + 60:
        return {"error": f"not enough bars ({n}) for an IS/OOS split"}
    cfg = agents["backtest"].config
    emb = _embargo_for(cfg, "oos_embargo_bars", embargo_bars)
    cut_i = int(n * float(split))
    oos_start = min(n, cut_i + emb)
    is_frames = {s: df.iloc[:cut_i] for s, df in aligned.items()}
    oos_frames = {s: df.iloc[oos_start:] for s, df in aligned.items()}
    r_is = _run_backtest(agents, is_frames)
    r_oos = _run_backtest(agents, oos_frames)
    return {"split_at": str(common[cut_i]),
            "embargo_bars": emb,
            "oos_eval_starts_at": str(common[oos_start]) if oos_start < n else None,
            "in_sample": _summary(r_is.get("strategy", {}),
                                  r_is.get("n_trades", 0),
                                  r_is.get("n_closed_round_trips")),
            "out_of_sample": _summary(r_oos.get("strategy", {}),
                                      r_oos.get("n_trades", 0),
                                      r_oos.get("n_closed_round_trips")),
            "note": "thresholds frozen before the run; never tuned on OOS; "
                    "embargo bars evaluated by neither side"}


def run_mode(mode, config, agents, frames, dataset=None):
    """Dispatch ONE named mode (spec 5.8). Unknown modes raise with the
    list of known modes and their descriptions.

    DATA-01: EVERY mode carries the Dataset Identity envelope
    (manifest + data_constraints + dataset_identity) - there is no code
    path that returns a research result without provenance."""
    if mode == "research_suite":
        return run_research_suite(config, agents, frames, dataset=dataset)

    def _envelope():
        return {"manifest": experiment_manifest(config, mode),
                **_research_identity(config, mode, frames,
                                     dataset=dataset)}

    if mode == "out_of_sample":
        out = _envelope()
        out["result"] = out_of_sample(agents, frames)
        return out
    if mode == "walk_forward":
        out = _envelope()
        out["result"] = walk_forward(
            agents, frames,
            n_folds=int(getattr(config, "wf_folds", 4)))
        return out
    if mode == "monte_carlo":
        out = _envelope()
        full = _run_backtest(agents, frames)
        out["result"] = monte_carlo(
            full.get("equity_full") or [],
            n=int(getattr(config, "mc_paths", 1000)),
            block=int(getattr(config, "mc_block", 20)))
        return out
    if mode == "ablation":
        out = _envelope()
        out["result"] = ablation(agents, frames)
        return out
    if mode == "cost_stress":
        out = _envelope()
        out["result"] = cost_stress(agents, frames)
        return out
    if mode == "regime_breakdown":
        out = _envelope()
        out["result"] = regime_breakdown(agents, frames)
        return out
    if mode == "asset_attribution":
        out = _envelope()
        out["result"] = asset_attribution(agents, frames)
        return out
    if mode == "signal_independence":
        out = _envelope()
        out["result"] = signal_independence(agents, frames)
        return out
    if mode == "data_audit":
        out = _envelope()
        tier = out["data_constraints"]["data_tier"]
        out["result"] = {"tier": tier,
                         "tier_policy": DATA_TIERS[tier],
                         "dataset_manifest": out["dataset_manifest"],
                         "data_constraints": out["data_constraints"],
                         "audit": audit_frames(frames)}
        return out
    raise ValueError("unknown research mode '%s'; known modes: %s"
                     % (mode, ", ".join(sorted(MODE_DESCRIPTIONS))))
