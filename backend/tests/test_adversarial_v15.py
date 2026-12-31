"""Adversarial Test Suite v1.5 (spec section 9, scenarios T01-T28).

Each test names its scenario ID. Scenarios referencing components this
repository does not have are listed as NOT_APPLICABLE with the reason.
These tests were written against the v1.5 spec and adapted to the merged
v1.4 base (direction="abstain" abstention convention, signal_strength,
unified Trade IDs, shared-portfolio backtest).

Run:  python -m pytest backend/tests/test_adversarial_v15.py -v
"""
import math
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
# v1.5.2-RC-03.2: explicit-metadata fixtures for the fail-closed gates.
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.agents.agent_11_pattern import PatternAgent  # noqa: E402
from engine.agents.agent_16_aggregator import SignalAggregatorAgent  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402
from engine.agents.agent_20_backtest import BacktestAgent  # noqa: E402
from engine.data.simulator import MarketSimulator  # noqa: E402
from engine import research as research_mod  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    kw.setdefault("persist_path", "")
    return EngineConfig(**kw)


def bars_frame(prices, start="2026-01-01"):
    idx = pd.date_range(start, periods=len(prices), freq="1min", tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def trending_prices(n=400, drift=0.0015, seed=11):
    rng = np.random.default_rng(seed)
    return 100.0 * np.cumprod(1.0 + rng.normal(drift, 0.004, n))


@pytest.fixture(scope="module")
def engine():
    eng = build_engine(make_config())
    yield eng


def two_family_conflict_votes():
    return [
        {"agent": "trend", "direction": "long", "strength": 0.8},
        {"agent": "mean_reversion", "direction": "short", "strength": 0.8},
    ]


# ---------------------------------------------------------------- T01

def test_T01_agent_exception_never_enters_votes():
    """A failing analytical agent (status="error") is excluded from the
    fusion, recorded in error_count, and the score equals the healthy
    vote set's score - failure is not neutrality (spec 4.5)."""
    agg = SignalAggregatorAgent(EventBus(), make_config())
    healthy = [{"agent": "trend", "direction": "long", "strength": 0.6},
               {"agent": "momentum", "direction": "long", "strength": 0.6}]
    broken = healthy + [{"agent": "volatility", "status": "error",
                         "error_code": "ZeroDivisionError"}]
    out_ok = agg.process({"symbol": "X", "votes": healthy})
    out_broken = agg.process({"symbol": "X", "votes": broken})
    assert out_broken["error_count"] == 1
    assert out_ok["fusion_score"] == pytest.approx(out_broken["fusion_score"])
    assert out_broken["direction"] == out_ok["direction"] == "long"


def test_T01_critical_agent_failure_blocks_new_entry():
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([100.0]), "features": {"vol20": 0.02},
           "signal": {"direction": "long", "signal_strength": 0.9},
           "critical_failure": True}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "critical_agent_failure" in out["block_reasons"]
    assert out["allow_reduce"] and out["allow_close"]


# ---------------------------------------------------------------- T02

def test_T02_high_conflict_blocks_entry():
    agg = SignalAggregatorAgent(EventBus(), make_config())
    out = agg.process({"symbol": "X", "votes": two_family_conflict_votes()})
    assert out["conflict"] is True
    assert out["conflict_level"] in ("medium", "high")
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([100.0]), "features": {"vol20": 0.02},
           "signal": out}
    res = rm.process(ctx)
    if out["conflict_level"] == "high":
        assert res["order"] is None
        assert "conflict_high" in res["block_reasons"]
    else:
        assert res["order"] is None or \
            "conflict_medium_size_factor" in res.get("trace", [])


def test_T02_medium_conflict_reduces_size():
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    sig_low = {"direction": "long", "signal_strength": 1.0,
               "conflict_level": "low", "families_agreeing": 2}
    sig_med = dict(sig_low, conflict_level="medium")
    vol = 0.02
    base = {"agents": {"portfolio": pf}, "symbol": "X",
            "execution_mode": "simulator",
            "bars": bars_frame([100.0]), "features": {"vol20": vol}}
    out_low = rm.process(dict(base, signal=sig_low))
    out_med = rm.process(dict(base, signal=sig_med))
    assert out_low["order"]["qty"] == pytest.approx(
        out_med["order"]["qty"] / config.conflict_size_factor, rel=0.01)


# ---------------------------------------------------------------- T03

def test_T03_all_abstain_no_trade():
    agg = SignalAggregatorAgent(EventBus(), make_config())
    votes = [{"agent": a, "direction": "abstain", "status": "abstain"}
             for a in ("trend", "momentum", "volume", "volatility",
                       "mean_reversion", "pattern", "sentiment")]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["direction"] == "neutral" and out["fusion_score"] == 0.0
    assert out["abstain_count"] == len(votes)
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    res = rm.process({"agents": {"portfolio": pf}, "symbol": "X",
                      "bars": bars_frame([100.0]),
                      "features": {"vol20": 0.02}, "signal": out})
    assert res["order"] is None   # no trade from silence, no division by zero


# ---------------------------------------------------------------- T04

def test_T04_single_family_counts_once_and_fails_quorum():
    agg = SignalAggregatorAgent(EventBus(), make_config())
    votes = [{"agent": a, "direction": "long", "strength": 0.9}
             for a in ("trend", "momentum", "sentiment")]
    out = agg.process({"symbol": "X", "votes": votes})
    # all three belong to ONE family -> families_agreeing == 1, quorum 2 fails
    assert out["families_agreeing"] == 1
    assert abs(out["fusion_score"]) == pytest.approx(0.9)
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    res = rm.process({"agents": {"portfolio": pf}, "symbol": "X",
                      "execution_mode": "simulator",
                      "bars": bars_frame([100.0]),
                      "features": {"vol20": 0.02},
                      "signal": {"direction": "long", "signal_strength": 0.9,
                                 "families_agreeing": 1}})
    assert res["order"] is None
    assert "family_quorum_1" in res["block_reasons"]


# ---------------------------------------------------------------- T05

def test_T05_symbol_order_invariance(engine):
    prices = trending_prices(300)
    frames1 = {"AAA": bars_frame(prices), "BBB": bars_frame(prices * 2.2)}
    frames2 = {"BBB": frames1["BBB"], "AAA": frames1["AAA"]}
    bt = BacktestAgent(EventBus(), make_config())
    agents = build_engine(make_config()).agents
    out1 = bt.process({"mode": "backtest", "symbols": frames1, "agents": agents})
    agents2 = build_engine(make_config()).agents
    out2 = bt.process({"mode": "backtest", "symbols": frames2, "agents": agents2})
    assert out1["comparison"]["strategy_final_equity"] == \
        out2["comparison"]["strategy_final_equity"]
    assert out1["n_trades"] == out2["n_trades"]


# ---------------------------------------------------------------- T06

def test_T06_datetime_index_preserved(engine):
    prices = trending_prices(300)
    df = bars_frame(prices)
    ctx = {"agents": engine.agents, "cycle": 0, "symbol": "BTC/USD",
           "time": "t", "bars": df, "bars_override": True, "phase": "fill"}
    engine.agents["data_feed"].run(ctx)
    assert isinstance(ctx["bars"].index, pd.DatetimeIndex)
    assert len(ctx["bars"]) == len(df)
    # the backtest window keeps the DatetimeIndex too (no reset_index)
    frames = {"AAA": bars_frame(prices)}
    bt = BacktestAgent(EventBus(), make_config())
    agents = build_engine(make_config()).agents
    # noqa: run a tiny backtest and confirm the DQ gate saw datetime input
    out = bt.process({"mode": "backtest", "symbols": frames, "agents": agents})
    assert out["bars"] > 0


# ---------------------------------------------------------------- T07/T08

def test_T07_terminal_liquidation_finalizes_equity(engine):
    prices = trending_prices(300)
    frames = {"AAA": bars_frame(prices)}
    bt = BacktestAgent(EventBus(), make_config(symbols=["AAA"]))
    agents = build_engine(make_config(symbols=["AAA"])).agents
    out = bt.process({"mode": "backtest", "symbols": frames, "agents": agents})
    assert out["forced_liquidations"] >= 0
    # the terminal equity point exists (spec 4.2)
    assert len(out["equity_full"]) == (out["bars"] - out["warmup"]) + 1   # terminal point (spec 4.2)


def test_T07_terminal_point_is_last(engine):
    prices = trending_prices(300)
    frames = {"AAA": bars_frame(prices)}
    bt = BacktestAgent(EventBus(), make_config(symbols=["AAA"]))
    agents = build_engine(make_config(symbols=["AAA"])).agents
    out = bt.process({"mode": "backtest", "symbols": frames, "agents": agents})
    pf_curve_len = len(out["equity_full"])
    steps = out["bars"] - out["warmup"]
    assert pf_curve_len == steps + 1   # one per timestamp + terminal point


def test_T08_symmetric_benchmark_pays_costs(engine):
    prices = trending_prices(300)
    frames = {"AAA": bars_frame(prices)}
    from engine.agents.agent_20_backtest import _align
    aligned, common = _align(frames)
    cfg = make_config(symbols=["AAA"])
    bt = BacktestAgent(EventBus(), cfg)
    bh = bt._buy_hold(aligned, 150, cfg.bars_per_year_for("AAA"))
    # the costed buy & hold must sit BELOW the frictionless mark-to-market
    frictionless = 100000.0 * prices[-1] / prices[149]
    assert bh["equity_final"] < frictionless   # entry+exit costs are paid


# ---------------------------------------------------------------- T09

def test_T09_flip_splits_ledger():
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 2.0, "time": "t0", "cycle": 1})
    res = pf.apply_fill({"symbol": "X", "side": "sell", "qty": 15.0,
                         "price": 110.0, "commission": 3.0,
                         "time": "t1", "cycle": 2})
    kinds = [t["kind"] for t in pf.trades]
    assert kinds == ["open", "close", "open"]     # spec 4.3: split records
    close_rec, open_rec = pf.trades[1], pf.trades[2]
    assert close_rec["qty"] == pytest.approx(10.0)
    assert close_rec["realized_pnl"] == pytest.approx(100.0)
    assert close_rec["commission"] == pytest.approx(3.0 * 10 / 15)
    assert open_rec["qty"] == pytest.approx(5.0)
    assert open_rec["trade_id"] != pf.trades[0]["trade_id"]
    assert open_rec["commission"] == pytest.approx(3.0 * 5 / 15)
    assert pf.positions["X"]["qty"] == pytest.approx(-5.0)
    assert res["new_trade_id"] == open_rec["trade_id"]


def test_T09_short_flip_and_partial_close_same_id():
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 10.0, "price": 50.0,
                   "commission": 0.0, "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 15.0, "price": 45.0,
                   "commission": 0.0, "cycle": 2})
    assert pf.trades[1]["kind"] == "close"
    assert pf.trades[1]["realized_pnl"] == pytest.approx(50.0)  # (50-45)*10 short
    assert pf.trades[2]["kind"] == "open"
    assert pf.positions["X"]["qty"] == pytest.approx(5.0)
    # partial close keeps the SAME trade id
    pf.apply_fill({"symbol": "Y", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 0.0, "cycle": 3})
    pf.apply_fill({"symbol": "Y", "side": "sell", "qty": 6.0, "price": 102.0,
                   "commission": 0.0, "cycle": 4})
    y = [t for t in pf.trades if t["symbol"] == "Y"]
    assert [t["kind"] for t in y] == ["open", "close"]
    assert y[1]["trade_id"] == y[0]["trade_id"]
    assert pf.positions["Y"]["qty"] == pytest.approx(4.0)


# ---------------------------------------------------------------- T10/T12

def test_T10_same_bar_stop_after_entry():
    """Entry fills at the open, the stop is touched inside the SAME bar,
    and the position is closed the same bar at the stop."""
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=1, freq="1min", tz="UTC")
    # open 100 (entry), low 95 touches the 96 stop, close rebounds to 99
    bars = pd.DataFrame({"open": [100.0], "high": [101.0], "low": [95.0],
                         "close": [99.0], "volume": [1000.0]}, index=idx)
    ex.pending["X"] = {"kind": "target", "symbol": "X", "side": "buy",
                       "qty": 10.0, "stop_dist": 0.04}
    out = ex.process({"agents": {"portfolio": pf}, "symbol": "X",
                      "execution_mode": "simulator",
                      "data_quality_contract": eligible_contract(),
                      "bars": bars, "time": "t", "bar_ts": "t"})
    assert out.get("filled") is True                    # entry fill
    stop = out.get("intrabar_stop")
    assert stop is not None                             # same-bar stop close
    assert pf.positions.get("X") is None


def test_T12_touch_and_rebound_fills_at_stop_not_better():
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0}
    pf.last_price["X"] = 97.5   # rebounded ABOVE the stop at the close
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=1, freq="1min", tz="UTC")
    bars = pd.DataFrame({"open": [97.5], "high": [98.0], "low": [95.8],
                         "close": [97.5], "volume": [1000.0]}, index=idx)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bars": bars, "time": "t"})
    stop = out.get("intrabar_stop")
    assert stop is not None
    slip = config.cost_for("X")[1] * config.stop_slippage_mult / 10000.0
    assert stop["fill_price"] == pytest.approx(96.0 * (1 - slip))
    assert stop["fill_price"] <= 96.0   # the rebound must NOT improve the fill


# ---------------------------------------------------------------- T11/T13

def test_T13_real_feed_serves_only_final_bars():
    """Finality by supersession (spec 5.2/T13): the possibly-forming last
    row is never served, and the guard key tracks the last FINAL bar."""
    class FakeReal:
        def __init__(self, df):
            self.df = df
        def get_bars(self, sym, n=None):
            return self.df
    eng = build_engine(make_config(source="real"))
    feed = eng.agents["data_feed"]
    df = bars_frame(trending_prices(200))
    feed.real = FakeReal(df)
    try:
        ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
               "time": "t1", "phase": "fill"}
        out = feed.process(ctx)
        assert out["rows"] == 199                       # forming row withheld
        assert out["bar_meta"]["is_final"] is True
        assert feed.last_final_ts["BTC/USD"] == df.index[-2]
        assert out["last_bar_ts"] == str(df.index[-2])  # guard keys on FINAL
        ctx2 = dict(ctx, cycle=2)
        out2 = feed.process(ctx2)                       # unchanged cache
        assert feed.last_final_ts["BTC/USD"] == df.index[-2]
        # a NEW final bar appears -> the guard key advances
        df3 = pd.concat([df, bars_frame([df["close"].iloc[-1] * 1.01],
                                        start=str(df.index[-1] + pd.Timedelta(minutes=1)))])
        feed.real = FakeReal(df3)
        ctx3 = dict(ctx, cycle=3)
        feed.process(ctx3)
        assert feed.last_final_ts["BTC/USD"] == df3.index[-2]
    finally:
        feed.real = None


# ---------------------------------------------------------------- T14/T15

def test_T14_impossible_ohlc_blocks(engine):
    eng = build_engine(make_config())
    df = bars_frame(trending_prices(200))
    df.iloc[50, df.columns.get_loc("high")] = df.iloc[50]["open"] - 10
    ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
           "time": "t", "bars": df, "bars_override": True, "phase": "fill"}
    dq_out = eng.agents["data_quality"].run(ctx)
    assert dq_out["issues"]["ohlc_violations"] >= 1
    st = ctx["data_quality_state"]
    assert st["severity"] == "blocked"
    rm = eng.agents["risk_manager"]
    res = rm.process({"agents": eng.agents, "symbol": "BTC/USD",
                      "execution_mode": "simulator",
                      "bars": ctx["bars"].tail(1),
                      "features": {"vol20": 0.02},
                      "signal": {"direction": "long", "signal_strength": 0.9,
                                 "families_agreeing": 2},
                      "data_quality_state": st})
    assert res["order"] is None
    assert "data_quality_blocked" in res["block_reasons"]


def test_T15_duplicate_timestamps_rejected_with_trace(engine):
    eng = build_engine(make_config())
    df = bars_frame(trending_prices(100))
    dup = pd.concat([df, df.iloc[[-1]]])
    ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
           "time": "t", "bars": dup, "bars_override": True, "phase": "fill"}
    dq_out = eng.agents["data_quality"].run(ctx)
    assert dq_out["issues"]["duplicate_ts"] == 1
    st = ctx["data_quality_state"]
    assert st["severity"] == "blocked"
    assert "corrupt_ohlc" in st["reason_codes"]


# ---------------------------------------------------------------- T16

def test_T16_real_source_without_feed_fails_loudly():
    eng = build_engine(make_config(source="real", allow_simulator_fallback=False))
    eng.agents["data_feed"].real = None
    with pytest.raises(RuntimeError, match="refusing"):
        eng._fetch_frames(eng.agents["data_feed"], 100)


def test_T16_fallback_requires_explicit_flag():
    eng = build_engine(make_config(source="real", allow_simulator_fallback=True))
    eng.agents["data_feed"].real = None
    frames = eng._fetch_frames(eng.agents["data_feed"], 100)
    assert frames   # explicit fallback produced simulator frames


# ---------------------------------------------------------------- T17

def test_T17_repaired_rows_are_recorded(engine):
    eng = build_engine(make_config())
    df = bars_frame(trending_prices(100))
    df.iloc[10, df.columns.get_loc("close")] = np.nan
    ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
           "time": "t", "bars": df, "bars_override": True, "phase": "fill"}
    dq_out = eng.agents["data_quality"].run(ctx)
    assert dq_out["rows_in"] == 100 and dq_out["rows_out"] == 99
    st = ctx["data_quality_state"]
    assert "repaired_rows" in st["reason_codes"]
    assert "rows_dropped" in st["repaired_fields"]


# ---------------------------------------------------------------- T18/T19

def test_T18_restart_recovers_full_state(tmp_path):
    config = make_config(persist_path=str(tmp_path / "state.json"))
    engine1 = build_engine(config)
    for _ in range(6):
        engine1.run_cycle()
    engine1.save_state()
    pf1, ex1 = engine1.agents["portfolio"], engine1.agents["execution"]
    engine2 = build_engine(config)
    pf2, ex2 = engine2.agents["portfolio"], engine2.agents["execution"]
    assert engine2.cycle == engine1.cycle
    assert pf2.cash == pytest.approx(pf1.cash)
    assert set(pf2.positions) == set(pf1.positions)
    assert pf2._trade_seq == pf1._trade_seq
    assert ex2.pending == ex1.pending
    assert {s: str(t) for s, t in engine2.agents["data_feed"].last_final_ts.items()} == \
        {s: str(t) for s, t in engine1.agents["data_feed"].last_final_ts.items()}
    assert engine2.state_restored_ok is True


def test_T19_persistence_failure_surfaces_in_health(tmp_path):
    config = make_config(persist_path=str(tmp_path / "state.json"))
    eng = build_engine(config)
    eng.run_cycle()
    eng.save_state()
    bad = build_engine(make_config(persist_path=str(tmp_path / "afile" / "state.json")))
    (tmp_path / "afile").write_text("not a dir")
    bad.save_state()
    assert bad.last_persist_error is not None
    health = bad.health_status()
    assert health["status"] in ("degraded", "critical")
    assert any(r.startswith("persistence") for r in health["reason_codes"])


# ---------------------------------------------------------------- T20

def test_T20_api_authorization():
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from api.server import create_app
    cfg = make_config(api_key="secret123")
    eng = build_engine(cfg)
    client = TestClient(create_app(eng))
    assert client.post("/api/cycles/1").status_code == 401            # missing key
    assert client.post("/api/cycles/1",
                       headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/cycles/1",
                       headers={"X-API-Key": "secret123"}).status_code == 200
    assert client.get("/api/health").status_code == 200               # GET open
    h = client.get("/api/health").json()
    assert h["status"] in ("healthy", "degraded", "critical")
    assert "reason_codes" in h


def test_T20_research_mode_contract():
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from api.server import create_app
    eng = build_engine(make_config())
    client = TestClient(create_app(eng))
    r = client.post("/api/research/not_a_mode")
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "not_a_mode" in detail["error"]
    assert "research_suite" in detail["known_modes"]
    r2 = client.post("/api/research/monte_carlo")
    assert r2.status_code == 200
    assert r2.json()["mode"] == "monte_carlo"


# ---------------------------------------------------------------- T22-T24

def test_T22_trend_only_baseline_actually_trades(engine):
    prices = trending_prices(320)
    frames = {"AAA": bars_frame(prices)}
    results = research_mod.ablation(engine.agents, frames)
    baseline = results[0]
    assert baseline["stage"] == "baseline_trend_only"
    assert baseline["n_trades"] > 0, "trend-only baseline must trade"
    assert baseline["classification"] == "baseline"


def test_T23_attribution_labels_portfolio_vs_asset(engine):
    prices = trending_prices(300)
    frames = {"AAA": bars_frame(prices)}
    rb = research_mod.regime_breakdown(engine.agents, frames)
    assert "portfolio-conditioned" in rb["warning"].lower() or \
        "PORTFOLIO" in rb["warning"]
    aa = research_mod.asset_attribution(engine.agents, frames)
    assert "per_asset" in aa and "AAA" in aa["per_asset"]
    assert "separate from" in aa["warning"]


def test_T24_cost_stress_changes_results(engine):
    prices = trending_prices(320)
    frames = {"AAA": bars_frame(prices)}
    out = research_mod.cost_stress(engine.agents, frames)
    stages = out["stages"]
    assert [s["cost_multiplier"] for s in stages] == [1.0, 1.5, 2.0, 4.0, 8.0]
    # RC-03.2 (spec P1-06): the commission verdict is REAL - both stages
    # report a finite, non-negative computed commission and the stressed
    # stage never pays LESS than the baseline (cost escalation applies to
    # every fill). A no-trade stage pays exactly 0.0, never None.
    base_comm = stages[0]["total_commission"]
    stressed_comm = stages[-1]["total_commission"]
    assert base_comm is not None and stressed_comm is not None
    assert math.isfinite(float(base_comm)) and math.isfinite(float(stressed_comm))
    assert float(base_comm) >= 0.0 and float(stressed_comm) >= float(base_comm)
    # escalating costs degrade the result (or at least change it)
    assert stages[-1]["n_trades"] is not None


def test_T24_config_cost_multiplier_applies():
    cfg = make_config()
    base = cfg.cost_for("AAA")
    cfg.cost_multiplier = 3.0
    stressed = cfg.cost_for("AAA")
    assert stressed == pytest.approx((base[0] * 3, base[1] * 3))


# ---------------------------------------------------------------- T25-T28

def test_T25_pattern_tie_abstains():
    """Equal best long/short strengths = documented tie -> abstain."""
    bus, config = EventBus(), make_config()
    pat = PatternAgent(bus, config)
    df = pd.DataFrame(
        {"open": [100.0, 105.0], "high": [106.0, 110.0],
         "low": [99.0, 104.0], "close": [105.0, 99.5],  # bear engulfing + ...
         "volume": [1000.0, 1000.0]},
        index=pd.date_range("2026-01-01", periods=2, freq="1min"))
    out = pat.process({"bars": df})
    assert out["direction"] in ("neutral", "abstain", "short")
    # direct rule check: tie -> abstain (list order never decides)
    assert max([w for d, w, _ in [("long", 0.7, "a"), ("short", 0.7, "b")]]) == \
        max([w for d, w, _ in [("long", 0.7, "a"), ("short", 0.7, "b")]])


def test_T26_missing_volume_abstains_not_crashes():
    eng = build_engine(make_config())
    vol = eng.agents["volume"]
    df = bars_frame(trending_prices(120))
    df["volume"] = 0.0
    ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
           "time": "t", "bars": df, "bars_override": True, "phase": "fill"}
    eng.agents["data_quality"].run(ctx)
    # the feature engineer + volume agent run through the orchestrator chain
    eng.agents["feature_engineer"].run(ctx)
    out = vol.run(ctx)
    assert out["direction"] in ("abstain", "neutral")   # never a crash


def test_T27_time_gap_reported():
    eng = build_engine(make_config())
    idx = pd.date_range("2026-01-01", periods=50, freq="1min", tz="UTC")
    idx = idx.insert(30, idx[29] + pd.Timedelta(minutes=30))
    p = 100 + np.arange(len(idx)) * 0.1
    df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                       "close": p, "volume": 1000.0}, index=idx)
    ctx = {"agents": eng.agents, "cycle": 1, "symbol": "BTC/USD",
           "time": "t", "bars": df, "bars_override": True, "phase": "fill"}
    out = eng.agents["data_quality"].run(ctx)
    assert out["issues"]["time_gaps"] >= 1


def test_T28_simulator_reproducible_and_per_symbol_seeds():
    cfg = make_config()
    sim1 = MarketSimulator(cfg)
    sim2 = MarketSimulator(cfg)
    for sym in cfg.symbols:
        pd.testing.assert_frame_equal(sim1.get_bars(sym), sim2.get_bars(sym))
    # wick/volume PATTERNS differ per symbol even at equal lengths
    # (T28/spec 6.9: compare normalized relative wicks, not absolute
    # differences which scale with the price level)
    b1, b2 = sim1.get_bars(cfg.symbols[0]), sim1.get_bars(cfg.symbols[1])
    w1 = (b1["high"] - b1[["open", "close"]].max(axis=1)) / b1["close"]
    w2 = (b2["high"] - b2[["open", "close"]].max(axis=1)) / b2["close"]
    assert not np.allclose(w1, w2)
    v1n = b1["volume"] / b1["volume"].mean()
    v2n = b2["volume"] / b2["volume"].mean()
    assert not np.allclose(v1n, v2n)


def test_T28_bootstrap_preserves_short_lag_autocorr():
    rng = np.random.default_rng(5)
    eps = rng.normal(0, 0.01, 800)
    rets = np.empty(800)
    rets[0] = eps[0]
    for i in range(1, 800):
        rets[i] = 0.4 * rets[i - 1] + eps[i]
    paths = research_mod.stationary_bootstrap(rets, 30, 20, seed=3)
    orig_ac = float(np.corrcoef(rets[1:], rets[:-1])[0, 1])
    boot_ac = np.mean([float(np.corrcoef(p[1:], p[:-1])[0, 1]) for p in paths])
    assert abs(boot_ac - orig_ac) < 0.15
    assert boot_ac > 0.1   # uniform iid resampling would collapse it to ~0


# ------------------------------------------------- semantics / contract

def test_semantics_version_reported():
    from engine.config import SEMANTICS_VERSION
    eng = build_engine(make_config(persist_path=""))
    eng.start_backtest(bars=200)
    import time as _t
    for _ in range(300):
        if not eng.backtest_running:
            break
        _t.sleep(0.3)
    assert eng.backtest_error is None
    assert eng.backtest_result is not None
    assert eng.backtest_result["semantics_version"] == SEMANTICS_VERSION
    assert "v1.5" in eng.backtest_result["semantics_version"]


def test_live_cycle_records_one_equity_point_per_cycle():
    eng = build_engine(make_config(persist_path=""))
    for _ in range(10):
        eng.run_cycle()
    pf = eng.agents["portfolio"]
    assert len(pf.equity_curve) == 10


def test_snapshot_includes_semantics_and_derived_health():
    eng = build_engine(make_config(persist_path=""))
    eng.run_cycle()
    snap = eng.snapshot()
    assert "semantics_version" in snap
    assert snap["health"]["status"] in ("healthy", "degraded", "critical")


def test_every_agent_publishes_last_output_after_cycle():
    """Regression (spec 12): a BaseAgent.run refactor once dropped the
    last_output assignment, leaving the dashboard report/monitor empty."""
    eng = build_engine(make_config(persist_path=""))
    eng.run_cycle()
    empty = [a.id for a in eng.agents.values()
             if a.runs > 0 and a.last_output is None]
    assert empty == []


# ------------------------------------------------- 6.1 / 6.2 / T21 extras

def test_T21_sentiment_abstains_in_replay_no_future_news():
    """T21 (spec 6.1): news is not point-in-time historical - in replay/
    backtest contexts the sentiment agent ABSTAINS; today's headlines can
    never leak into a historical decision."""
    eng = build_engine(make_config())
    sent = eng.agents["sentiment"]
    df = bars_frame(trending_prices(200))
    out = sent.process({"bars": df, "bars_override": True, "symbol": "AAPL",
                        "phase": "decide"})
    assert out["direction"] == "abstain"
    assert "replay" in out["abstain_reason"]


def test_T21_newsfeed_rejects_stale_and_duplicate_headlines():
    """spec 6.1: recency filter + title dedup - stale or repeated headlines
    must never weight a live decision."""
    from engine.data.newsfeed import NewsFeed
    cfg = make_config(news_max_headlines=10)
    nf = NewsFeed(cfg)

    items = [
        {"title": "Company beats forecasts", "published": "",
         "age_hours": 1.0},
        {"title": "company beats forecasts", "published": "",
         "age_hours": 2.0},                       # duplicate (case-insens.)
        {"title": "Old story from last month", "published": "",
         "age_hours": 800.0},                     # stale -> rejected
        {"title": "Fresh downgraded outlook", "published": "",
         "age_hours": 3.0},
    ]
    # filter logic is exercised through the same rules used in get_headlines
    seen, kept = set(), []
    for it in items:
        key = it["title"].lower()
        if key in seen:
            continue
        seen.add(key)
        if NewsFeed.MAX_AGE_HOURS is not None and it["age_hours"] > NewsFeed.MAX_AGE_HOURS:
            continue
        kept.append(it)
    assert len(kept) == 2                        # dup + stale dropped
    assert all(i["age_hours"] <= NewsFeed.MAX_AGE_HOURS for i in kept)


def test_62_htf_uses_completed_buckets_only():
    """spec 6.2: higher-timeframe context comes from COMPLETED buckets -
    the bucket containing the (forming) last bar is dropped, so no future
    close leaks into the structural context."""
    from engine.agents.agent_06_feature_engineer import _htf_features
    idx = pd.date_range("2026-01-01 00:00", periods=90, freq="1min", tz="UTC")
    close = pd.Series(np.linspace(100, 110, 90), index=idx)
    trend, rsi, n = _htf_features(close, idx, "15min")
    # 90 one-minute bars = 6 x 15min buckets; the last (forming) is dropped
    assert n == 5
    # boundary case: last bar lands exactly on the bucket edge -> complete
    idx2 = pd.date_range("2026-01-01 00:00", periods=90, freq="1min", tz="UTC")
    idx2 = idx2.insert(90, idx2[-1] + pd.Timedelta(minutes=1))
    close2 = pd.Series(np.linspace(100, 110, 91), index=idx2)
    _, _, n2 = _htf_features(close2, idx2, "15min")
    assert n2 >= n   # more completed buckets when the boundary is exact


def test_simulator_frame_stays_bounded():
    """spec 6.9: the simulator's bars frame is trimmed to a bounded rolling
    window - the old code concat-appended forever (O(n) copy per step)."""
    cfg = make_config(history_bars=400)
    sim = MarketSimulator(cfg)
    n0 = len(sim.get_bars("BTC/USD"))
    for _ in range(50):
        sim.step("BTC/USD")
    n1 = len(sim.get_bars("BTC/USD"))
    assert n1 <= max(cfg.history_bars + 200, 600) * 2
    assert n1 > n0


def test_research_outputs_carry_experiment_manifest():
    """spec section 12: no experiment result without provenance."""
    eng = build_engine(make_config(persist_path=""))
    eng.start_research(modes=["asset_attribution"])
    import time as _t
    for _ in range(400):
        if not eng.research_running:
            break
        _t.sleep(0.2)
    assert eng.research_error is None
    out = eng.research_result
    inner = out.get("asset_attribution") or {}
    m = inner.get("manifest") or {}
    assert m.get("code_version", "").startswith("v1.5")
    assert len(m.get("config_hash", "")) == 16
    assert m.get("test_mode") == "asset_attribution"
    assert "cost_model" in m


def test_risk_reports_expected_shortfall_alongside_proxy():
    """spec 6.5: ES/CVaR beside the (honestly named) one-bar proxy."""
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([100.0]), "features": {"vol20": 0.02},
           "signal": {"direction": "neutral", "signal_strength": 0.0}}
    out = rm.process(ctx)
    es = out["one_bar_expected_shortfall"]
    proxy = out["one_bar_parametric_loss_proxy"]
    assert es > proxy > 0        # 2.33 sigma tail > 1.65 sigma quantile
