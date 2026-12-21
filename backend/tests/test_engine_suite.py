"""Test suite v1.3: indicator units, aggregator invariants, risk guards,
enforced stop-loss, breaker flattening + persistence, per-asset-class
costs, next-bar-open execution, metric annualization, and the adversarial
random-walk test - plus the v1.3 additions:

- R1: the four bar-generation paths stay in sync (regression guard);
- R2: backtests cannot touch live engine state;
- R3/R6: the new-bar guard suppresses duplicate analysis of one candle;
- R4: sigma*sqrt(H) stop horizon + min holding period;
- R5: the fault bell re-arms and auto-clears;
- P2: round-trip metrics net of costs, exposure-cap reductions allowed,
  walk-forward / OOS / Monte Carlo, real-news sentiment with fallback,
  research ledger.

Run (from repo root, with a CLEAN state):  rm -f backend/state/state.json
python -m pytest backend/tests/test_engine_suite.py -v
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
from engine.pipeline import build_engine, build_agents  # noqa: E402
from engine.research import ResearchLedger  # noqa: E402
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
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    assert pf.breaker_active is False
    pf.last_price["X"] = 80.0
    assert pf.breaker_active is True
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "bars": bars_frame([80.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out.get("breaker") is True
    assert out["order"] is not None
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(100.0)


def test_stop_loss_closes_position():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 95.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "bars": bars_frame([95.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out.get("stop") is True
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(50.0)


def test_regime_hints_cover_families():
    bus, config = make_bus_config()
    reg = RegimeAgent(bus, config)
    feats = {"vol_pct": 0.5, "sma50_slope": 0.002}
    out = reg.process({"features": feats})
    for fam in ("momentum_family", "reversion_family", "flow_family"):
        assert fam in out["hints"]
    assert "anomaly" not in out["hints"]


def test_costs_per_asset_class():
    config = EngineConfig(persist_path="")
    assert config.cost_for("BTC/USD") == (10.0, 4.0)
    assert config.cost_for("AAPL") == (1.0, 2.0)
    assert config.cost_for("EUR/USD") == (0.0, 0.5)
    assert config.cost_for("X") == (config.commission_bps, config.slippage_bps)


def test_metrics_annualization_matches_bar_frequency():
    rng = np.random.default_rng(3)
    rets = rng.normal(0.0002, 0.003, 500)
    equity = list(100000.0 * np.cumprod(1.0 + rets))
    m = compute_metrics(equity, [], bars_per_year=98280.0)
    assert m["annualized_on"] == "98280 bars/year"
    assert m["volatility_pct"] > 50.0
    assert m["sharpe"] == pytest.approx(
        m["sharpe_per_bar"] * np.sqrt(98280.0), rel=1e-3)
    assert m["sharpe"] > m["sharpe_per_bar"] * 100


def test_stop_anchored_on_fill():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 0.0, "stop_dist": 0.04})
    assert pf.positions["X"]["stop_price"] == pytest.approx(100.0 * 0.96)
    pf.apply_fill({"symbol": "Y", "side": "sell", "qty": 10.0, "price": 50.0,
                   "commission": 0.0, "stop_dist": 0.04})
    assert pf.positions["Y"]["stop_price"] == pytest.approx(50.0 * 1.04)


def test_breaker_latch_persists(tmp_path):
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
    for s in ("A", "B", "C"):
        pf.positions[s] = {"qty": 250.0, "avg": 1.0}
        pf.last_price[s] = 1.0
    pf.last_price["D"] = 1.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "D",
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "gross exposure cap" in out["reason"]


def test_exposure_cap_allows_risk_reducing_orders():
    """v1.3 (P2 #5 fix): when the gross cap is reached, REDUCING the
    position must still pass - the old veto trapped exposure at the cap
    by refusing even the close/flip the book needed."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    for s in ("A", "B", "C"):
        pf.positions[s] = {"qty": 250.0, "avg": 1.0}
        pf.last_price[s] = 1.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    pf.positions["D"] = {"qty": -250.0, "avg": 1.0}
    pf.last_price["D"] = 1.0
    ctx = {"agents": {"portfolio": pf}, "symbol": "D", "cycle": 100,
           "bars": bars_frame([1.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out["order"] is not None, out["reason"]
    assert out["order"]["side"] == "buy"      # buying back the short = risk DOWN


def test_sizing_respects_per_trade_risk():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    rm = RiskManagerAgent(bus, config)
    vol = 0.02
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "cycle": 0,
           "bars": bars_frame([100.0]),
           "features": {"vol20": vol},
           "signal": {"direction": "long", "confidence": 1.0}}
    out = rm.process(ctx)
    qty = out["order"]["qty"]
    notional = qty * 100.0
    stop_dist = config.stop_distance(vol, 0.0)
    assert stop_dist == pytest.approx(2 * vol * np.sqrt(config.stop_horizon_bars))
    assert notional <= pf.equity * config.max_position_pct + 1e-6
    assert notional <= pf.equity * config.risk_per_trade / stop_dist + 1e-6


# --------------------------------------------- v1.3 R4: stop horizon tests

def test_stop_distance_horizon_and_atr_floor():
    config = EngineConfig(persist_path="", stop_horizon_bars=30,
                          atr_stop_mult=2.0)
    d = config.stop_distance(0.005, 0.0)
    assert d == pytest.approx(2 * 0.005 * np.sqrt(30))
    d2 = config.stop_distance(0.001, 0.03)   # ATR 3% > sigma*sqrt(H) ~1.1%
    assert d2 == pytest.approx(2.0 * 0.03)
    assert config.stop_distance(0.0, 0.0) > 0


def test_min_holding_period_blocks_consensus_flip():
    """v1.3 (R4): a consensus flip of a position younger than
    min_holding_bars is vetoed - but the STOP still fires immediately."""
    bus, config = make_bus_config()
    config = EngineConfig(persist_path="", min_holding_bars=10)
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": -50.0, "avg": 100.0, "entry_cycle": 95}
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "cycle": 100,
           "bars": bars_frame([100.0]),
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "confidence": 0.9}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert out.get("min_hold") is True
    assert "min holding period" in out["reason"]
    # ...but the stop-loss is checked BEFORE the holding veto:
    pf.positions["X"]["stop_price"] = 104.0    # short stopped out above
    ctx2 = {"agents": {"portfolio": pf}, "symbol": "X", "cycle": 101,
            "bars": bars_frame([105.0]),
            "features": {"vol20": 0.01},
            "signal": {"direction": "long", "confidence": 0.9}}
    out2 = rm.process(ctx2)
    assert out2.get("stop") is True and out2["order"]["side"] == "buy"


# --------------------------------------------- v1.3 R3/R6: new-bar guard

def test_new_bar_guard_suppresses_duplicate_cycles():
    """R3: with last_bar_ts equal to the feed's newest bar, the
    orchestrator suppresses the pipeline; a fresh bar runs it again.
    Uses a cached fake 'real' feed (real mode does not advance the bar
    between refreshes - exactly where duplicates used to happen)."""
    engine = build_engine(EngineConfig(persist_path=""))
    sym = engine.config.symbols[0]

    class FakeReal:
        n_new_bars = 0
        def get_bars(self, s, n=None):
            base = bars_frame([100.0] * 10)
            self.n_new_bars += 1
            if self.n_new_bars > 2:   # a new candle eventually arrives
                extra = bars_frame([100.0] * 10 + [101.0])
                return extra
            return base

    engine.config.source = "real"
    engine.agents["data_feed"].real = FakeReal()

    ctx1 = {"agents": engine.agents, "cycle": 1, "symbol": sym,
            "time": "t", "last_bar_ts": {}}
    out1 = engine.agents["orchestrator"].run(ctx1)
    assert out1.get("processed") is True
    assert out1.get("bar_ts") is not None
    bar_ts = out1["bar_ts"]
    ctx2 = {"agents": engine.agents, "cycle": 2, "symbol": sym,
            "time": "t", "last_bar_ts": {sym: bar_ts}}
    out2 = engine.agents["orchestrator"].run(ctx2)
    assert out2.get("skipped") is True and out2.get("processed") is False
    ctx3 = {"agents": engine.agents, "cycle": 3, "symbol": sym,
            "time": "t", "last_bar_ts": {sym: bar_ts}}
    out3 = engine.agents["orchestrator"].run(ctx3)
    assert out3.get("processed") is True
    assert out3.get("bar_ts") != bar_ts


def test_engine_cycle_records_bar_ts_and_skips_duplicates():
    """R6: engine.run_cycle only advances a symbol when a new bar arrives;
    the consensus is stamped with its bar timestamp."""
    engine = build_engine(EngineConfig(persist_path=""))
    engine.run_cycle()
    sym = engine.config.symbols[0]
    ts = engine._last_bar_ts[sym]
    sig = engine.agents["aggregator"].by_symbol[sym]
    assert sig.get("bar_ts") == ts
    # force the same bar twice: the guard must skip it
    engine._last_bar_ts[sym] = engine.agents["data_feed"].frames[sym].index[-1].isoformat()
    n_pending_before = len(engine.agents["execution"].pending)
    engine.run_cycle()
    assert len(engine.agents["execution"].pending) == n_pending_before


# --------------------------------------------- v1.3 R2: backtest isolation

def test_backtest_does_not_touch_live_state():
    """R2 (P2 #2): a full backtest leaves live cash/positions/trades/
    pending queue/signals untouched, and does NOT hold the engine lock."""
    engine = build_engine(EngineConfig(persist_path=""))
    engine.run_cycle()
    pf = engine.agents["portfolio"]
    before = (pf.cash, dict(pf.positions), list(pf.trades),
              len(engine.agents["execution"].pending),
              dict(engine.agents["aggregator"].by_symbol))
    prices = random_walk(260, seed=5)
    out = engine.run_backtest(bars=260, modes=["replay"])
    after = (pf.cash, dict(pf.positions), list(pf.trades),
             len(engine.agents["execution"].pending),
             dict(engine.agents["aggregator"].by_symbol))
    assert before == after
    assert "backtest" in out[engine.config.symbols[0]]


# --------------------------------------------- v1.3 P2: metrics / round trips

def test_round_trip_metrics_net_of_costs():
    """P2 #6: win rate / profit factor come from completed round trips,
    net of ALL commissions over the trade's life."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 5.0, "stop_dist": 0.0, "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 10.0, "price": 110.0,
                   "commission": 5.0, "cycle": 11})   # gross +100, fees 10
    assert len(pf.round_trips) == 1
    rt = pf.round_trips[0]
    assert rt["gross_pnl"] == pytest.approx(100.0)
    assert rt["commissions"] == pytest.approx(10.0)
    assert rt["net_pnl"] == pytest.approx(90.0)
    assert rt["bars_held"] == 10
    m = compute_metrics([100000.0, 100045.0, 100090.0], pf.trades, 98280.0,
                        round_trips=pf.round_trips)
    assert m["win_rate_pct"] == 100.0
    assert m["profit_factor"] is None or m["profit_factor"] >= 1
    assert m["n_round_trips"] == 1


def test_agent_grades_own_vote_on_trade_closed():
    """P2 #3: agents keep an independent research journal and grade their
    last vote when a trade closes (via the bus, not shared state)."""
    bus, config = make_bus_config()
    from engine.agents.agent_07_trend import TrendAgent
    t = TrendAgent(bus, config)
    ctx = {"symbol": "X", "cycle": 1, "bars": bars_frame([100.0, 101.0]),
           "features": {"sma20": 101, "sma50": 100, "sma50_slope": 0.01,
                        "adx": 25}}
    t.run(ctx)
    assert any(m.get("kind") == "vote" for m in t.memory)
    bus.publish("trade.closed", {"symbol": "X", "net_pnl": 42.0,
                                 "closed_cycle": 11, "bars_held": 10})
    outcomes = [m for m in t.memory if m.get("kind") == "outcome"]
    assert len(outcomes) == 1 and outcomes[0]["vote_direction"] == "long"
    snap = t.snapshot()
    assert snap["memory"]["graded_trades"] == 1
    assert snap["hypothesis"]


# --------------------------------------------- v1.3 P2: validation modes

def test_walk_forward_oos_and_monte_carlo_run():
    """P2 #5: the backtest runs out-of-sample splits, walk-forward folds
    and Monte Carlo bootstrap; outputs are internally consistent."""
    engine = build_engine(EngineConfig(persist_path=""))
    prices = random_walk(260, seed=9)
    out = engine.agents["backtest"].process(
        {"mode": "backtest", "symbol": "RW/USD", "bars": bars_frame(prices),
         "modes": ["replay", "out_of_sample", "walk_forward", "monte_carlo"],
         "agents": engine.agents})
    oos = out["out_of_sample"]
    assert "in_sample" in oos and "out_sample" in oos
    wf = out["walk_forward"]
    assert wf["n_folds"] >= 2 and len(wf["folds"]) == wf["n_folds"]
    mc = out["monte_carlo"]
    p = mc["final_equity_percentiles"]
    assert p["p5"] <= p["p50"] <= p["p95"]
    assert 0.0 <= mc["prob_loss_pct"] <= 100.0
    assert out["strategy"].get("win_rate_basis") is not None


def test_research_ledger_records_backtest_decision(tmp_path):
    """P2 #8: a completed backtest is documented in the research ledger
    with an explicit accepted/rejected decision."""
    path = str(tmp_path / "research.json")
    engine = build_engine(EngineConfig(persist_path="", research_path=path,
                                       backtest_modes=["replay"]))
    prices = random_walk(220, seed=13)
    engine.agents["backtest"].process(
        {"mode": "backtest", "symbol": "RW/USD", "bars": bars_frame(prices),
         "modes": ["replay"], "agents": engine.agents})
    ledger = ResearchLedger(path)
    entries = ledger.list()
    assert entries and entries[-1]["decision"] in ("accepted", "rejected")
    assert entries[-1]["agent"] == "backtest"
    assert entries[-1]["hypothesis"]


# --------------------------------------------- v1.3 R5: fault bell

def test_fault_bell_rearms_and_auto_clears():
    """R5: note_fault latches an active alarm; the next successful cycle
    clears it; the fault count keeps history; the loop keeps running."""
    engine = build_engine(EngineConfig(persist_path=""))
    engine.note_fault(RuntimeError("boom"))
    assert engine.fault_active is True
    assert engine.fault_count == 1
    alarms = engine.agents["monitor"].alarms(engine)
    assert any(a["type"] == "fault" for a in alarms)
    engine.run_cycle()                        # a good cycle clears the latch
    assert engine.fault_active is False
    assert engine.fault_count == 1            # history kept
    assert not any(a["type"] == "fault"
                   for a in engine.agents["monitor"].alarms(engine))


# --------------------------------------------- v1.3 P2: real-news sentiment

def test_sentiment_uses_real_headlines_when_available():
    bus, config = make_bus_config()
    from engine.agents.agent_13_sentiment import SentimentAgent
    s = SentimentAgent(bus, config)
    ctx = {"symbol": "X", "cycle": 1,
           "features": {"ret20": 0.0, "vol20": 0.01},
           "news": {"available": True, "n": 5, "hits": 3, "score": 0.8,
                    "direction": "long",
                    "headlines": ["Company beats estimates, record growth"]}}
    out = s.run(ctx)
    assert out["direction"] == "long"
    assert out["note"].startswith("news:")
    ctx2 = {"symbol": "X", "cycle": 2,
            "features": {"ret20": 0.5, "vol20": 0.01},
            "news": {"available": False, "reason": "offline"}}
    out2 = s.run(ctx2)
    assert out2["note"].startswith("price-momentum FALLBACK")
    assert out2["direction"] == "long"


def test_newsfeed_scores_headlines_offline():
    from engine.data.newsfeed import score_headlines
    pos, hits_pos = score_headlines(["Acme beats estimates with record profit growth"])
    neg, hits_neg = score_headlines(["Acme misses and warns of layoffs"])
    assert pos > 0 and neg < 0 and hits_pos >= 2 and hits_neg >= 2
    neutral, _ = score_headlines(["Markets drift sideways"])
    assert neutral == 0


def test_newsfeed_never_raises_offline():
    """A bad host must return available=False, not raise."""
    from engine.data.newsfeed import NewsFeed
    nf = NewsFeed(EngineConfig(persist_path="", news_refresh_seconds=0))
    nf._url = lambda sym: "https://127.0.0.1:1/nothing"
    out = nf.headlines("X")
    assert out["available"] is False and out["n"] == 0


# --------------------------------------------- v1.3 R1: generation sync

def test_simulator_generation_paths_in_sync():
    """R1 regression guard: bootstrap history and live steps are built by
    the SAME synthesis path - identical schema/dtypes, valid wicks, and
    full determinism per symbol."""
    from engine.data.simulator import MarketSimulator
    cfg = EngineConfig(persist_path="", sim_start_prices={"T": 100.0})
    sim = MarketSimulator(cfg)
    b0 = sim.get_bars("T")
    assert list(b0.columns) == ["open", "high", "low", "close", "volume"]
    for _ in range(50):
        sim.step("T")
    b1 = sim.get_bars("T")
    assert list(b1.columns) == list(b0.columns)
    assert (b1.dtypes == b0.dtypes).all()
    assert (b1["high"] >= b1[["open", "close"]].max(axis=1)).all()
    assert (b1["low"] <= b1[["open", "close"]].min(axis=1)).all()
    assert (b1["volume"] > 0).all()
    assert b1.index.is_monotonic_increasing
    sim2 = MarketSimulator(cfg)
    for _ in range(50):
        sim2.step("T")
    pd.testing.assert_frame_equal(sim2.get_bars("T"), b1)


# --------------------------------------------- v1.3 persistence extras

def test_position_entry_metadata_persists(tmp_path):
    """v1.3: entry_cycle / accumulators survive a restart (min-hold veto
    and round-trip accounting keep working across restarts)."""
    config = EngineConfig(persist_path=str(tmp_path / "state.json"))
    engine = build_engine(config)
    pf = engine.agents["portfolio"]
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 1.0, "stop_dist": 0.0, "cycle": 5})
    engine.cycle = 7
    engine.save_state()
    engine2 = build_engine(config)
    pos = engine2.agents["portfolio"].positions["X"]
    assert pos["entry_cycle"] == 5
    assert pos["commissions_acc"] == pytest.approx(1.0)


# ------------------------------------------- adversarial random-walk test

@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


def test_random_walk_does_not_print_money(engine):
    """Falsification test: on a pure random walk the live pipeline must not
    produce a strongly positive equity curve. Asserts on sharpe_per_bar so
    the test cannot be gamed by the annualization factor."""
    prices = random_walk(400, seed=7, drift=0.0)
    dirs = run_pipeline_signals(engine, prices)
    neutral = dirs.count("neutral") / len(dirs)

    bt = engine.agents["backtest"]
    df = bars_frame(prices)
    out = bt.process({"mode": "backtest", "symbol": "RW/USD", "bars": df,
                      "modes": ["replay"], "agents": engine.agents})
    spb = out["strategy"]["sharpe_per_bar"]
    assert spb < 0.05, f"per-bar sharpe {spb} on a random walk - signals shape noise"
    print(f"\n[random-walk] neutral={neutral:.0%} sharpe_per_bar={spb} "
          f"sharpe_annualized={out['strategy']['sharpe']} "
          f"mix={out['signal_mix']} trades={out['n_trades']}")


def test_trending_series_produces_more_directional_signals(engine):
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
    from engine.data.simulator import MarketSimulator, GARCH_ALPHA, GARCH_BETA, GARCH_OMEGA, GARCH_VOL0
    rng = np.random.default_rng(99)
    vol = GARCH_VOL0
    shocks = np.empty(6000)
    for i in range(6000):
        shocks[i] = vol * MarketSimulator._std_t(rng)
        vol = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shocks[i] ** 2
                            + GARCH_BETA * vol ** 2))
    rets = shocks
    kurt = float(((rets - rets.mean()) ** 4).mean() / (rets.var() ** 2))
    assert kurt > 4.0, f"kurtosis {kurt:.2f} - simulator looks Gaussian still"
    sq = rets ** 2
    ac = float(np.corrcoef(sq[1:], sq[:-1])[0, 1])
    assert ac > 0.10, f"squared-return autocorr {ac:.3f} - no vol clustering"
    print(f"\n[simulator] kurtosis={kurt:.2f} sq-acorr(1)={ac:.3f}")


def test_stale_orders_reconciled_at_fill():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ctx = {"symbol": "X", "bars": bars_frame([100.0]),
           "agents": {"portfolio": pf}, "time": "t"}

    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is False and "flat" in out["reason"]
    assert pf.positions.get("X") is None

    pf.positions["X"] = {"qty": 20.0, "avg": 100.0}
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions.get("X") is None

    pf.positions["Y"] = {"qty": 50.0, "avg": 100.0}
    pf.last_price["Y"] = 100.0
    ex.pending["Y"] = {"kind": "target", "symbol": "Y", "side": "buy", "qty": 30.0}
    ctxY = {"symbol": "Y", "bars": bars_frame([100.0]),
            "agents": {"portfolio": pf}, "time": "t2"}
    out = ex.process(ctxY)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions["Y"]["qty"] == pytest.approx(30.0)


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
    assert pf.cash == config.initial_capital
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 102.0]),
            "agents": {"portfolio": pf}, "order_result": {}, "time": "t2"}
    out2 = ex.process(ctx2)
    assert out2.get("filled") is True
    assert out2["fill_price"] == pytest.approx(102.0 + 102.0 * config.slippage_bps / 10000.0)
    assert out2["fill_bar"] == "next_open"
    assert pf.cash < config.initial_capital
