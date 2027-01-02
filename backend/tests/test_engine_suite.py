"""Test suite v1.3: indicator units, aggregator invariants, risk guards,
enforced stop-loss, breaker flattening + persistence, per-asset-class
costs, next-bar-open execution, metric annualization, and the adversarial
random-walk test.

v1.3 additions (Research Integrity Release): the new-candle guard, strict
next-bar execution, intrabar stop triggering, exposure cap allowing
risk-reducing orders, net-of-commission trade metrics, per-asset-class
annualization calendars, the hardened data-quality gate, the shared
multi-asset portfolio backtest, the ablation/walk-forward/Monte Carlo
research suite, and the real-news sentiment agent.

v1.4 additions (Review Compliance): the suite reads the renamed fusion
keys (fusion_score), the regime test passes feature_validity, and the
sentiment replay test asserts the new v1.4 ABSTAIN behaviour (no more
price-proxy votes dressed up as sentiment).

v1.5 updates (spec 4.7/4.8/4.2): stop-loss tests now assert the SAME-BAR
intrabar stop fill by the execution agent (touched -> stop level, gap ->
open, with the stop slippage multiplier); the backtest equity curve gains
the terminal liquidation point; the candle guard runs the two-phase cycle
(fill + decide per symbol); and the ablation baseline_trend_only stage is
a REAL trading policy (spec 4.8).

v1.5.1 updates (spec P0-02/P0-03): legacy sizing/cap signals now carry
their families_agreeing evidence (fail-closed quorum, P0-03/T36); the
de-risk test asserts the NEW staged-decision contract - a reverse under
an active entry gate is CLAMPED to flat (P0-02/T32).

Run (from repo root):  python -m pytest backend/tests/test_engine_suite.py -v
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
# v1.5.2-RC-03.2 (spec P1-06): the execution-phase tests provide the
# EXPLICIT metadata the fail-closed gates require - no implicit upgrades.
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402
from engine.indicators import (sma, ema, rsi, macd, bollinger, atr, adx,  # noqa: E402
                               stochastic, obv, vwap, vwap_session, zscore)
from engine.pipeline import build_engine  # noqa: E402
from engine.agents.agent_05_data_quality import DataQualityAgent  # noqa: E402
from engine.agents.agent_15_regime import RegimeAgent  # noqa: E402
from engine.agents.agent_16_aggregator import SignalAggregatorAgent  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402
from engine.agents.agent_21_report import compute_metrics  # noqa: E402


# ---------------------------------------------------------------- helpers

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


def run_pipeline_signals(engine, prices, warmup=150):
    """Replay the live orchestrator chain over injected bars; collect signals."""
    df = bars_frame(prices)
    directions = []
    for i in range(warmup, len(df)):
        window = df.iloc[max(0, i - 399):i + 1].reset_index(drop=True)
        ctx = {"agents": engine.agents, "cycle": i, "symbol": "TEST/USD",
               "time": str(df.index[i]), "bars": window,
               "bars_override": True, "replay": True, "votes": []}
        engine.agents["orchestrator"].run(ctx)
        sig = ctx.get("signal") or {}
        directions.append(sig.get("direction", "neutral"))
    return directions


# ---------------------------------------------------- indicator unit tests

def test_sma_constant_series():
    s = pd.Series([5.0] * 60)
    assert (sma(s, 20).dropna() == 5.0).all()


def test_ema_converges():
    s = pd.Series([5.0] * 100)
    assert abs(ema(s, 12).iloc[-1] - 5.0) < 1e-9


def test_rsi_bounds_and_pins():
    up = pd.Series(np.arange(1, 101, dtype=float))          # monotonic up
    dn = pd.Series(np.arange(101, 1, -1, dtype=float))      # monotonic down
    assert rsi(up).iloc[-1] > 95
    assert rsi(dn).iloc[-1] < 5
    flat = pd.Series([10.0] * 50)
    # pinned behavior: a flat series has no down-moves -> rs division by zero
    # is handled by fillna(50) instead of NaN silently propagating downstream.
    assert rsi(flat).iloc[-1] == 50.0
    for s in (up, dn, flat):
        assert ((rsi(s) >= 0) & (rsi(s) <= 100)).all()


def test_macd_flat_is_zero():
    s = pd.Series([7.0] * 100)
    line, sig, hist = macd(s)
    assert abs(hist.iloc[-1]) < 1e-9


def test_bollinger_mid_is_sma():
    rng = np.random.default_rng(1)
    s = pd.Series(100 + rng.normal(0, 1, 100).cumsum())
    up, mid, lo = bollinger(s)
    assert np.allclose(mid.dropna(), sma(s, 20).dropna())
    assert (up.dropna() >= mid.dropna()).all() and (lo.dropna() <= mid.dropna()).all()


def test_atr_positive_adx_bounded_stoch_bounded():
    rng = np.random.default_rng(2)
    df = bars_frame(100 + rng.normal(0, 1, 120).cumsum())
    assert (atr(df) > 0).all()
    a, pdi, mdi = adx(df)
    assert ((a >= 0) & (a <= 100)).all()
    st = stochastic(df)
    assert ((st >= 0) & (st <= 100)).all()


def test_obv_matches_cumsum():
    prices = [10, 11, 10.5, 11, 12]
    df = bars_frame(prices)
    expected = np.sign(np.diff([10] + prices)) * 1000.0
    assert np.allclose(obv(df).values, np.cumsum(expected))


def test_vwap_constant_price():
    df = bars_frame([50.0] * 40)
    assert abs(vwap(df).iloc[-1] - 50.0) < 1e-9


def test_vwap_session_resets_at_day_boundary():
    """v1.3: session-anchored VWAP must reset each calendar day, not run a
    rolling 30-bar window across sessions."""
    idx = pd.date_range("2026-01-01 23:50", periods=30, freq="1min", tz="UTC")
    # 10 bars on day 1 (23:50-23:59) at 50, 20 bars on day 2 (00:00-00:19) at 100
    prices = [50.0] * 10 + [100.0] * 20
    df = pd.DataFrame({"open": prices, "high": prices, "low": prices,
                       "close": prices, "volume": 1000.0}, index=idx)
    vs = vwap_session(df)
    # on day 2 the session VWAP must reflect ONLY day-2 bars (100.0),
    # while the rolling vwap still mixes in day-1 prices (< 100)
    assert abs(vs.iloc[-1] - 100.0) < 1e-9
    assert vwap(df).iloc[-1] < 100.0


def test_zscore_flat_is_zero():
    s = pd.Series([3.0] * 150)
    assert abs(zscore(s, 100).iloc[-1]) < 1e-9


# ------------------------------------------------- aggregator invariants

def _agg():
    bus, config = make_bus_config()
    return SignalAggregatorAgent(bus, config)


def test_neutral_modifiers_do_not_dilute():
    """regime/anomaly are modifiers: a single trend vote must pass through
    undiluted (the old denominator divided by ALL weights)."""
    agg = _agg()
    ctx = {"symbol": "X", "votes": [
        {"agent": "trend", "direction": "long", "strength": 0.5},
        {"agent": "regime", "direction": "neutral", "strength": 0.0, "hints": {}},
        {"agent": "anomaly", "direction": "neutral", "strength": 0.0},
    ]}
    out = agg.process(ctx)
    assert out["fusion_score"] == pytest.approx(0.5)
    assert out["direction"] == "long"


def test_correlated_votes_average_inside_family():
    """trend long 0.6 + momentum short 0.4 average to 0.1 inside the
    momentum family -> below the 0.12 threshold -> neutral, NOT a 1.0 vote."""
    agg = _agg()
    ctx = {"symbol": "X", "votes": [
        {"agent": "trend", "direction": "long", "strength": 0.6},
        {"agent": "momentum", "direction": "short", "strength": 0.4},
    ]}
    out = agg.process(ctx)
    assert out["fusion_score"] == pytest.approx(0.1)
    assert out["direction"] == "neutral"


def test_all_neutral_is_zero():
    agg = _agg()
    neutral_agents = ("trend", "momentum", "sentiment", "mean_reversion",
                      "pattern", "volume", "volatility")
    votes = [{"agent": a, "direction": "neutral", "strength": 0.0}
             for a in neutral_agents]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["fusion_score"] == 0.0 and out["direction"] == "neutral"
    assert out["confidence"] == 0.0


def test_anomaly_halves_confidence():
    agg = _agg()
    votes = [{"agent": "trend", "direction": "long", "strength": 0.5}]
    out = agg.process({"symbol": "X", "votes": votes})
    out2 = agg.process({"symbol": "X", "votes": votes + [
        {"agent": "anomaly", "direction": "neutral", "strength": 0.0, "anomaly": 1}]})
    assert out2["confidence"] == pytest.approx(out["confidence"] * 0.5)


def test_enabled_families_restrict_voting():
    """v1.3 ablation hook: only the enabled families vote; an empty set
    yields a zero score even with strong votes present."""
    agg = _agg()
    votes = [
        {"agent": "trend", "direction": "long", "strength": 0.9},
        {"agent": "mean_reversion", "direction": "short", "strength": 0.9},
    ]
    agg.enabled_families = set()
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["fusion_score"] == 0.0 and out["direction"] == "neutral"
    agg.enabled_families = {"reversion_family"}
    out2 = agg.process({"symbol": "X", "votes": votes})
    assert out2["fusion_score"] < 0 and out2["direction"] == "short"
    agg.enabled_families = None
    out3 = agg.process({"symbol": "X", "votes": votes})
    assert out3["fusion_score"] == pytest.approx(0.0)  # momentum + reversion cancel


# ------------------------------------------------------- risk guards

def test_drawdown_circuit_breaker_flattens():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 50.0
    pf.positions["X"] = {"qty": 100.0, "avg": 100.0}
    pf.last_price["X"] = 100.0          # equity 10050 -> peak
    pf.peak_equity = pf.equity_value()  # simulate process() having run
    assert pf.breaker_active is False
    pf.last_price["X"] = 80.0           # equity 8050 = -20% -> trip
    assert pf.breaker_active is True
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([80.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out.get("breaker") is True
    # v1.2: the breaker FLATTENS instead of silently gating -
    assert out["order"] is not None
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(100.0)


def test_stop_loss_closes_position():
    """v1.5 (spec 4.7): the 2-sigma promise is enforced INSIDE the bar -
    when the bar touches the stop anchored at entry, the execution agent
    closes the position the SAME bar at the stop (with stop slippage).
    The old trigger-at-close/fill-next-open path left a full bar of extra
    exposure and could fill optimistically after a rebound."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 95.0           # below the stop at the close
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=1, freq="1min", tz="UTC")
    bar = pd.DataFrame({"open": [96.5], "high": [96.8], "low": [95.0],
                        "close": [95.0], "volume": [1000.0]}, index=idx)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bars": bar, "time": "t"})
    stop = out.get("intrabar_stop")
    assert stop is not None and stop["filled"] is True
    assert stop["intrabar_stop"] == "stop"      # touched below the open
    assert stop["side"] == "sell"
    assert stop["qty"] == pytest.approx(50.0)
    _, slip_bps = config.cost_for("X")
    expected = 96.0 * (1 - slip_bps * config.stop_slippage_mult / 10000.0)
    assert stop["fill_price"] == pytest.approx(expected)
    assert pf.positions.get("X") is None        # closed the SAME bar


def test_stop_triggers_on_intrabar_low_not_only_close():
    """v1.5: a stop touched on the bar's LOW is filled even when the bar
    CLOSED back above the stop - the close-only check missed it entirely,
    and the v1.3 trigger path filled it a bar later at a rebound price."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 97.0
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=1, freq="1min", tz="UTC")
    bar = pd.DataFrame({"open": [97.0], "high": [98.0], "low": [95.5],
                        "close": [97.0], "volume": [1000.0]}, index=idx)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bars": bar, "time": "t"})
    stop = out.get("intrabar_stop")
    assert stop is not None
    assert stop["side"] == "sell" and stop["qty"] == pytest.approx(50.0)
    assert stop["intrabar_stop"] == "stop"      # wick trigger, not a gap
    assert stop["fill_price"] <= 96.0           # never better than the stop
    assert pf.positions.get("X") is None


def test_stop_gap_flag_when_open_breaches_stop():
    """v1.5: an open gapped straight through the stop fills at the OPEN
    (the worst executable price), never at the fictive stop level."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 90.0
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=1, freq="1min", tz="UTC")
    bar = pd.DataFrame({"open": [90.0], "high": [91.0], "low": [89.0],
                        "close": [90.0], "volume": [1000.0]}, index=idx)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bars": bar, "time": "t"})
    stop = out.get("intrabar_stop")
    assert stop is not None
    assert stop["intrabar_stop"] == "gap_through"
    assert stop["fill_price"] == pytest.approx(
        90.0 * (1 - config.cost_for("X")[1] * config.stop_slippage_mult / 10000.0))
    assert stop["fill_price"] < 96.0
    assert pf.positions.get("X") is None


def test_regime_hints_cover_families():
    """v1.2: the aggregator weights families by hints[fam]; the old hints
    only carried agent names, so family weights were silently always 1.0."""
    bus, config = make_bus_config()
    reg = RegimeAgent(bus, config)
    feats = {"vol_pct": 0.5, "sma50_slope": 0.002}
    val = {"vol20": True, "sma50_slope": True}
    out = reg.process({"features": feats, "feature_validity": val})
    for fam in ("momentum_family", "reversion_family", "flow_family"):
        assert fam in out["hints"]
    assert "anomaly" not in out["hints"]  # anomaly is a modifier, not a weight


def test_costs_per_asset_class():
    config = EngineConfig(persist_path="")
    assert config.cost_for("BTC/USD") == (10.0, 4.0)
    assert config.cost_for("AAPL") == (1.0, 2.0)
    assert config.cost_for("EUR/USD") == (0.0, 0.5)
    # unknown symbol falls back to the global defaults
    assert config.cost_for("X") == (config.commission_bps, config.slippage_bps)


def test_metrics_annualization_matches_bar_frequency():
    """v1.2: per-bar returns must be annualized with sqrt(bars_per_year).
    0.3% per-bar vol -> ~94% annualized on 1-minute bars (98280 bars/yr),
    NOT the 4.8% the old sqrt(252) factor implied."""
    rng = np.random.default_rng(3)
    rets = rng.normal(0.0002, 0.003, 500)
    equity = list(100000.0 * np.cumprod(1.0 + rets))
    m = compute_metrics(equity, [], bars_per_year=98280.0)
    assert m["annualized_on"] == "98280 bars/year"
    assert m["volatility_pct"] > 50.0
    assert m["sharpe"] == pytest.approx(
        m["sharpe_per_bar"] * np.sqrt(98280.0), rel=1e-3)
    # the old code's number would have been ~19.75x smaller
    assert m["sharpe"] > m["sharpe_per_bar"] * 100


def test_calendar_annualization_per_asset_class():
    """v1.3: annualization follows the instrument's OWN calendar. The old
    equity-session factor understated BTC vol by sqrt(525600/98280) ~ 2.31x
    and FX vol by ~1.95x."""
    config = EngineConfig(persist_path="")
    assert config.bars_per_year_for("BTC/USD") == pytest.approx(525600.0)
    assert config.bars_per_year_for("AAPL") == pytest.approx(98280.0)
    assert config.bars_per_year_for("EUR/USD") == pytest.approx(374400.0)
    # portfolio factor = the SMALLEST (equity curve lives on the common timeline)
    assert config.bars_per_year_portfolio() == pytest.approx(98280.0)


def test_profit_factor_and_win_rate_are_net_of_fees():
    """v1.3: trade metrics are NET of commissions. Gross would say PF=1.5
    and 66.7% wins; the fees change the answer and the metrics must show it."""
    trades = [
        {"realized_pnl": 100.0, "commission": 10.0},
        {"realized_pnl": -100.0, "commission": 10.0},
        {"realized_pnl": 50.0, "commission": 5.0},
    ]
    equity = [100000.0, 100010.0, 99990.0, 100045.0]
    m = compute_metrics(equity, trades, 98280.0)
    # net: +90, -110, +45 -> PF = 135/110
    assert m["profit_factor"] == pytest.approx(135.0 / 110.0, abs=1e-3)
    assert m["win_rate_pct"] == pytest.approx(100 * 2 / 3, abs=0.01)
    assert m["total_commission"] == 25.0


def test_stop_anchored_on_fill():
    """An entry fill carrying stop_dist anchors a stop_price in the
    position: long at fill*(1-stop_dist), short at fill*(1+stop_dist)."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 0.0, "stop_dist": 0.04})
    assert pf.positions["X"]["stop_price"] == pytest.approx(100.0 * 0.96)
    pf.apply_fill({"symbol": "Y", "side": "sell", "qty": 10.0, "price": 50.0,
                   "commission": 0.0, "stop_dist": 0.04})
    assert pf.positions["Y"]["stop_price"] == pytest.approx(50.0 * 1.04)


def test_breaker_latch_persists(tmp_path):
    """v1.2: a tripped breaker survives a restart - restarting no longer
    re-arms trading in the middle of a drawdown."""
    config = EngineConfig(persist_path=str(tmp_path / "state.json"))
    engine = build_engine(config)
    engine.agents["portfolio"].breaker_tripped = True
    engine.save_state()
    engine2 = build_engine(config)
    assert engine2.agents["portfolio"].breaker_tripped is True


def test_gross_exposure_cap_blocks_new_orders():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    # three symbols whose gross notional already exceeds the 75% cap:
    # equity = 750, cap = 562.5, gross = 750 -> no room for anything new
    for s in ("A", "B", "C"):
        pf.positions[s] = {"qty": 250.0, "avg": 1.0}
        pf.last_price[s] = 1.0
    pf.last_price["D"] = 1.0
    pf.peak_equity = pf.equity_value()    # no drawdown in this scenario
    rm = RiskManagerAgent(bus, config)
    # v1.5.1 (spec P0-03/T36): the signal must carry its quorum evidence -
    # a missing families_agreeing is fail-closed and blocks before the cap.
    ctx = {"agents": {"portfolio": pf}, "symbol": "D",
           "execution_mode": "simulator",
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9,
                      "families_agreeing": 2}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "gross exposure cap" in out["reason"]


def test_exposure_cap_allows_risk_reducing_orders():
    """v1.3: over the cap, a REDUCING order must still pass. The old
    room <= threshold -> None logic refused ANY order once gross exceeded
    the cap - including the de-risking order that was most needed - so
    losses stayed locked in at the worst moment.
    v1.5.1 (spec P0-02/T32): a reverse under an active entry gate is
    CLAMPED to flat - the long closes fully, no opposite short opens."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    for s in ("A", "B", "C"):
        pf.positions[s] = {"qty": 250.0, "avg": 1.0}
        pf.last_price[s] = 1.0
    # X long 300 @ 1.0: equity 1050, cap 75% = 787.5 -> gross already over
    pf.positions["X"] = {"qty": 300.0, "avg": 1.0}
    pf.last_price["X"] = 1.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "short", "confidence": 0.9,
                      "families_agreeing": 1}}   # quorum fails -> gate active
    out = rm.process(ctx)
    assert out["order"] is not None           # de-risking always allowed
    assert out["action"] == "CLOSE"
    assert out["order"]["qty"] == 300.0       # the whole long closes
    assert out["order"]["side"] == "sell"
    assert out["allow_reverse"] is False


def test_gross_exposure_clamp_is_the_addable_room():
    """v1.9.2 (review P1-3): the gross room is the ADDABLE headroom
    (cap - gross). The old formula (cap - gross + cur_notional) counted
    the symbol's open position twice and approved a target
    cur_notional ABOVE the account's cap - the paper/live broker's own
    independent check would then have refused the risk manager's
    approved order (gate/broker divergence)."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 300.0
    # X long 100 @1.0 + Y long 600 @1.0 -> equity 1000, gross 700,
    # cap 75% = 750 -> the TRUE addable headroom for X is 50 (the old
    # double-counting formula claimed 150 and approved a 250 target)
    pf.positions["X"] = {"qty": 100.0, "avg": 1.0}
    pf.positions["Y"] = {"qty": 600.0, "avg": 1.0}
    pf.last_price["X"] = 1.0
    pf.last_price["Y"] = 1.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9,
                      "families_agreeing": 2}}
    out = rm.process(ctx)
    assert out["action"] == "INCREASE"
    # the approved target lands EXACTLY at the cap: 150 on X + 600 on
    # Y = 750 = 0.75 * equity (the old formula approved 250 -> 850)
    assert out["approved_target"] == pytest.approx(150.0)
    assert out["order"]["qty"] == pytest.approx(150.0)
    # the REVERSE clamp runs the same fixed room math: a strong short
    # signal on X is clamped to -150, never to the old -250
    ctx2 = dict(ctx, signal={"direction": "short", "confidence": 0.9,
                             "families_agreeing": 2})
    out2 = rm.process(ctx2)
    assert out2["action"] == "REVERSE"
    assert out2["approved_target"] == pytest.approx(-150.0)
    assert out2["order"]["side"] == "sell"


def test_sizing_respects_per_trade_risk():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    rm = RiskManagerAgent(bus, config)
    vol = 0.02  # 2-sigma stop distance = 4% of price
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([100.0]),
           "features": {"vol20": vol},
           "signal": {"direction": "long", "confidence": 1.0,
                      "families_agreeing": 2}}   # v1.5.1: fail-closed quorum
    out = rm.process(ctx)
    qty = out["order"]["qty"]
    notional = qty * 100.0
    # risk budget: 1% of equity lost at a 4% adverse move -> 25% notional,
    # capped by max_position_pct = 25% -> exactly 25000 here
    assert notional <= pf.equity * config.max_position_pct + 1e-6
    assert notional <= pf.equity * config.risk_per_trade / (2 * vol) * 1.0 + 1e-6


# --------------------------------------------- next-bar-open execution

def test_execution_queues_then_fills_at_next_open():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    order = {"symbol": "X", "side": "buy", "qty": 10.0, "ref_price": 100.0}
    ctx1 = {"symbol": "X", "bars": bars_frame([100.0]),
            "execution_mode": "simulator",
            "data_quality_contract": eligible_contract(),
            "agents": {"portfolio": pf}, "order_result": {"order": order},
            "time": "t1"}
    out1 = ex.process(ctx1)
    assert out1.get("queued") is True and out1.get("filled") is False
    assert pf.cash == config.initial_capital          # nothing filled yet
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 102.0]),
            "execution_mode": "simulator",
            "data_quality_contract": eligible_contract(),
            "agents": {"portfolio": pf}, "order_result": {}, "time": "t2"}
    out2 = ex.process(ctx2)
    assert out2.get("filled") is True
    assert out2["fill_price"] == pytest.approx(102.0 + 102.0 * config.slippage_bps / 10000.0)
    assert out2["fill_bar"] == "next_open"
    assert pf.cash < config.initial_capital


def test_execution_refuses_same_bar_fill():
    """v1.3: an order queued on candle N must NOT fill at candle N's own
    open - the old engine ran ~40 cycles per candle and could fill at a
    price that existed BEFORE the signal. Execution now compares the
    order's signal timestamp with the current bar timestamp and waits."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ts = "2026-01-01 00:01:00+00:00"
    ctx = {"symbol": "X", "bars": bars_frame([100.0, 101.0]),
           "execution_mode": "simulator",
           "data_quality_contract": eligible_contract(),
           "agents": {"portfolio": pf}, "time": "t", "bar_ts": ts}
    ex.pending["X"] = {"kind": "target", "symbol": "X", "side": "buy",
                       "qty": 10.0, "ref_price": 100.0, "signal_ts": ts}
    out = ex.process(ctx)
    assert out["filled"] is False
    assert "NEW candle" in out["reason"]
    assert "X" in ex.pending                        # still queued
    assert pf.cash == config.initial_capital        # nothing filled
    # a genuinely NEW bar fills normally
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 101.0, 102.0]),
            "execution_mode": "simulator",
            "data_quality_contract": eligible_contract(),
            "agents": {"portfolio": pf}, "time": "t2",
            "bar_ts": "2026-01-01 00:02:00+00:00"}
    out2 = ex.process(ctx2)
    assert out2["filled"] is True
    assert pf.cash < config.initial_capital


def test_stop_order_fills_with_extra_slippage():
    """v1.3: a triggered stop is a market order - it pays the spread
    (stop_slippage_mult x normal slippage)."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell",
                       "qty": 10.0, "stop": True, "stop_gap": False}
    pf.positions["X"] = {"qty": 10.0, "avg": 100.0}
    pf.last_price["X"] = 100.0
    ctx = {"symbol": "X", "bars": bars_frame([100.0, 95.0]),
           "execution_mode": "simulator",
           "data_quality_contract": eligible_contract(),
           "agents": {"portfolio": pf}, "time": "t"}
    out = ex.process(ctx)
    assert out["filled"] is True and out["stop_order"] is True
    expected_slip = config.slippage_bps * config.stop_slippage_mult
    assert out["fill_price"] == pytest.approx(95.0 - 95.0 * expected_slip / 10000.0)


# ------------------------------------------------------------ persistence

def test_state_persists_and_reloads(tmp_path):
    config = EngineConfig(persist_path=str(tmp_path / "state.json"))
    engine = build_engine(config)
    for _ in range(5):
        engine.run_cycle()
    engine.save_state()
    pf_before = engine.agents["portfolio"]
    engine2 = build_engine(config)
    assert engine2.cycle == engine.cycle
    pf2 = engine2.agents["portfolio"]
    assert pf2.cash == pytest.approx(pf_before.cash)
    assert set(pf2.positions) == set(pf_before.positions)


def test_one_equity_point_per_cycle():
    """v1.3: the portfolio records ONE equity point per cycle even though
    process() runs once per symbol. The old code recorded 3 points with
    identical timestamps per cycle and compute_metrics treated them as
    evenly spaced returns - corrupting Sharpe/volatility."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    df = bars_frame([100.0, 101.0])
    for cycle in (1, 2):
        for sym in ("A", "B", "C"):
            pf.process({"symbol": sym, "bars": df, "cycle": cycle,
                        "time": f"t{cycle}"})
    assert [p.get("cycle") for p in pf.equity_curve] == [1, 2]


# --------------------------------------------------------- data quality

def test_data_quality_flags_structural_violations():
    """v1.3: impossible OHLC bars, non-positive prices and bad volume are
    detected (and the impossible/non-positive rows dropped) - the old gate
    only dropped NaN closes and let analysts vote on broken data."""
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=4, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": [10.0, 10.0, 10.0, 10.0],
        "high": [11.0, 9.0, 11.0, 11.0],     # row 1: high < open/close
        "low": [9.0, 8.0, 12.0, -2.0],       # row 2: low > close (row 3 has a bad price instead)
        "close": [10.5, 10.5, 10.5, -1.0],   # row 3: non-positive
        "volume": [100.0, 100.0, -5.0, 100.0]},
        index=idx)
    ctx = {"bars": df}
    out = dq.process(ctx)
    assert out["issues"]["ohlc_violations"] == 2
    assert out["issues"]["bad_prices"] == 1
    assert out["issues"]["bad_volume"] == 1
    assert ctx["bars"].shape[0] == 1          # only the clean first row survives
    assert ctx["data_quality"]["ok"] is False


def test_data_quality_flags_duplicates_and_staleness():
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.to_datetime(["2026-01-01 00:00", "2026-01-01 00:01",
                          "2026-01-01 00:01", "2026-01-01 00:03"], utc=True)
    df = pd.DataFrame({"open": [1.0] * 4, "high": [1.1] * 4,
                       "low": [0.9] * 4, "close": [1.0] * 4,
                       "volume": [100.0] * 4}, index=idx)
    out = dq.process({"bars": df})
    assert out["issues"]["duplicate_ts"] == 1      # deduplicated, keep last
    assert out["rows_out"] == 3


def test_data_quality_reports_gaps_without_dropping():
    """Sessions genuinely gap; gaps are REPORTED, never silently dropped."""
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.to_datetime(["2026-01-01 00:00", "2026-01-01 00:01",
                          "2026-01-01 00:10", "2026-01-01 00:11"], utc=True)
    df = pd.DataFrame({"open": [1.0] * 4, "high": [1.1] * 4,
                       "low": [0.9] * 4, "close": [1.0] * 4,
                       "volume": [100.0] * 4}, index=idx)
    out = dq.process({"bars": df})
    assert out["issues"]["time_gaps"] == 1
    assert out["rows_out"] == 4


# ------------------------------------------- v1.3 shared-portfolio backtest

@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


def test_portfolio_backtest_uses_one_shared_capital(engine):
    """v1.3: all symbols run on ONE portfolio (shared cash, one risk
    manager, one execution queue) on their common timeline - the old code
    gave every symbol its own fresh 100k account, which tested three
    separate strategies, not a portfolio."""
    frames = {"AAA": bars_frame(random_walk(230, seed=5)),
              "BBB": bars_frame(random_walk(230, seed=9))}
    out = engine.agents["backtest"].process(
        {"mode": "backtest", "symbols": frames, "agents": engine.agents})
    assert out["shared_portfolio"] is True
    assert out["symbols"] == ["AAA", "BBB"]
    assert set(out["per_symbol_signals"]) == {"AAA", "BBB"}
    steps = out["bars"] - out["warmup"]
    # ONE point per timestamp + the v1.5 TERMINAL point after the forced
    # liquidation (spec 4.2: metrics must reflect the settlement)
    assert len(out["equity_full"]) == steps + 1
    assert "forced_liquidations" in out


# ------------------------------------------- adversarial random-walk test

def test_random_walk_does_not_print_money(engine):
    """Falsification test: on a pure random walk the live pipeline must not
    produce a strongly positive equity curve. Seeds are fixed, so this is
    deterministic; bounds are generous to stay robust to minor refactors.
    Asserts on sharpe_per_bar so the test cannot be gamed or broken by the
    annualization factor (v1.1 asserted on a Sharpe annualized wrong)."""
    prices = random_walk(400, seed=7, drift=0.0)
    dirs = run_pipeline_signals(engine, prices)
    neutral = dirs.count("neutral") / len(dirs)

    bt = engine.agents["backtest"]
    df = bars_frame(prices)
    out = bt.process({"mode": "backtest", "symbol": "RW/USD", "bars": df,
                      "agents": engine.agents})
    spb = out["strategy"]["sharpe_per_bar"]
    # Engine must NOT look like it discovered alpha in pure noise:
    assert spb < 0.05, f"per-bar sharpe {spb} on a random walk - signals shape noise"
    print(f"\n[random-walk] neutral={neutral:.0%} sharpe_per_bar={spb} "
          f"sharpe_annualized={out['strategy']['sharpe']} "
          f"mix={out['signal_mix']} trades={out['n_trades']}")


def test_trending_series_produces_more_directional_signals(engine):
    """Contrast check: the same pipeline on a strongly drifting series must
    emit MORE directional (non-neutral) signals than on the random walk -
    otherwise it cannot tell signal from noise at all."""
    trend = random_walk(400, seed=11, drift=0.0015)
    dirs = run_pipeline_signals(engine, trend)
    non_neutral = 1 - dirs.count("neutral") / len(dirs)
    rw = random_walk(400, seed=7, drift=0.0)
    dirs_rw = run_pipeline_signals(engine, rw)
    non_neutral_rw = 1 - dirs_rw.count("neutral") / len(dirs_rw)
    print(f"\n[contrast] trend non-neutral={non_neutral:.0%} "
          f"random-walk non-neutral={non_neutral_rw:.0%}")
    assert non_neutral > non_neutral_rw, (
        "pipeline emits as many directional signals on noise as on a trend")


def test_simulator_fat_tails_and_vol_clustering():
    """v1.2: the simulator is no longer Gaussian-constant-sigma. t(6) tails
    (kurtosis above 3) and GARCH clustering (autocorrelated squared
    returns) mean the anomaly filter and the high-volatility regime are
    actually reachable and testable offline. A 6000-step direct loop of
    the simulator's own innovation/GARCH functions gives a stable estimate
    (the heavy tails make 400-sample estimates swing wildly)."""
    from engine.data.simulator import MarketSimulator, GARCH_ALPHA, GARCH_BETA, GARCH_OMEGA, GARCH_VOL0
    rng = np.random.default_rng(99)
    vol = GARCH_VOL0
    shocks = np.empty(6000)
    for i in range(6000):
        shocks[i] = vol * MarketSimulator._std_t(rng)
        vol = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shocks[i] ** 2
                            + GARCH_BETA * vol ** 2))
    rets = shocks  # drift is negligible for these statistics
    kurt = float(((rets - rets.mean()) ** 4).mean() / (rets.var() ** 2))
    assert kurt > 4.0, f"kurtosis {kurt:.2f} - simulator looks Gaussian still"
    sq = rets ** 2
    ac = float(np.corrcoef(sq[1:], sq[:-1])[0, 1])
    assert ac > 0.10, f"squared-return autocorr {ac:.3f} - no vol clustering"
    print(f"\n[simulator] kurtosis={kurt:.2f} sq-acorr(1)={ac:.3f}")


def test_stale_orders_reconciled_at_fill():
    """v1.2: queued orders are stale by one fill (the risk manager runs
    before the same cycle's fill). Execution reconciles them against the
    CURRENT position - filling a stale close for a flipped position once
    opened an unintended doubled position on the wrong side."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ctx = {"symbol": "X", "bars": bars_frame([100.0]),
           "execution_mode": "simulator",
           "data_quality_contract": eligible_contract(),
           "agents": {"portfolio": pf}, "time": "t"}

    # stale close for a long 50, but the position is already flat -> skipped
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is False and "flat" in out["reason"]
    assert pf.positions.get("X") is None

    # stale close vs a shrunk long 20 -> clamped to the real size
    pf.positions["X"] = {"qty": 20.0, "avg": 100.0}
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions.get("X") is None

    # target order recomputes delta against the current position:
    # target +30 vs actual +50 -> sell 20, not buy 30
    pf.positions["Y"] = {"qty": 50.0, "avg": 100.0}
    pf.last_price["Y"] = 100.0
    ex.pending["Y"] = {"kind": "target", "symbol": "Y", "side": "buy", "qty": 30.0}
    ctxY = {"symbol": "Y", "bars": bars_frame([100.0]),
            "execution_mode": "simulator",
            "data_quality_contract": eligible_contract(),
            "agents": {"portfolio": pf}, "time": "t2"}
    out = ex.process(ctxY)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions["Y"]["qty"] == pytest.approx(30.0)


# ------------------------------------- v1.3 new-candle guard (engine loop)

def test_candle_guard_runs_pipeline_once_per_candle():
    """v1.3: run_cycle fetches each symbol's bars once and only runs the
    pipeline when the last bar's timestamp was never processed. The old
    loop re-analysed the SAME candle every 1.5 s (~40 duplicate cycles per
    1-minute bar), issuing duplicate orders against stale next-opens."""
    eng = build_engine(EngineConfig(persist_path="",
                                    dq_time_anchor="2026-01-01T01:00:00+00:00"))
    df = bars_frame([100.0] * 60)
    feed = eng.agents["data_feed"]

    def fixed(ctx):
        ctx["bars"] = df.tail(400)
        # RC-03.2: the stub declares the SAME envelope facts the real feed
        # adapter declares - identity + provenance + finality + the OWNED
        # attempt-conflict declaration (never a missing-metadata
        # implicit upgrade).
        return {"agent": "data_feed", "source": "fixed",
                "last_bar_ts": str(df.index[-1]),
                "bar_meta": {"symbol": ctx.get("symbol"), "timeframe": "1m",
                             "timestamp": str(df.index[-1]),
                             "is_final": True,
                             "attempt_conflict":
                                 feed._attempt_conflict_envelope(
                                     df, "fixed",
                                     symbol=ctx.get("symbol"),
                                     timeframe="1m")}}

    feed.process = fixed
    runs0 = eng.agents["orchestrator"].runs
    eng.run_cycle()
    # v1.5: the orchestrator runs TWICE per symbol (fill phase at the open
    # + decide phase at the close) - spec 4.7's separable timeline
    assert eng.agents["orchestrator"].runs == runs0 + 2 * len(eng.config.symbols)
    runs1 = eng.agents["orchestrator"].runs   # after the first cycle
    eng.run_cycle()   # SAME candle timestamps -> nothing re-analysed
    assert eng.agents["orchestrator"].runs == runs1   # guard skipped everything
    assert eng.cycles_skipped == 1
    assert eng.cycles_run == 1


def test_engine_marks_all_positions_to_market_before_cycle():
    """v1.3: mark_to_market re-prices every position BEFORE the pipelines
    run, so risk sizing/cap/VaR/breaker see the current bar's prices."""
    eng = build_engine(EngineConfig(persist_path="",
                                    dq_time_anchor="2026-01-01T01:00:00+00:00"))
    df = bars_frame([100.0] * 60)
    feed = eng.agents["data_feed"]

    def fixed_stub(ctx):
        ctx["bars"] = df.tail(400)
        return {"agent": "data_feed", "source": "fixed",
                "last_bar_ts": str(df.index[-1]),
                "bar_meta": {"symbol": ctx.get("symbol"), "timeframe": "1m",
                             "timestamp": str(df.index[-1]),
                             "is_final": True,
                             "attempt_conflict":
                                 feed._attempt_conflict_envelope(
                                     df, "fixed",
                                     symbol=ctx.get("symbol"),
                                     timeframe="1m")}}

    feed.process = fixed_stub
    pf = eng.agents["portfolio"]
    pf.positions["AAPL"] = {"qty": 10.0, "avg": 90.0}
    pf.last_price["AAPL"] = 90.0
    eng.run_cycle()
    assert pf.last_price["AAPL"] == pytest.approx(100.0)
    assert pf.peak_equity == pytest.approx(pf.equity_value())


# -------------------------------------- v1.3 research validation lab

def test_ablation_builds_system_up_family_by_family(engine):
    from engine.research import ablation
    frames = {"AAA": bars_frame(random_walk(260, seed=21))}
    results = ablation(engine.agents, frames)
    assert [r["stage"] for r in results] == [
        "baseline_trend_only", "plus_momentum_family", "plus_reversion_family",
        "plus_flow_family", "full_system"]
    # v1.5 (spec 4.8): the baseline is a REAL trend-only policy that
    # trades - the old zero-family "baseline" was a no-trade control
    assert results[0]["n_trades"] > 0
    assert results[0]["classification"] == "baseline"
    # the aggregator's families setting must be restored afterwards
    assert engine.agents["aggregator"].enabled_families is None


def test_walk_forward_out_of_sample_folds(engine):
    from engine.research import walk_forward
    frames = {"AAA": bars_frame(random_walk(300, seed=23))}
    res = walk_forward(engine.agents, frames, n_folds=3)
    assert res["n_folds"] == 3
    assert len(res["folds"]) == 3
    assert "out_of_sample" in res
    # folds are contiguous and non-overlapping
    assert res["folds"][0]["bars"] + res["folds"][1]["bars"] + res["folds"][2]["bars"] == 300 - 150


def test_monte_carlo_drawdown_distribution(engine):
    from engine.research import monte_carlo
    rng = np.random.default_rng(4)
    eq = list(100000.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.004, 300)))
    mc = monte_carlo(eq, n=200)
    assert mc["n_paths"] == 200
    # drawdowns are negative and the p5 (worst 5%) is worse than the median
    assert mc["max_drawdown_pct"]["p50"] < 0
    assert mc["max_drawdown_pct"]["p5"] <= mc["max_drawdown_pct"]["p50"]


def test_engine_backtest_is_isolated_from_live_state(engine):
    """v1.3: run_backtest deep-copies the agents - the replay must not
    pollute the LIVE portfolio, and must not hold the engine lock."""
    pf = engine.agents["portfolio"]
    cash_before, trades_before = pf.cash, len(pf.trades)
    out = engine.run_backtest(bars=230)
    assert pf.cash == pytest.approx(cash_before)
    assert len(pf.trades) == trades_before   # replay never touched live state
    assert out["portfolio"]["shared_portfolio"] is True
    assert engine.backtest_status()["running"] is False  # lock was never held


# -------------------------------------- v1.3 real-news sentiment agent

def test_news_lexicon_scoring_is_deterministic():
    from engine.data.newsfeed import NewsFeed
    sc = NewsFeed.score([
        {"title": "Company reports record profits, beats estimates"},
        {"title": "Shares plunge as probe into losses widens"},
        {"title": "Stocks trade flat ahead of the meeting"},
    ])
    assert sc["positive"] == 1 and sc["negative"] == 1 and sc["neutral"] == 1
    assert sc["n"] == 3
    assert -1.0 <= sc["avg"] <= 1.0


def test_sentiment_replay_mode_never_touches_network(engine):
    """v1.3: in replay/backtest the sentiment agent must NOT fetch news
    (today's headlines on historical bars = look-ahead leak).
    v1.4 (review Section 12): without a real, timestamped news source the
    agent ABSTAINS entirely instead of dressing a price return up as
    sentiment - the old price fallback was a third momentum analyst."""
    sent = engine.agents["sentiment"]
    out = sent.process({"symbol": "TEST/USD", "bars_override": True,
                        "features": {"ret20": 0.05, "vol20": 0.01}})
    assert out["direction"] == "abstain"
    assert out["source"] == "none"
    assert "NOT sentiment" in out["note"]
    assert out.get("abstain_reason")


def test_sentiment_uses_real_headlines_when_available():
    from engine.agents.agent_13_sentiment import SentimentAgent
    bus, config = make_bus_config()
    sent = SentimentAgent(bus, config)
    sent.news.get_headlines = lambda sym: [
        {"title": "Profits surge to record high, company beats estimates"},
        {"title": "Revenue growth accelerates on strong demand"},
        {"title": "Analysts upgrade the stock to bullish on gains"},
        {"title": "Shares rally as earnings top forecasts again"},
    ]
    out = sent.process({"symbol": "TEST/USD",
                        "features": {"ret20": -0.05, "vol20": 0.01}})
    # the price proxy would say SHORT here; real news must win
    assert out["source"] == "news_rss"
    assert out["direction"] == "long"
    assert out["n_headlines"] == 4


def test_report_agent_uses_symbol_calendar():
    bus, config = make_bus_config()
    from engine.agents.agent_21_report import ReportAgent
    rep = ReportAgent(bus, config)
    eq = [100000.0, 100001.0, 100002.0]
    out_sym = rep.process({"equity": eq, "symbol": "BTC/USD"})
    out_pf = rep.process({"equity": eq})
    assert out_sym["metrics"]["annualized_on"].startswith("525600")
    assert out_pf["metrics"]["annualized_on"].startswith("98280")
