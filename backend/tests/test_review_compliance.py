"""Test suite v1.4: review-compliance tests for the external review's
remaining development sections.

Covers:
- Section 5: the unified analyzer contract on every analytical vote
  (agent_id, symbol, timeframe, bar_id, as_of, evidence, horizon,
  invalidation, data_quality, uncertainty, version, regime_context) and
  "abstain" as a first-class direction;
- Section 6: evidence fusion - abstentions excluded from family scores,
  conflict surfaced, signal_strength naming (uncalibrated, mirrored);
- Section 7.2 / acceptance #5: unified Trade ID + completed round trips;
- Section 8.1: extended metrics (expectancy, avg win/loss, duration,
  streaks, MAE/MFE, exposure, turnover) computed on completed trades;
- Table 7: cost stress sweep and regime breakdown;
- Section 9.1: bar metadata and DatetimeIndex preservation;
- Section 9.2: multi-timeframe context WITHOUT look-ahead (the forming
  HTF bucket is dropped);
- acceptance #2: the data-quality gate blocks NEW orders.

v1.5 updates (spec 4.3): the flip ledger is split into close+open records,
partial closes keep the SAME trade id, and the DQ gate reports
block_reasons instead of a single gate key.

v1.5.1 updates (spec P0-03/P0-07): the partial close is leg_closed=True
but trade_closed=False (the trade lifecycle is NOT complete); the family
quorum is FAIL-CLOSED - a signal without families_agreeing cannot pass on
the legacy 99 default; new regression test for the missing-quorum block.

Run (from repo root):  python -m pytest backend/tests/test_review_compliance.py -v
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
# v1.5.2-RC-03.2: explicit-metadata fixtures for the fail-closed gates.
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.agents.agent_05_data_quality import DataQualityAgent  # noqa: E402
from engine.agents.agent_06_feature_engineer import FeatureEngineerAgent  # noqa: E402
from engine.agents.agent_16_aggregator import SignalAggregatorAgent  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402
from engine.agents.agent_21_report import compute_metrics  # noqa: E402
from engine.research import cost_stress, regime_breakdown  # noqa: E402


def make_bus_config():
    return EventBus(), EngineConfig(persist_path="")


def bars_frame(prices):
    idx = pd.date_range("2026-01-01", periods=len(prices), freq="1min", tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def random_walk(n=400, seed=7, drift=0.0):
    rng = np.random.default_rng(seed)
    steps = rng.normal(drift, 0.004, n)
    return 100.0 * np.cumprod(1.0 + steps)


def make_cycle_ctx(engine, prices, i):
    df = bars_frame(prices)
    # v1.4: the timestamp index is KEPT (the pipeline preserves it now and
    # the session/HTF features depend on it).
    window = df.iloc[max(0, i - 399):i + 1]
    return {"agents": engine.agents, "cycle": i, "symbol": "TEST/USD",
            "time": str(df.index[i]), "bars": window,
            "bars_override": True, "bar_ts": str(df.index[i]),
            "replay": True, "votes": []}


@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


# --------------------------------------------- Section 5: analyzer contract

ANALYTICAL_IDS = {"trend", "momentum", "volatility", "volume", "pattern",
                  "mean_reversion", "sentiment", "anomaly", "regime",
                  "feature_engineer", "aggregator", "data_quality"}


def test_analyzer_contract_fields_on_every_vote(engine):
    """Section 5: every analytical output carries the interpretable
    contract fields: agent_id, symbol, timeframe, bar_id, as_of,
    evidence, horizon, data_quality, uncertainty, version."""
    ctx = make_cycle_ctx(engine, random_walk(400, seed=3), 399)
    engine.agents["orchestrator"].run(ctx)
    for v in ctx["votes"]:
        assert v["agent_id"] == v["agent"], f"{v['agent']}: agent_id missing"
        assert v["symbol"] == "TEST/USD", f"{v['agent']}: symbol missing"
        assert v["timeframe"] == "1m", f"{v['agent']}: timeframe missing"
        assert v["bar_id"] is not None, f"{v['agent']}: bar_id missing"
        assert v["as_of"] is not None, f"{v['agent']}: as_of missing"
        assert "evidence" in v, f"{v['agent']}: evidence missing"
        assert v["horizon"], f"{v['agent']}: horizon missing"
        assert v["data_quality"], f"{v['agent']}: data_quality missing"
        assert "uncertainty" in v, f"{v['agent']}: uncertainty missing"
        assert v["version"], f"{v['agent']}: version missing"


def test_evidence_carries_real_measurements(engine):
    """The evidence list is not a stub: the trend agent reports the actual
    SMA/ADX values it voted on."""
    ctx = make_cycle_ctx(engine, random_walk(400, seed=3), 399)
    engine.agents["orchestrator"].run(ctx)
    trend = next(v for v in ctx["votes"] if v["agent"] == "trend")
    metrics = {e["metric"] for e in trend["evidence"]}
    assert {"sma20", "sma50", "adx"} <= metrics
    sma50_e = next(e for e in trend["evidence"] if e["metric"] == "sma50")
    assert sma50_e["value"] == pytest.approx(ctx["features"]["sma50"])


def test_abstain_on_insufficient_history(engine):
    """acceptance #8 / Section 5: an analyst whose feature window is too
    short ABSTAINS with a reason instead of voting on synthetic zeros."""
    bus, config = make_bus_config()
    from engine.agents.agent_07_trend import TrendAgent
    t = TrendAgent(bus, config)
    out = t.process({"features": {"sma20": 1.0, "sma50": 1.0, "adx": 25,
                                  "sma50_slope": 0.0},
                     "feature_validity": {"sma50": False, "adx": True}})
    assert out["direction"] == "abstain"
    assert out.get("abstain_reason")
    out2 = t.process({"features": {"sma20": 1.0, "sma50": 1.0, "adx": 25,
                                   "sma50_slope": 0.0},
                      "feature_validity": {"sma50": True, "adx": True}})
    assert out2["direction"] != "abstain"


def test_abstain_is_first_class_in_run_decoration(engine):
    """The BaseAgent decoration fills abstain_reason automatically."""
    bus, config = make_bus_config()
    from engine.agents.agent_07_trend import TrendAgent
    t = TrendAgent(bus, config)
    out = t.run({"symbol": "X", "bar_ts": "2026-01-01T00:00:00+00:00",
                 "features": {}, "feature_validity": {},
                 "data_quality": {"status": "ok"}})
    assert out["direction"] == "abstain"
    assert out["abstain_reason"]
    assert out["version"]
    assert out["uncertainty"] == pytest.approx(1.0)


# ------------------------------- Section 6: evidence fusion and abstention

def test_abstain_votes_excluded_from_family_scores():
    """Section 6.1: an abstaining member does not dilute its family - the
    old behaviour divided by ALL members even when they had no evidence."""
    bus, config = make_bus_config()
    agg = SignalAggregatorAgent(bus, config)
    votes = [
        {"agent": "trend", "direction": "long", "strength": 1.0},
        {"agent": "momentum", "direction": "abstain", "strength": 0.0},
        {"agent": "sentiment", "direction": "abstain", "strength": 0.0},
    ]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["families"]["momentum_family"] == pytest.approx(1.0)
    assert out["direction"] == "long"
    assert out["n_abstained"] == 2 and out["n_voting"] == 1
    assert set(out["abstained"]) == {"momentum", "sentiment"}


def test_conflict_flag_when_families_oppose():
    """Section 6.1: opposing strong family scores are SURFACED, not hidden
    inside one average."""
    bus, config = make_bus_config()
    agg = SignalAggregatorAgent(bus, config)
    votes = [
        {"agent": "trend", "direction": "long", "strength": 0.9},
        {"agent": "mean_reversion", "direction": "short", "strength": 0.9},
    ]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["conflict"] is True
    neutral_votes = [{"agent": "trend", "direction": "long", "strength": 0.9},
                     {"agent": "pattern", "direction": "long", "strength": 0.5}]
    out2 = agg.process({"symbol": "X", "votes": neutral_votes})
    assert out2["conflict"] is False


def test_signal_strength_is_the_primary_fusion_key():
    """Section 6.3: confidence = abs(score) is agreement strength, NOT a
    probability. The primary key is signal_strength; the legacy key is
    mirrored and both are the uncalibrated abs(fusion_score)."""
    bus, config = make_bus_config()
    agg = SignalAggregatorAgent(bus, config)
    votes = [{"agent": "trend", "direction": "long", "strength": 0.8}]
    out = agg.process({"symbol": "X", "votes": votes})
    assert "signal_strength" in out and "fusion_score" in out
    assert out["signal_strength"] == pytest.approx(abs(out["fusion_score"]))
    assert out["confidence"] == out["signal_strength"]  # mirrored legacy key


def test_data_anomaly_does_not_damp_confusion():
    """v1.4: a DATA anomaly (impossible return for the bar's range) is
    routed to the quality gate instead of halving the vote's strength."""
    bus, config = make_bus_config()
    from engine.agents.agent_14_anomaly import AnomalyAgent
    an = AnomalyAgent(bus, config)
    df = bars_frame([100.0, 100.0])  # tiny range, impossible huge return
    out = an.process({"features": {"ret1": 0.2, "vol20": 0.001},
                      "bars": df,
                      "feature_validity": {"vol20": True}})
    assert out["anomaly"] is True
    assert out["anomaly_type"] == "data"
    assert out["confidence_damp"] is False
    # a shock whose bar range is consistent with the return still damps
    df2 = bars_frame([100.0, 200.0])
    df2.iloc[-1, df2.columns.get_loc("high")] = 240.0
    df2.iloc[-1, df2.columns.get_loc("low")] = 160.0
    out2 = an.process({"features": {"ret1": 0.2, "vol20": 0.001},
                       "bars": df2, "feature_validity": {"vol20": True}})
    assert out2["anomaly_type"] == "market_shock"
    assert out2["confidence_damp"] is True


def test_data_anomaly_keeps_signal_strength():
    """The aggregator halves strength only for MARKET shocks; a data
    anomaly must not silently distort the fusion output."""
    bus, config = make_bus_config()
    agg = SignalAggregatorAgent(bus, config)
    base = [{"agent": "trend", "direction": "long", "strength": 0.8}]
    out0 = agg.process({"symbol": "X", "votes": base})
    out_data = agg.process({"symbol": "X", "votes": base + [
        {"agent": "anomaly", "direction": "neutral", "strength": 0.0,
         "anomaly": 1, "anomaly_type": "data"}]} )
    out_shock = agg.process({"symbol": "X", "votes": base + [
        {"agent": "anomaly", "direction": "neutral", "strength": 0.0,
         "anomaly": 1, "anomaly_type": "market_shock"}]} )
    assert out_data["signal_strength"] == out0["signal_strength"]
    assert out_shock["signal_strength"] == pytest.approx(
        out0["signal_strength"] * 0.5)


# -------------------------- Section 7.2 / acceptance #5: trade lifecycle

def test_unified_trade_id_and_completed_round_trip():
    """v1.5 (spec 4.3) + v1.5.1 (spec P0-07): every open gets a Trade ID;
    the closing leg is its own "close" ledger record with the whole round
    trip (entry, duration, MAE/MFE, allocated fees). A PARTIAL close keeps
    the SAME trade id - and per spec P0-07 it is leg_closed=True but
    trade_closed=False: the execution leg closed, the TRADE LIFECYCLE did
    not. Only the final close (net position zero) sets trade_closed=True,
    and only an overflow past zero opens a new trade."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 1.0, "time": "t1", "cycle": 10})
    assert pf.trades[-1]["kind"] == "open"
    # partial close: its own close record, same trade id, position stays open
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 4.0, "price": 110.0,
                   "commission": 1.0, "time": "t2", "cycle": 20})
    closing = pf.trades[-1]
    assert closing["kind"] == "close"
    assert closing["trade_id"] == "T0001"
    # v1.5.1 (spec P0-07): the LEG is closed but the TRADE is still open
    assert closing["leg_closed"] is True
    assert closing["trade_closed"] is False
    assert closing["closed"] is False
    assert closing["remaining_qty"] == pytest.approx(6.0)
    assert closing["realized_pnl"] == pytest.approx(40.0)
    assert closing["commission"] == pytest.approx(1.0)   # whole fee on this leg
    assert pf.positions["X"]["qty"] == pytest.approx(6.0)
    assert pf.positions["X"]["trade_id"] == "T0001"      # SAME trade id
    # final close completes the round trip (trade_closed=True, P0-07)
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 6.0, "price": 105.0,
                   "commission": 1.0, "time": "t3", "cycle": 30})
    closing = pf.trades[-1]
    assert closing["trade_closed"] is True
    assert closing["leg_closed"] is True
    assert closing["trade_id"] == "T0001"
    assert closing["entry_price"] == pytest.approx(100.0)
    assert closing["duration_bars"] == 20
    assert closing["exit_time"] == "t3"
    # a NEW open after the close starts a NEW trade id
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 5.0, "price": 106.0,
                   "commission": 0.0, "time": "t4", "cycle": 31})
    assert pf.trades[-1]["kind"] == "open"
    assert pf.trades[-1]["trade_id"] == "T0002"


def test_mae_mfe_tracked_from_bar_extremes(engine):
    """Section 7.1: MAE/MFE use the bar's high/low against the average
    entry - close-only tracking would miss the wicks."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 0.0, "cycle": 1})
    df = bars_frame([100.0] * 2)
    df.iloc[-1, df.columns.get_loc("high")] = 110.0
    df.iloc[-1, df.columns.get_loc("low")] = 90.0
    pf.process({"symbol": "X", "bars": df, "cycle": 2, "time": "t"})
    pos = pf.positions["X"]
    assert pos["mfe"] == pytest.approx(0.10)
    assert pos["mae"] == pytest.approx(-0.10)
    pts = pf.equity_curve[-1]
    assert "gross" in pts  # exposure recorded on the equity point


# ---------------------------------- Section 8.1: extended metrics

def test_extended_metrics_on_completed_trades():
    """acceptance #5: win rate / expectancy / PF measured on COMPLETED
    round trips grouped by Trade ID, not on individual fills."""
    trades = [
        # round trip 1: win net +90 (entry + two partial exits)
        {"trade_id": "T0001", "realized_pnl": 50.0, "commission": 5.0,
         "qty": 10.0, "price": 100.0},
        {"trade_id": "T0001", "realized_pnl": 50.0, "commission": 5.0,
         "qty": 10.0, "price": 105.0,
         "closed": True, "duration_bars": 45, "mae_pct": -0.02,
         "mfe_pct": 0.05},
        # round trip 2: loss net -60
        {"trade_id": "T0002", "realized_pnl": -55.0, "commission": 5.0,
         "qty": 10.0, "price": 100.0,
         "closed": True, "duration_bars": 10, "mae_pct": -0.04,
         "mfe_pct": 0.01},
    ]
    equity = [100000.0, 100050.0, 100040.0, 99990.0]
    m = compute_metrics(equity, trades, 98280.0,
                        equity_points=[{"gross": 0.0}, {"gross": 1000.0},
                                       {"gross": 1000.0}, {"gross": 0.0}])
    assert m["win_rate_basis"] == "completed_trades"
    assert m["n_completed_trades"] == 2
    assert m["win_rate_pct"] == pytest.approx(50.0)
    assert m["expectancy"] == pytest.approx((90.0 - 60.0) / 2, abs=1e-6)
    assert m["avg_win"] == pytest.approx(90.0)
    assert m["avg_loss"] == pytest.approx(-60.0)
    assert m["avg_duration_bars"] == pytest.approx(27.5)
    assert m["max_consecutive_wins"] == 1
    assert m["max_consecutive_losses"] == 1
    assert m["avg_mae_pct"] == pytest.approx(-3.0)   # (-2 + -4)/2
    assert m["avg_mfe_pct"] == pytest.approx(3.0)    # (5 + 1)/2
    assert m["exposure_pct"] == pytest.approx(50.0)
    assert m["turnover_x"] > 0


def test_metrics_fallback_to_fills_without_trade_ids():
    """Legacy records without a Trade ID keep the fill-level basis, so
    v1.3 behaviour and reports are unchanged."""
    trades = [{"realized_pnl": 100.0, "commission": 10.0},
              {"realized_pnl": -100.0, "commission": 10.0},
              {"realized_pnl": 50.0, "commission": 5.0}]
    equity = [100000.0, 100010.0, 99990.0, 100045.0]
    m = compute_metrics(equity, trades, 98280.0)
    assert m["win_rate_basis"] == "fills"
    assert m["win_rate_pct"] == pytest.approx(100 * 2 / 3, abs=0.01)
    assert m["profit_factor"] == pytest.approx(135.0 / 110.0, abs=1e-3)


def test_backtest_reports_extended_metrics(engine):
    """The shared-portfolio backtest output carries the extended fields."""
    frames = {"AAA": bars_frame(random_walk(260, seed=5))}
    out = engine.agents["backtest"].process(
        {"mode": "backtest", "symbols": frames, "agents": engine.agents})
    st = out["strategy"]
    for key in ("expectancy", "n_completed_trades", "win_rate_basis",
                "avg_duration_bars", "max_consecutive_losses",
                "avg_mae_pct", "avg_mfe_pct", "exposure_pct", "turnover_x"):
        assert key in st, f"missing extended metric {key}"
    assert out["regime_log"], "regime log missing from backtest output"


# ------------------------------------------- Table 7: robustness tests

def test_cost_multiplier_scales_costs():
    config = EngineConfig(persist_path="")
    base = config.cost_for("BTC/USD")
    config.cost_multiplier = 2.0
    assert config.cost_for("BTC/USD") == pytest.approx((base[0] * 2, base[1] * 2))
    config.cost_multiplier = 1.0
    assert config.cost_for("BTC/USD") == pytest.approx(base)


def test_cost_stress_sweep_restores_config(engine):
    """Table 7 Cost Stress: the same backtest at 1x/1.5x/2x costs; the
    config multiplier is restored afterwards."""
    frames = {"AAA": bars_frame(random_walk(260, seed=5))}
    res = cost_stress(engine.agents, frames)
    assert [s["cost_multiplier"] for s in res["stages"]] == [1.0, 1.5, 2.0, 4.0, 8.0]
    assert engine.agents["backtest"].config.cost_multiplier == 1.0
    # doubled costs can never IMPROVE the total return: every fill pays more
    r0 = res["stages"][0]["total_return_pct"]
    r2 = res["stages"][-1]["total_return_pct"]
    assert r2 <= r0 + 1e-9


def test_regime_breakdown_buckets_per_symbol(engine):
    """Table 7 Regime Breakdown: per-symbol per-regime buckets with counts,
    cumulative return and hit ratio."""
    frames = {"AAA": bars_frame(random_walk(260, seed=5))}
    res = regime_breakdown(engine.agents, frames)
    assert "AAA" in res["per_symbol"] and res["per_symbol"]["AAA"]
    for label, row in res["per_symbol"]["AAA"].items():
        assert row["n_bars"] > 0
        assert 0.0 <= row["hit_ratio_pct"] <= 100.0
        assert "cumulative_return_pct" in row and "mean_return_bps" in row


# --------------------------- Section 9.1: bar metadata / data model

def test_bar_meta_on_data_feed(engine):
    """Section 9.1: every bar reports symbol/venue/timeframe/timezone/
    is_final/volume_type - tick volume is never read as base volume."""
    ctx = make_cycle_ctx(engine, random_walk(400, seed=3), 399)
    engine.agents["orchestrator"].run(ctx)
    meta = engine.agents["data_feed"].last_output["bar_meta"]
    assert meta["symbol"] == "TEST/USD"
    assert meta["timeframe"] == "1m"
    assert meta["timezone"] == "UTC"
    assert meta["is_final"] is True
    # TEST/USD has no configured asset class -> volume type is unknown;
    # a class-mapped symbol carries its class volume type
    assert meta["volume_type"] == "unknown"
    assert engine.agents["data_feed"].config.volume_type_for("EUR/USD") == "tick_volume"
    assert engine.agents["data_feed"].config.volume_type_for("BTC/USD") == "base_volume"


def test_data_quality_preserves_datetimeindex():
    """v1.4 bugfix: the quality gate no longer resets a DatetimeIndex -
    session-anchored VWAP and the multi-timeframe context depend on it."""
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    df = bars_frame(random_walk(60, seed=3))
    ctx = {"bars": df.copy()}
    dq.process(ctx)
    assert isinstance(ctx["bars"].index, pd.DatetimeIndex)


# --------------------------- Section 9.2: multi-timeframe, no look-ahead

def test_htf_context_uses_completed_buckets_only():
    """Section 9.2: the forming higher-timeframe bucket is DROPPED. Changing
    the LAST bar's close must NOT change the HTF features (no leak of the
    future close into the context)."""
    bus, config = make_bus_config()
    fe = FeatureEngineerAgent(bus, config)
    # 500 1-min bars of a steady uptrend -> 33 COMPLETED 15m buckets
    prices = list(np.linspace(100, 130, 500))
    df = bars_frame(prices)
    ctx1 = {"bars": df.copy()}
    fe.process(ctx1)
    assert ctx1["feature_validity"]["htf15"] is True
    assert ctx1["features"]["htf15_trend"] == 1.0
    # mutate ONLY the last (incomplete bucket's) bar close
    df2 = df.copy()
    df2.iloc[-1, df2.columns.get_loc("close")] = 1.0
    df2.iloc[-1, df2.columns.get_loc("high")] = 1.0
    df2.iloc[-1, df2.columns.get_loc("low")] = 0.5
    df2.iloc[-1, df2.columns.get_loc("open")] = 0.8
    ctx2 = {"bars": df2}
    fe.process(ctx2)
    assert ctx2["features"]["htf15_trend"] == ctx1["features"]["htf15_trend"]
    assert ctx2["features"]["htf15_rsi"] == ctx1["features"]["htf15_rsi"]
    assert ctx2["features"]["htf1h_trend"] == ctx1["features"]["htf1h_trend"]


def test_htf_invalid_without_datetime_index():
    """Non-datetime index (defensive path): HTF context is flagged invalid
    instead of silently computing nonsense."""
    bus, config = make_bus_config()
    fe = FeatureEngineerAgent(bus, config)
    prices = list(np.linspace(100, 130, 300))
    df = bars_frame(prices).reset_index(drop=True)
    ctx = {"bars": df}
    fe.process(ctx)
    assert ctx["feature_validity"]["htf15"] is False
    assert ctx["feature_validity"]["htf1h"] is False


def test_feature_validity_reported(engine):
    """The feature engineer reports per-feature validity, and a full
    history window validates every core feature."""
    ctx = make_cycle_ctx(engine, random_walk(400, seed=3), 399)
    engine.agents["feature_engineer"].process(ctx)
    v = ctx["feature_validity"]
    for key in ("sma50", "rsi", "macd", "zscore", "vwap", "vol20", "htf15"):
        assert key in v
        assert v[key] is True, f"{key} should be valid on 400 bars"


# --------------------------------- acceptance #2: data-quality gate

def test_data_quality_gate_blocks_new_orders():
    """Degraded data must BLOCK new exposure (risk-reducing orders already
    passed before the gate and still work)."""
    bus, config = make_bus_config()
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    df = bars_frame([100.0, 100.5])
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": df,
           "execution_mode": "simulator",
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "signal_strength": 0.9},
           "data_quality": {"ok": False, "status": "degraded", "issues": {}}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "data_quality_blocked" in out["block_reasons"]
    assert "blocked" in out["reason"]


def test_clean_data_still_allows_orders():
    """The gate only fires on degraded/empty: clean data with a strong
    signal still sizes an order.
    v1.5.1 (spec P0-03/T36): the signal must carry its quorum evidence -
    a missing families_agreeing is fail-closed and blocks the entry."""
    bus, config = make_bus_config()
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    df = bars_frame([100.0, 100.5])
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": df,
           "execution_mode": "simulator",
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "signal_strength": 0.9,
                      "families_agreeing": 2},
           "data_quality": {"ok": True, "status": "ok", "issues": {}}}
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["kind"] == "target"


def test_missing_families_agreeing_is_fail_closed():
    """v1.5.1 (spec P0-03/T36): a signal without families_agreeing must
    NOT pass on the legacy 99 default - missing quorum evidence blocks
    the new entry."""
    bus, config = make_bus_config()
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([100.0, 100.5]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "signal_strength": 0.9},
           "data_quality": {"ok": True, "status": "ok", "issues": {}}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "family_quorum_missing" in out["block_reasons"]


def test_risk_manager_reads_signal_strength_not_probability():
    """The risk manager consumes signal_strength; a legacy signal dict with
    only "confidence" still works (API compatibility).
    v1.5.1: it must also carry families_agreeing (fail-closed quorum,
    spec P0-03/T36)."""
    bus, config = make_bus_config()
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    df = bars_frame([100.0, 100.5])
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": df,
           "execution_mode": "simulator",
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9,
                      "families_agreeing": 2},
           "data_quality": {"ok": True, "status": "ok", "issues": {}}}
    out = rm.process(ctx)
    assert out["order"] is not None


def test_execution_fill_carries_cycle_for_duration():
    """The fill record carries the cycle so the portfolio can compute the
    trade's duration in bars."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    df = bars_frame([100.0, 101.0])
    ex.pending["X"] = {"kind": "target", "symbol": "X", "side": "buy",
                       "qty": 10.0, "ref_price": 100.0, "stop_dist": 0.02,
                       "signal_ts": "old"}
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": df,
           "execution_mode": "simulator",
           "data_quality_contract": eligible_contract(),
           "cycle": 42, "time": "t", "bar_ts": "new"}
    out = ex.process(ctx)
    assert out["filled"] is True
    assert pf.trades[-1]["cycle"] == 42
    assert pf.trades[-1]["trade_id"] == "T0001"
