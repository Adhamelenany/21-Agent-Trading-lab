"""Test suite v1.2: indicator units, aggregator invariants, risk guards,
enforced stop-loss, breaker flattening + persistence, per-asset-class
costs, next-bar-open execution, metric annualization, and the adversarial
random-walk test.

The random-walk test is the falsification test the project was missing:
a system that shapes noise into confident signals fails it. It asserts on
sharpe_per_bar (annualization-independent) - v1.1 asserted on a Sharpe
annualized with the wrong factor, so the falsification test itself used
a broken metric.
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
from engine.indicators import sma, ema, rsi, macd, bollinger, atr, adx, stochastic, obv, vwap, zscore  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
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
               "bars_override": True, "votes": []}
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
    assert out["score"] == pytest.approx(0.5)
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
    assert out["score"] == pytest.approx(0.1)
    assert out["direction"] == "neutral"


def test_all_neutral_is_zero():
    agg = _agg()
    neutral_agents = ("trend", "momentum", "sentiment", "mean_reversion",
                      "pattern", "volume", "volatility")
    votes = [{"agent": a, "direction": "neutral", "strength": 0.0}
             for a in neutral_agents]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["score"] == 0.0 and out["direction"] == "neutral"
    assert out["confidence"] == 0.0


def test_anomaly_halves_confidence():
    agg = _agg()
    votes = [{"agent": "trend", "direction": "long", "strength": 0.5}]
    out = agg.process({"symbol": "X", "votes": votes})
    out2 = agg.process({"symbol": "X", "votes": votes + [
        {"agent": "anomaly", "direction": "neutral", "strength": 0.0, "anomaly": 1}]})
    assert out2["confidence"] == pytest.approx(out["confidence"] * 0.5)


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
    """v1.2: the 2-sigma promise is enforced - when price crosses the stop
    anchored at entry, the risk manager emits a full close order."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 95.0           # below the stop
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "bars": bars_frame([95.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}  # consensus still long!
    out = rm.process(ctx)
    assert out.get("stop") is True
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(50.0)


def test_regime_hints_cover_families():
    """v1.2: the aggregator weights families by hints[fam]; the old hints
    only carried agent names, so family weights were silently always 1.0."""
    bus, config = make_bus_config()
    reg = RegimeAgent(bus, config)
    feats = {"vol_pct": 0.5, "sma50_slope": 0.002}
    out = reg.process({"features": feats})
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
    ctx = {"agents": {"portfolio": pf}, "symbol": "D",
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "gross exposure cap" in out["reason"]


def test_sizing_respects_per_trade_risk():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    rm = RiskManagerAgent(bus, config)
    vol = 0.02  # 2-sigma stop distance = 4% of price
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "bars": bars_frame([100.0]),
           "features": {"vol20": vol},
           "signal": {"direction": "long", "confidence": 1.0}}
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
            "agents": {"portfolio": pf}, "order_result": {"order": order},
            "time": "t1"}
    out1 = ex.process(ctx1)
    assert out1.get("queued") is True and out1.get("filled") is False
    assert pf.cash == config.initial_capital          # nothing filled yet
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 102.0]),
            "agents": {"portfolio": pf}, "order_result": {}, "time": "t2"}
    out2 = ex.process(ctx2)
    assert out2.get("filled") is True
    assert out2["fill_price"] == pytest.approx(102.0 + 102.0 * config.slippage_bps / 10000.0)
    assert out2["fill_bar"] == "next_open"
    assert pf.cash < config.initial_capital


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


# ------------------------------------------- adversarial random-walk test

@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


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
            "agents": {"portfolio": pf}, "time": "t2"}
    out = ex.process(ctxY)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions["Y"]["qty"] == pytest.approx(30.0)
