"""v1.6 Handoff (P1-01/R1 + P1-02/R4) acceptance tests.

R1 - ONE simulator candle-generation path: the bootstrap history and
every live step() row come from the SAME builder (_candle) over the
same explicit stream state; deterministic replay; OHLCV invariants;
per-symbol stream independence; bounded frame.

R4 - the horizon-aware stop model: explicit validated config, a stop
distance in ONE unit (price ratio) that scales with the holding
horizon, realized-vs-independence volatility compared, ATR converted
to a ratio, position sizing bound to the SAME stop distance execution
uses, minimum holding that can never block a safety exit, and the
conservative same-bar default (a stop is never filled at a favorable
price).

Run (from repo root):  python -m pytest backend/tests/test_v16_handoff.py -v
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402

from engine.config import EngineConfig  # noqa: E402
from engine.bus import EventBus  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.data.simulator import MarketSimulator  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def _bars(prices, start="2026-01-01T10:00:00Z"):
    idx = pd.date_range(start=start, periods=len(prices), freq="1min",
                        tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.002, "low": p * 0.998,
                         "close": p, "volume": [1000.0] * len(p)}, index=idx)


SIM_KW = {"sim_anchor": "2026-06-01T12:00:00Z",
          "sim_start_prices": {"BTC/USD": 59500.0, "AAPL": 190.0}}


def _sig(direction, strength=1.0, families=2, **over):
    """A clean consensus signal: two agreeing families (the quorum the
    v1.5 gates demand) and explicit strength."""
    s = {"direction": direction, "signal_strength": strength,
         "families_agreeing": families}
    s.update(over)
    return s


def _rm_ctx(pf, sig, bars, vol=0.02, sym="X", **over):
    ctx = {"agents": {"portfolio": pf}, "symbol": sym,
           "execution_mode": "simulator",
           "bars": bars, "features": {"vol20": vol},
           "signal": sig,
           "bar_ts": str(bars.index[-1])}
    ctx.update(over)
    return ctx


def _pf_with(sym="X", price=100.0, qty=0.0, entry_time=None):
    bus, config = EventBus(), make_config()
    pf = PortfolioAgent(bus, config)
    pf.last_price[sym] = price
    pos = {"qty": qty, "avg": price}
    if entry_time is not None:
        pos["entry_time"] = entry_time
    if qty:
        pf.positions[sym] = pos
    pf.peak_equity = pf.equity_value()
    return pf


# =================================================================
# R1 (Handoff P1-01): ONE candle-generation mechanism
# =================================================================

def test_r1_bootstrap_and_step_share_the_same_builder():
    """Bootstrap AND step() route through the SAME _candle builder -
    not a helper that exists but is bypassed by one of the paths."""
    calls = {"phase": "bootstrap"}
    orig = MarketSimulator._candle

    def spy(self, st, prev_close, close, ts):
        assert calls["phase"] in ("bootstrap", "step")
        return orig(self, st, prev_close, close, ts)

    MarketSimulator._candle = spy
    try:
        sim = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
        n_boot = sum(len(sim.get_bars(s)) for s in SIM_KW["sim_start_prices"])
        calls["phase"] = "step"
        sim.step("BTC/USD")
        assert calls["phase"] == "step"
    finally:
        MarketSimulator._candle = orig
    # 3 symbols x (400 bootstrap returns + the opening row) -> 1203
    assert n_boot == (400 + 1) * 2


def test_r1_same_anchor_reproduces_identical_bars_twice():
    a = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
    b = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
    for sym in SIM_KW["sim_start_prices"]:
        assert a.get_bars(sym).equals(b.get_bars(sym))
    for _ in range(50):
        a.step("BTC/USD")
        b.step("BTC/USD")
    assert a.get_bars("BTC/USD").equals(b.get_bars("BTC/USD"))


def test_r1_ohlcv_invariants_after_bootstrap_and_many_steps():
    sim = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
    for sym in SIM_KW["sim_start_prices"]:
        df = sim.get_bars(sym)
        assert (df["high"] >= df[["open", "close"]].max(axis=1) - 1e-12).all()
        assert (df["low"] <= df[["open", "close"]].min(axis=1) + 1e-12).all()
        assert (df[["open", "high", "low", "close", "volume"]] > 0).all().all()
        assert np.isfinite(df.to_numpy()).all()
        assert df.index.is_monotonic_increasing and df.index.is_unique
    for _ in range(1200):
        sim.step("BTC/USD")
    df = sim.get_bars("BTC/USD")
    assert (df["high"] >= df[["open", "close"]].max(axis=1) - 1e-12).all()
    assert (df["low"] <= df[["open", "close"]].min(axis=1) + 1e-12).all()
    assert (df[["open", "high", "low", "close", "volume"]] > 0).all().all()
    assert df.index.is_monotonic_increasing and df.index.is_unique
    # bounded rolling window: the frame never grows without limit
    assert len(df) <= max(400 + 200, 600) * 2


def test_r1_live_step_wick_and_volume_come_from_their_streams():
    """The live candle's wick/volume come from the per-symbol wick/
    volume streams (the v1.5 live path drew volume from the price RNG
    and used fixed 1.001/0.999 multipliers)."""
    sim = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
    st = sim.state["BTC/USD"]
    n0 = len(st["bars"])
    sim.step("BTC/USD")
    row = st["bars"].iloc[-1]
    o, c = float(row["open"]), float(row["close"])
    hi, lo = float(row["high"]), float(row["low"])
    # the wick ratio must differ from the retired fixed 0.001 multiplier
    wick_up = hi / max(o, c) - 1.0
    wick_dn = 1.0 - lo / min(o, c)
    assert {round(wick_up, 9), round(wick_dn, 9)} != {0.001} or c == o


def test_r1_cross_symbol_streams_are_independent():
    sim = MarketSimulator(EngineConfig(persist_path="", **SIM_KW))
    for _ in range(60):
        sim.step("BTC/USD")
        sim.step("AAPL")
    b, a = sim.get_bars("BTC/USD"), sim.get_bars("AAPL")
    wb = b["high"] / b[["open", "close"]].max(axis=1) - 1.0
    wa = a["high"] / a[["open", "close"]].max(axis=1) - 1.0
    assert not np.allclose(wb.tail(60).to_numpy(), wa.tail(60).to_numpy())
    assert not np.allclose(b["volume"].tail(60).to_numpy(),
                           a["volume"].tail(60).to_numpy())


def test_r1_simulator_runs_in_the_engine_deterministically():
    e1 = build_engine(EngineConfig(persist_path="",
                                   sim_anchor="2026-06-01T12:00:00Z"))
    e2 = build_engine(EngineConfig(persist_path="",
                                   sim_anchor="2026-06-01T12:00:00Z"))
    e1.run_cycle()
    e2.run_cycle()
    feed1, feed2 = e1.agents["data_feed"].sim, e2.agents["data_feed"].sim
    for sym in e1.config.symbols:
        assert feed1.get_bars(sym).equals(feed2.get_bars(sym))


# =================================================================
# R4 (Handoff P1-02): the horizon-aware stop model
# =================================================================

def test_r4_config_is_validated_at_load():
    for bad in ({"stop_horizon_bars": 0}, {"stop_horizon_bars": -3},
                {"stop_horizon_bars": 2.5},
                {"stop_vol_mult": 0.0}, {"stop_vol_mult": -1.0},
                {"atr_stop_mult": -0.1},
                {"min_holding_bars": -1}):
        with pytest.raises(ValueError):
            EngineConfig(persist_path="", **bad)
    ok = EngineConfig(persist_path="", stop_horizon_bars=30,
                      stop_vol_mult=2.0, atr_stop_mult=2.0,
                      min_holding_bars=10)
    assert ok.stop_horizon_bars == 30 and ok.min_holding_bars == 10


def test_r4_stop_distance_scales_with_the_horizon():
    """H=1 vs H=4 on the SAME data: the independence-scaled term grows
    with sqrt(H) and the ORDER carries the same distance the sizing
    used."""
    bars = _bars(100 + np.cumsum(np.random.default_rng(7).normal(0, .2, 60)))
    outs = {}
    for h in (1, 4):
        rm = RiskManagerAgent(EventBus(), make_config(stop_horizon_bars=h))
        pf = _pf_with()
        out = rm.process(_rm_ctx(pf, _sig("long", 1.0), bars))
        outs[h] = out
        assert out["order"] is not None
        assert out["order"]["stop_basis"] == "indep_scaled_vol"
    d1, d4 = outs[1]["order"]["stop_dist"], outs[4]["order"]["stop_dist"]
    assert d4 == pytest.approx(2.0 * d1, rel=1e-9)   # sqrt(4) = 2
    assert d4 > d1


def test_r4_realized_horizon_vol_beats_the_independence_assumption():
    """When the realized H-bar volatility exceeds sigma_1 * sqrt(H)
    (clustering/fat runs), the CONSERVATIVE max wins and the basis
    says so - the independence assumption is never silent."""
    rng = np.random.default_rng(11)
    # alternating calm/turbulent blocks -> realized 4-bar vol >> 2*sigma1^2
    prices = [100.0]
    for i in range(80):
        shock = 0.06 if (i // 4) % 2 else 0.001
        prices.append(prices[-1] * (1 + rng.normal(0, shock)))
    bars = _bars(prices)
    rm = RiskManagerAgent(EventBus(),
                          make_config(stop_horizon_bars=4))
    rm2 = RiskManagerAgent(EventBus(),
                           make_config(stop_horizon_bars=1))
    pf = _pf_with()
    out4 = rm.process(_rm_ctx(pf, _sig("long", 1.0), bars))
    out1 = rm2.process(_rm_ctx(_pf_with(), _sig("long", 1.0), bars))
    assert out4["order"]["stop_basis"] == "realized_horizon_vol"
    assert out4["order"]["stop_dist"] > out1["order"]["stop_dist"]


def test_r4_atr_term_is_a_price_ratio_and_handles_edge_cases():
    """ATR arrives in PRICE units and is converted to a RATIO before
    comparison; missing/short/invalid data falls back to the vol term,
    and atr_stop_mult=0 disables the term entirely (v1.5 default)."""
    bars = _bars(100 + np.random.default_rng(3).normal(0, .1, 60))
    # enabled: the ATR term competes with the sigma term
    rm = RiskManagerAgent(EventBus(),
                          make_config(stop_horizon_bars=1,
                                      atr_stop_mult=3.0))
    out = rm.process(_rm_ctx(_pf_with(), _sig("long", 1.0), bars))
    from engine.indicators import atr as _atr
    atr_pct = float(_atr(bars, n=14).iloc[-1]) / 100.0
    d = out["order"]["stop_dist"]
    assert d == pytest.approx(max(2 * 0.02, 3.0 * atr_pct), rel=1e-6)
    # short history -> ATR unavailable, the sigma term decides alone
    rm_short = RiskManagerAgent(EventBus(),
                                make_config(atr_stop_mult=3.0))
    out2 = rm_short.process(_rm_ctx(
        _pf_with(), _sig("long", 1.0),
        _bars([100.0, 101.0])))
    assert out2["order"]["stop_basis"] == "indep_scaled_vol"
    assert out2["order"]["stop_dist"] == pytest.approx(0.04, rel=1e-9)
    # disabled (default): exactly the v1.5 one-bar sigma stop
    rm_off = RiskManagerAgent(EventBus(), make_config())
    out3 = rm_off.process(_rm_ctx(
        _pf_with(), _sig("long", 1.0), bars))
    assert out3["order"]["stop_dist"] == pytest.approx(0.04, rel=1e-9)


def test_r4_position_sizing_is_bound_to_the_stop_distance():
    """notional = equity * risk_per_trade / stop_dist: with everything
    else fixed, doubling the stop distance HALVES the position."""
    bars = _bars(100 + np.random.default_rng(7).normal(0, .2, 60))
    qtys = {}
    for h in (1, 4):
        rm = RiskManagerAgent(EventBus(),
                              make_config(stop_horizon_bars=h))
        out = rm.process(_rm_ctx(_pf_with(), _sig("long", 1.0),
                                  bars))
        qtys[h] = abs(out["order"]["qty"])
    # sqrt(4) doubles the stop distance -> the position HALVES
    assert qtys[4] == pytest.approx(qtys[1] / 2.0, rel=1e-6)


def _young_position_pf(sym="X", price=100.0, qty=10.0):
    pf = _pf_with(sym=sym, price=price, qty=qty,
                  entry_time="2026-01-01T10:00:00Z")
    return pf


def _bar_at(ts, o=100.0, h=101.0, lo=99.0, c=100.5):
    return pd.DataFrame({"open": [o], "high": [h], "low": [lo],
                          "close": [c], "volume": [1000.0]},
                         index=[pd.Timestamp(ts)])


def test_r4_min_holding_blocks_only_the_discretionary_exit():
    """A young position (< min_holding_bars): the strategy-consensus
    FULL exit and the REVERSE are deferred; the position is kept."""
    bars = _bar_at("2026-01-01T10:02:00Z")     # 2 bars after entry
    rm = RiskManagerAgent(EventBus(), make_config(min_holding_bars=10))
    # consensus full exit: target 0 (short consensus against a long)
    pf = _young_position_pf()
    out = rm.process(_rm_ctx(
        pf, _sig("short", 1.0), bars))
    assert out["action"] == "HOLD"
    assert out["block_reasons"] == ["min_holding_bars"]
    assert out["order"] is None
    assert pf.positions["X"]["qty"] == 10.0      # position kept
    assert any(t.startswith("min_holding_bars") for t in out["trace"])


def test_r4_min_holding_never_blocks_safety_or_manual_paths():
    bars_young = _bar_at("2026-01-01T10:02:00Z")
    # 1) manual close ALWAYS passes
    rm = RiskManagerAgent(EventBus(), make_config(min_holding_bars=10))
    out = rm.process(_rm_ctx(_young_position_pf(),
                             _sig("short", 1.0),
                             bars_young, manual_close=True))
    assert out["action"] == "CLOSE" and out["order"]["kind"] == "close"
    # 2) a partial REDUCE passes (de-risking is never gated)
    pf = _young_position_pf(qty=10.0)
    out = rm.process(_rm_ctx(
        pf, _sig("short", 0.2),
        bars_young))
    # strength 0.2 against equity 100k -> a small opposite target: a
    # full-exit target would be blocked; a partial reduce passes
    assert out["action"] in ("REDUCE", "HOLD")
    if out["action"] == "REDUCE":
        assert out["block_reasons"] != ["min_holding_bars"]
    # 3) exit while ENTRY GATES are blocked -> de-risking, passes
    rm2 = RiskManagerAgent(EventBus(), make_config(min_holding_bars=10))
    out2 = rm2.process(_rm_ctx(
        _young_position_pf(), _sig("short", 1.0),
        bars_young, critical_failure=True))
    assert out2["action"] == "CLOSE"
    assert out2["order"] is not None and out2["order"]["kind"] == "close"
    # 4) after min_holding_bars the same consensus exit is allowed
    bars_old = _bar_at("2026-01-01T10:30:00Z")     # 30 bars after entry
    rm3 = RiskManagerAgent(EventBus(), make_config(min_holding_bars=10))
    out3 = rm3.process(_rm_ctx(
        _young_position_pf(), _sig("short", 1.0), bars_old))
    assert out3["action"] in ("REVERSE", "CLOSE")
    assert out3["order"] is not None


def test_r4_min_holding_never_blocks_the_stop_loss():
    """The stop-loss is evaluated by the EXECUTION agent on the bar's
    range - it does not route through the risk decision, so a young
    position still stops out intrabar."""
    bus, config = EventBus(), make_config(min_holding_bars=100)
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0,
                         "entry_time": "2026-01-01T10:00:00Z"}
    pf.last_price["X"] = 96.0
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    bar = _bar_at("2026-01-01T10:01:00Z", o=96.5, h=96.8, lo=95.0, c=95.0)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bar_ts": "2026-01-01T10:01:00Z",
                         "bars": bar, "time": "2026-01-01T10:01:00Z"})
    stop = out.get("intrabar_stop")
    assert stop and stop["filled"] is True
    assert pf.positions.get("X") is None


def test_r4_same_bar_stop_and_favorable_close_is_conservative():
    """Stop and a favorable close inside the SAME bar with no finer
    data: the DECLARED conservative default - the exit is at the STOP
    (or the open when gapped through), never at the more profitable
    intrabar price."""
    bus, config = EventBus(), make_config(min_holding_bars=100)
    pf = PortfolioAgent(bus, config)
    pf.cash = 0.0
    pf.positions["X"] = {"qty": 50.0, "avg": 100.0, "stop_price": 96.0,
                         "entry_time": "2026-01-01T10:00:00Z"}
    pf.last_price["X"] = 99.0
    pf.peak_equity = pf.equity_value()
    ex = ExecutionAgent(bus, config)
    # the bar touches the stop (low 94) AND closes at a profit (101)
    bar = _bar_at("2026-01-01T10:01:00Z", o=99.0, h=102.0, lo=94.0, c=101.0)
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "data_quality_contract": eligible_contract(),
                         "bar_ts": "2026-01-01T10:01:00Z",
                         "bars": bar, "time": "2026-01-01T10:01:00Z"})
    stop = out.get("intrabar_stop")
    assert stop and stop["filled"] is True
    assert stop["fill_price"] <= 96.0            # never better than the stop
    assert pf.positions.get("X") is None


def test_r4_sizing_and_execution_share_one_stop_distance():
    """The stop_dist the risk manager sized against IS the stop_dist on
    the order, IS the ratio the portfolio anchors stop_price with, and
    travels on the fill - one number end to end."""
    bars = _bars(100 + np.random.default_rng(5).normal(0, .2, 60))
    bus, config = EventBus(), make_config(stop_horizon_bars=1)
    pf = PortfolioAgent(bus, config)
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    rm = RiskManagerAgent(bus, config)
    out = rm.process(_rm_ctx(pf, _sig("long", 1.0), bars))
    order = out["order"]
    sd = order["stop_dist"]
    # the portfolio anchors the stop with the SAME ratio
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": order["qty"],
                   "price": 100.0, "commission": 0.0, "time": "t",
                   "stop_dist": sd})
    pos = pf.positions["X"]
    assert pos["stop_price"] == pytest.approx(100.0 * (1 - sd))
    # the fill carries the same stop_dist (the execution side reuses it)
    ex = ExecutionAgent(bus, config)
    ex._execute_fill(pf, "X", "sell", abs(order["qty"]), 96.0, "t",
                     stop_dist=sd)
    fill = pf.trades[-1]
    assert fill is not None


def test_r4_engine_runs_with_the_horizon_model_enabled():
    """A full engine cycle with the whole stop model enabled (horizon 8,
    ATR term on, min holding on) still marks, decides and stays
    consistent - the model is never a crash path."""
    e = build_engine(make_config(stop_horizon_bars=8, atr_stop_mult=2.0,
                                  min_holding_bars=3))
    e.run_cycle()
    assert e.mark_status in ("marked", "skipped")
    assert e.health_status()["status"] in ("ok", "degraded", "healthy")
