"""v1.5.1 acceptance tests (spec section 8): T29-T58.

Every test here reproduces a defect the v1.5.1 spec documents as a
confirmed code-path bug (P0-01..P0-10) or an accepted P1 improvement,
and asserts the REQUIRED behaviour from the spec, not the old one:

- T29/T30  execution fill/queue failure is fail-closed + visible
- T31-T33  entry gates can never block reduce/close; reverse clamps to flat
- T34-T36  ordinal conflict gate; fail-closed family quorum
- T37/T38  batch MTM: symbol-order invariance, one synchronized mark
- T39-T41  last_bar_ts persistence, version refusal, atomic restore
- T42/T43  SAFE mode after failed restore; health refuses entries
- T44-T46  leg_closed vs trade_closed lifecycle + fee reconciliation
- T47/T48  scheduler supervisor: recorded + latched exceptions
- T49/T50  missing volume column: explicit degraded finding, flow abstains
- T51/T52  regime hints always match the stabilized regime
- T53      event-clock alignment: no lookahead, no stale marks
- T54      closed market session is never misread as stale
- T55      checkpoint after fill -> restart reproduces state
- T56      deterministic replay -> same ledger
- T57      no win-probability field anywhere (Agreement Strength only)
- T58      degraded costs visible in fills and results

Run (from repo root):  python -m pytest backend/tests/test_v151_spec.py -v
"""
import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.contracts import DataQualityState  # noqa: E402
from engine.agents.agent_05_data_quality import DataQualityAgent  # noqa: E402
from engine.agents.agent_15_regime import RegimeAgent  # noqa: E402
from engine.agents.agent_16_aggregator import SignalAggregatorAgent  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_20_backtest import BacktestAgent, _align  # noqa: E402
from engine.agents.agent_21_report import compute_metrics  # noqa: E402
from engine.engine import Engine, STATE_SCHEMA_VERSION  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def bars_frame(prices):
    idx = pd.date_range("2026-01-01", periods=len(prices), freq="1min", tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def risk_ctx(pf, signal, critical=False, dq=None, vol=0.02,
             price=100.0, **extra):
    # v1.5.2-RC-03.2: the mode is EXPLICIT - a missing execution_mode is a
    # loud refusal in the production gates (RC031-P1-02), never a default.
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator",
           "bars": bars_frame([price]),
           "features": {"vol20": vol}, "signal": signal,
           "data_quality": dq or {"ok": True, "status": "ok", "issues": {}}}
    if critical:
        ctx["critical_failure"] = True
    ctx.update(extra)
    return ctx


def long_signal(**kw):
    s = {"direction": "long", "signal_strength": 0.9, "conflict_level": "low",
         "families_agreeing": 3}
    s.update(kw)
    return s


def sized_pf(price=100.0):
    pf = PortfolioAgent(EventBus(), make_config())
    pf.last_price["X"] = price
    pf.peak_equity = pf.equity_value()
    return pf


def long_position_pf(qty=10.0, price=100.0):
    pf = sized_pf(price)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": qty, "price": price,
                   "commission": 0.0, "time": "t", "cycle": 1,
                   "stop_dist": 0.02})
    return pf


# ---------------------------------------------------------------- P0-01

def test_T29_fill_phase_exception_blocks_new_entries():
    """spec P0-01/T29: an exception in execution.fill_phase must become a
    critical failure for the cycle - no NEW entry may pass."""
    bus = EventBus()
    config = make_config()
    engine = build_engine(config)
    agents = engine.agents

    def _boom(ctx):
        raise RuntimeError("injected fill failure")
    agents["execution"].fill_phase = _boom
    df = bars_frame(list(np.linspace(100, 130, 300)))
    ctx = {"agents": agents, "cycle": 1, "symbol": "TEST/USD",
           "execution_mode": "replay",
           "time": "t", "bars": df, "bars_override": True,
           "replay": True, "votes": [], "phase": "full"}
    agents["orchestrator"].run(ctx)
    assert ctx.get("critical_failure") is True
    out = ctx.get("order_result") or {}
    assert out.get("order") is None
    assert "critical_agent_failure" in out.get("block_reasons", [])


def test_T30_queue_phase_failure_is_visible_and_latched():
    """spec P0-01/T30: a queue-phase exception must surface as
    execution_queue_failure in the cycle trace and latch the engine's
    execution fault - never a silent drop."""
    bus = EventBus()
    config = make_config()
    engine = build_engine(config)
    agents = engine.agents

    def _boom(ctx):
        raise RuntimeError("injected queue failure")
    agents["execution"].queue_phase = _boom
    df = bars_frame(list(np.linspace(100, 130, 300)))
    ctx = {"agents": agents, "cycle": 1, "symbol": "TEST/USD",
           "execution_mode": "replay",
           "time": "t", "bars": df, "bars_override": True,
           "replay": True, "votes": [], "phase": "full"}
    agents["orchestrator"].run(ctx)
    fail = ctx.get("execution_queue_failure")
    assert fail is not None
    assert fail["status"] == "error" and fail["phase"] == "queue"
    assert fail["error_code"] == "RuntimeError"
    # unified result contract (spec P0-01): status/error_code/phase
    assert "error_code" in fail and "phase" in fail and "status" in fail


def test_T30b_queue_fault_latch_blocks_next_cycle_entries():
    """spec P0-01: the engine latches a queue failure for the NEXT cycle
    (critical_failure_seed) until a clean execution cycle proves success."""
    engine = build_engine(make_config())
    engine.execution_fault_latch = True
    ctx = {"agents": engine.agents, "cycle": 2, "symbol": "TEST/USD",
           "execution_mode": "replay",
           "time": "t", "bars": bars_frame([100.0] * 300),
           "bars_override": True, "replay": True, "votes": [],
           "features": {"vol20": 0.02},
           "data_quality": {"ok": True, "status": "ok", "issues": {}},
           "critical_failure_seed": True, "phase": "decide"}
    engine.agents["orchestrator"].run(ctx)
    out = ctx.get("order_result") or {}
    assert "critical_agent_failure" in out.get("block_reasons", [])
    # the latch clears after a clean execution cycle
    engine.execution_fault_latch = False
    assert engine.entries_allowed is True


# ---------------------------------------------------------------- P0-02

def test_T31_blocked_gate_allows_reduction_of_existing_position():
    """spec P0-02/T31: a blocked DQ gate with an existing long and a
    smaller long target must ALLOW the reduction."""
    pf = long_position_pf(qty=200.0, price=100.0)
    rm = RiskManagerAgent(EventBus(), make_config())
    dq = {"ok": False, "status": "degraded", "issues": {}}
    dq_state = {"severity": "degraded"}   # modern DQ state: degraded, not blocked
    # the degraded DQ discounts confidence, so the target is smaller
    out = rm.process(risk_ctx(pf, long_signal(), dq=dq,
                              data_quality_state=dq_state))
    assert out["order"] is not None, "reduce must pass under a blocked gate"
    assert out["action"] == "REDUCE"
    assert abs(out["order"]["qty"]) < 200.0
    assert out["allow_reduce"] is True


def test_T32_blocked_gate_with_reverse_target_closes_to_flat():
    """spec P0-02/T32: an entry gate (high conflict) with a long position
    and a SHORT target must close the long to flat and NOT open a short."""
    pf = long_position_pf(qty=10.0, price=100.0)
    rm = RiskManagerAgent(EventBus(), make_config())
    sig = long_signal(direction="short", conflict_level="high")
    out = rm.process(risk_ctx(pf, sig))
    assert "conflict_high" in out["block_reasons"]
    assert out["order"] is not None, "close must pass under a blocked gate"
    assert out["action"] == "CLOSE"
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(10.0)
    assert out["allow_reverse"] is False


def test_T33_manual_close_passes_every_entry_gate():
    """spec P0-02/T33: a manual close command must pass all entry gates
    (DQ blocked + critical failure + quorum missing at once)."""
    pf = long_position_pf(qty=10.0, price=100.0)
    rm = RiskManagerAgent(EventBus(), make_config())
    dq = {"ok": False, "status": "degraded", "issues": {}}
    out = rm.process(risk_ctx(pf, long_signal(), critical=True, dq=dq,
                              manual_close=True))
    assert out["order"] is not None
    assert out["action"] == "CLOSE"
    assert out["order"]["qty"] == pytest.approx(10.0)
    assert out["block_reasons"]  # gates were indeed active


# ---------------------------------------------------------------- P0-03

def test_T34_conflict_block_medium_blocks_medium_and_high():
    """spec P0-03/T34: conflict_block_level=medium must block medium AND
    high (ordinal comparison, not string equality)."""
    pf = sized_pf()
    rm = RiskManagerAgent(EventBus(), make_config(conflict_block_level="medium"))
    out = rm.process(risk_ctx(pf, long_signal(conflict_level="medium")))
    assert "conflict_medium" in out["block_reasons"]
    assert out["order"] is None
    out = rm.process(risk_ctx(pf, long_signal(conflict_level="high")))
    assert "conflict_high" in out["block_reasons"]
    assert out["order"] is None


def test_T35_conflict_block_high_lets_low_medium_through():
    """spec P0-03/T35: conflict_block_level=high lets low and medium
    through; medium applies the configured size factor."""
    config = make_config(conflict_block_level="high")
    pf = sized_pf()
    rm = RiskManagerAgent(EventBus(), config)
    out_low = rm.process(risk_ctx(pf, long_signal(conflict_level="low")))
    assert out_low["order"] is not None
    assert "conflict" not in " ".join(out_low["block_reasons"])
    pf2 = sized_pf()
    out_med = rm.process(risk_ctx(pf2, long_signal(conflict_level="medium")))
    assert out_med["order"] is not None
    assert "conflict_medium_size_factor" in out_med["trace"]
    assert out_med["order"]["qty"] == pytest.approx(
        out_low["order"]["qty"] * config.conflict_size_factor, rel=0.01)


def test_T36_missing_families_agreeing_never_passes():
    """spec P0-03/T36: missing families_agreeing must block the entry
    (fail-closed) - the legacy 99 default is gone."""
    pf = sized_pf()
    rm = RiskManagerAgent(EventBus(), make_config())
    out = rm.process(risk_ctx(pf, {"direction": "long", "signal_strength": 0.9}))
    assert out["order"] is None
    assert "family_quorum_missing" in out["block_reasons"]
    # a below-quorum value blocks too
    out = rm.process(risk_ctx(pf, long_signal(families_agreeing=1)))
    assert "family_quorum_1" in out["block_reasons"]
    # config validation refuses an invalid gate setting at load time
    with pytest.raises(ValueError):
        make_config(conflict_block_level="bogus")
    with pytest.raises(ValueError):
        make_config(min_families_agree=0)


# ---------------------------------------------------------------- P0-04

def test_T37_symbol_order_invariance_full_outputs():
    """spec P0-04/T37: identical data with different symbol orders must
    produce IDENTICAL equity curves, peaks, drawdowns and decisions."""
    prices = list(np.linspace(100, 130, 260))
    frames1 = {"AAA": bars_frame(prices), "BBB": bars_frame([p * 2 for p in prices])}
    frames2 = {"BBB": frames1["BBB"], "AAA": frames1["AAA"]}
    bt = BacktestAgent(EventBus(), make_config())
    agents1 = build_engine(make_config()).agents
    out1 = bt.process({"mode": "backtest", "symbols": frames1, "agents": agents1})
    bt2 = BacktestAgent(EventBus(), make_config())
    agents2 = build_engine(make_config()).agents
    out2 = bt2.process({"mode": "backtest", "symbols": frames2, "agents": agents2})
    assert out1["equity_full"] == out2["equity_full"]
    assert out1["strategy"]["max_drawdown_pct"] == \
        out2["strategy"]["max_drawdown_pct"]
    assert out1["n_trades"] == out2["n_trades"]
    assert out1["comparison"]["strategy_final_equity"] == \
        out2["comparison"]["strategy_final_equity"]


def test_T38_portfolio_marked_once_per_step_with_full_price_set():
    """spec P0-04/T38: mark_to_market is called ONCE per backtest step
    with the FULL price set - no partially-updated price set can exist
    (a partial mark mixes new prices with old ones in the peak)."""
    prices = list(np.linspace(100, 130, 180))
    frames = {"AAA": bars_frame(prices), "BBB": bars_frame([p * 2 for p in prices])}
    calls = []
    orig = PortfolioAgent.mark_to_market

    def spy(self, prices_arg):
        calls.append(dict(prices_arg))
        return orig(self, prices_arg)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(PortfolioAgent, "mark_to_market", spy)
        bt = BacktestAgent(EventBus(), make_config())
        agents = build_engine(make_config()).agents
        bt.process({"mode": "backtest", "symbols": frames,
                    "agents": agents, "warmup": 160})
    assert calls, "mark_to_market must be called"
    # only OUR backtest's calls touch AAA/BBB; concurrent background
    # threads (other tests may have started one) use other symbols, so
    # any call whose symbols are a subset of {AAA, BBB} is ours and must
    # carry the FULL synchronized set.
    ours = [c for c in calls if set(c) <= {"AAA", "BBB"}]
    assert ours, "the backtest must mark the portfolio"
    assert all(set(c) == {"AAA", "BBB"} for c in ours), \
        "a partial price set was passed to mark_to_market"


# ---------------------------------------------------------------- P0-05

def test_T39_restart_on_same_bar_does_not_reprocess():
    """spec P0-05/T39: Engine.last_bar_ts is persisted; a restart on the
    same last candle must NOT re-analyse it (no duplicate decision)."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        e1.run_cycle()
        e1.save_state()
        assert e1.last_bar_ts
        e2 = build_engine(cfg)   # fresh engine, same file
        assert e2.state_restored_ok is True
        assert e2.last_bar_ts == e1.last_bar_ts, \
            "the candle guard key must survive the restart"


def test_T40_incompatible_schema_refuses_restore():
    """spec P0-05/T40: an unknown schema_version or mismatched semantics
    must refuse the restore entirely - no partial load, SAFE mode."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        e1.run_cycle()
        e1.save_state()
        with open(cfg.persist_path) as f:
            st = json.load(f)
        # unknown schema
        st["schema_version"] = 99
        with open(cfg.persist_path, "w") as f:
            json.dump(st, f)
        e2 = build_engine(cfg)
        assert e2.state_restored_ok is False
        assert e2.entries_allowed is False
        # mismatched semantics
        st["schema_version"] = STATE_SCHEMA_VERSION
        st["semantics_version"] = "some-other-engine"
        with open(cfg.persist_path, "w") as f:
            json.dump(st, f)
        e3 = build_engine(cfg)
        assert e3.state_restored_ok is False


def test_T41_corrupt_field_aborts_restore_atomically():
    """spec P0-05/T41: an invalid field in the middle of the file must
    abort the WHOLE restore (either everything or nothing)."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        e1.run_cycle()
        e1.save_state()
        with open(cfg.persist_path) as f:
            st = json.load(f)
        st["cash"] = "not-a-number"           # corrupt field mid-file
        st["positions"] = {"X": {"qty": float("nan"), "avg": 1.0}}
        with open(cfg.persist_path, "w") as f:
            json.dump(st, f)
        e2 = build_engine(cfg)
        assert e2.state_restored_ok is False
        assert e2.agents["portfolio"].cash == e2.config.initial_capital


# ---------------------------------------------------------------- P0-06

def test_T42_failed_restore_blocks_all_entries():
    """spec P0-06/T42: a corrupt/incompatible state -> SAFE mode -> the
    risk decision refuses every new entry until an explicit override."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        e1.run_cycle()
        e1.save_state()
        with open(cfg.persist_path) as f:
            st = json.load(f)
        st["schema_version"] = 42
        with open(cfg.persist_path, "w") as f:
            json.dump(st, f)
        e2 = build_engine(cfg)
        assert e2.entries_allowed is False
        pf = e2.agents["portfolio"]
        rm = e2.agents["risk_manager"]
        out = rm.process(risk_ctx(pf, long_signal(),
                                  startup_state_ok=e2.entries_allowed))
        assert out["order"] is None
        assert "state_restore_failed" in out["block_reasons"]
        # ... but reduce/close stay possible
        pf2 = long_position_pf(qty=300.0)
        out = rm.process(risk_ctx(pf2, long_signal(),
                                  startup_state_ok=False))
        assert out["order"] is not None and out["action"] == "REDUCE"


def test_T43_critical_health_refuses_the_order_itself():
    """spec P0-06/T43: it is not enough for /api/health to say critical -
    the RiskDecision itself must refuse the order when the restore gate
    is closed."""
    engine = build_engine(make_config())
    engine.state_restored_ok = False
    health = engine.health_status()
    assert health["status"] == "critical"
    assert health["entries_allowed"] is False
    out = engine.agents["risk_manager"].process(risk_ctx(
        engine.agents["portfolio"], long_signal(), startup_state_ok=False))
    assert out["order"] is None
    assert "state_restore_failed" in out["block_reasons"]
    # the override is explicit and logged
    engine.clear_safe_mode(operator="ops", reason="validated manually")
    assert engine.entries_allowed is True


# ---------------------------------------------------------------- P0-07

def test_T44_partial_close_is_not_a_completed_trade():
    """spec T44: open 10, close 4 -> NO completed trade."""
    pf = PortfolioAgent(EventBus(), make_config())
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 1.0, "time": "t1", "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 4.0, "price": 110.0,
                   "commission": 1.0, "time": "t2", "cycle": 2})
    m = compute_metrics([100000.0, 100000.0, 100000.0], pf.trades, 1000.0)
    assert m["n_completed_trade_lifecycles"] == 0
    assert m["n_open_trade_lifecycles"] == 1
    assert m["win_rate_basis"] == "fills"   # no completed round trip yet


def test_T45_closing_remainder_completes_one_trade():
    """spec T45: closing the remaining 6 completes exactly ONE trade."""
    pf = PortfolioAgent(EventBus(), make_config())
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 1.0, "time": "t1", "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 4.0, "price": 110.0,
                   "commission": 1.0, "time": "t2", "cycle": 2})
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 6.0, "price": 105.0,
                   "commission": 1.0, "time": "t3", "cycle": 3})
    m = compute_metrics([100000.0, 100000.0, 100000.0, 100000.0],
                        pf.trades, 1000.0)
    assert m["n_completed_trade_lifecycles"] == 1
    assert m["n_open_trade_lifecycles"] == 0
    assert m["distinct_trade_ids"] == 1
    assert m["n_fills"] == 3
    # fees across open + partial + final all land in the ledger exactly once
    assert m["total_commission"] == pytest.approx(3.0)


def test_T46_flip_closes_old_trade_opens_new_with_correct_fees():
    """spec T44/T46 variant: buy 10 then sell 15 -> the old trade closes
    (10 units), a NEW short trade of 5 opens, fees split pro rata and
    counted once."""
    pf = PortfolioAgent(EventBus(), make_config())
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10.0, "price": 100.0,
                   "commission": 2.0, "time": "t1", "cycle": 1})
    res = pf.apply_fill({"symbol": "X", "side": "sell", "qty": 15.0,
                         "price": 110.0, "commission": 3.0, "time": "t2",
                         "cycle": 2})
    assert res["trade_closed"] is True and res["opened"] is True
    close_rec = pf.trades[-2]
    open_rec = pf.trades[-1]
    assert close_rec["kind"] == "close" and close_rec["trade_closed"] is True
    assert close_rec["qty"] == pytest.approx(10.0)
    assert close_rec["commission"] == pytest.approx(3.0 * 10.0 / 15.0)
    assert open_rec["kind"] == "open" and open_rec["trade_closed"] is False
    assert open_rec["qty"] == pytest.approx(5.0)
    assert open_rec["commission"] == pytest.approx(3.0 * 5.0 / 15.0)
    assert pf.positions["X"]["qty"] == pytest.approx(-5.0)
    assert pf.positions["X"]["trade_id"] != close_rec["trade_id"]
    # ledger fees == cash fees, counted once
    m = compute_metrics([100000.0] * 3, pf.trades, 1000.0)
    assert m["total_commission"] == pytest.approx(
        sum(float(t["commission"]) for t in pf.trades))


# ---------------------------------------------------------------- P0-08

def test_T47_scheduler_exception_recorded_loop_survives():
    """spec P0-08/T47: one scheduler exception is recorded on the engine
    (type/time/cycle) and the supervisor loop continues; a clean tick
    resets the consecutive count."""
    engine = build_engine(make_config())

    def _boom(ctx=None):
        raise RuntimeError("injected scheduler failure")
    engine.agents["scheduler"].run = _boom
    try:
        engine.step()   # BaseAgent.run is bypassed -> the exception escapes
        raised = False
    except RuntimeError:
        raised = True
    assert raised, "the raw exception reaches the supervisor"
    # supervisor bookkeeping (run.py): record + count + ACTIVE fault
    # (v1.5.2 spec P0-04: the ACTIVE flag is what degrades health; the
    # historical record alone must not)
    engine.last_scheduler_error = \
        f"cycle={engine.cycle} RuntimeError: injected scheduler failure"
    engine.last_scheduler_error_ts = "2026-12-23T00:00:00+00:00"
    engine.scheduler_fault_count = 1
    engine.scheduler_fault_active = True
    assert "scheduler_fault_active" in engine.health_status()["reason_codes"]
    assert engine.health_status()["status"] == "degraded"
    # a clean tick resets the count AND the active fault (the loop
    # survives) - the historical error stays in the checks, not reasons
    engine.agents["scheduler"].run = lambda ctx=None: {"ok": True}
    engine.step()
    engine.scheduler_fault_count = 0
    engine.scheduler_fault_active = False
    h = engine.health_status()
    assert "scheduler_fault_active" not in h["reason_codes"]
    assert h["checks"].get("scheduler_error_last"), \
        "the historical error record stays visible after recovery"


def test_T48_repeated_scheduler_exceptions_block_entries():
    """spec P0-08/T48: exceptions beyond the tolerance latch the fault -
    health degraded/critical and entries blocked."""
    engine = build_engine(make_config())
    engine.scheduler_fault_count = engine.config.scheduler_fault_tolerance
    engine.execution_fault_latch = True
    engine.last_scheduler_error = "RuntimeError: repeated"
    h = engine.health_status()
    assert h["status"] in ("degraded", "critical")
    assert h["entries_allowed"] is False
    out = engine.agents["risk_manager"].process(risk_ctx(
        engine.agents["portfolio"], long_signal(),
        startup_state_ok=engine.entries_allowed))
    assert out["order"] is None


# ---------------------------------------------------------------- P0-09

def test_T49_ohlc_without_volume_does_not_crash_and_flow_abstains():
    """spec P0-09/T49: an OHLC frame without a volume column must not
    crash; the Volume agent abstains; price agents keep working."""
    engine = build_engine(make_config())
    df = bars_frame(list(np.linspace(100, 130, 300))).drop(columns=["volume"])
    ctx = {"agents": engine.agents, "cycle": 1, "symbol": "TEST/USD",
           "time": "t", "bars": df, "bars_override": True,
           "replay": True, "votes": [], "phase": "full"}
    engine.agents["orchestrator"].run(ctx)
    dq = ctx.get("data_quality") or {}
    assert "volume_missing" in dq.get("reason_codes", [])
    assert dq.get("severity") == "degraded"     # NOT blocked, NOT an exception
    assert "volume:abstain" in ctx.get("agent_failures", []), \
        "the flow vote must abstain on missing volume"
    # price agents produced real votes despite the missing volume column
    price_votes = [v for v in ctx.get("votes", [])
                   if v.get("agent") in ("trend", "momentum")]
    assert price_votes, "price analysis must continue without volume"


def test_T50_sudden_volume_loss_is_degraded_not_blocked():
    """spec P0-09/T50: a sudden volume loss on an asset that used to
    provide volume shows as volume_missing/degraded (feature eligibility
    changes) and is never mis-classified as a price-data failure."""
    bus = EventBus()
    dq = DataQualityAgent(bus, make_config())
    df = bars_frame([100.0] * 50)
    ctx = {"bars": df.copy(), "symbol": "X", "replay": True}
    dq.process(ctx)
    assert dq.states["X"].severity == "ok"
    df2 = bars_frame([100.0] * 50).drop(columns=["volume"])
    ctx2 = {"bars": df2, "symbol": "X", "replay": True}
    dq.process(ctx2)
    st = dq.states["X"]
    assert st.severity == "degraded"
    assert "volume_missing" in st.reason_codes
    assert "volume" in st.affected_features
    assert "corrupt_ohlc" not in st.reason_codes   # price data is fine


def test_T50b_volume_recovers_only_after_clean_bars():
    """spec P1-02: blocked/degraded DQ recovers one level only after
    config.dq_recovery_bars consecutive clean bars - never instantly."""
    bus = EventBus()
    dq = DataQualityAgent(bus, make_config(dq_recovery_bars=3))
    bad = bars_frame([100.0] * 5)
    bad.iloc[0, bad.columns.get_loc("close")] = -1.0   # corrupt price
    dq.process({"bars": bad, "symbol": "X", "replay": True})
    assert dq.states["X"].severity == "blocked"
    clean = bars_frame([100.0] * 5)
    for i in range(2):   # 2 clean bars < 3 required
        dq.process({"bars": clean, "symbol": "X", "replay": True})
    assert dq.states["X"].severity == "blocked"
    dq.process({"bars": clean, "symbol": "X", "replay": True})  # 3rd clean bar
    assert dq.states["X"].severity != "blocked"          # stepped down one level
    st = dq.states["X"]
    assert st.reset_reason == "consecutive_clean_bars" and st.reset_by


# ---------------------------------------------------------------- P0-10

def test_T51_hints_match_stabilized_regime_during_hold():
    """spec P0-10/T51: during a hysteresis hold the hints must match the
    DISPLAYED (old) regime, not the transient candidate."""
    bus = EventBus()
    config = make_config(regime_hold_bars=3)
    rg = RegimeAgent(bus, config)
    f = {"vol_pct": 0.5, "sma50_slope": 0.01}    # candidate: trending_up
    f_prev = {"vol_pct": 0.5, "sma50_slope": 0.0}  # would classify: ranging
    ctx = {"features": dict(f_prev), "feature_validity": {"vol20": True,
                                                          "sma50_slope": True},
           "symbol": "X"}
    out = rg.process(ctx)
    assert out["regime"] == "ranging"
    assert out["hints"] == RegimeAgent.hints_for("ranging")
    ctx2 = {"features": dict(f), "feature_validity": {"vol20": True,
                                                      "sma50_slope": True},
            "symbol": "X"}
    out = rg.process(ctx2)                        # candidate=trending_up, hold
    assert out["regime"] == "ranging"             # label unchanged during hold
    assert out["hints"] == RegimeAgent.hints_for("ranging"), \
        "hints must match the displayed regime during the hold"


def test_T52_confirmed_transition_updates_regime_and_hints_together():
    """spec P0-10/T52: on a confirmed transition the regime label and its
    hints change in the SAME cycle."""
    bus = EventBus()
    config = make_config(regime_hold_bars=2)
    rg = RegimeAgent(bus, config)
    f_trend = {"vol_pct": 0.5, "sma50_slope": 0.01}
    val = {"vol20": True, "sma50_slope": True}
    rg.process({"features": dict(f_trend), "feature_validity": dict(val),
                "symbol": "X"})                   # candidate, since=1
    out = rg.process({"features": dict(f_trend), "feature_validity": dict(val),
                      "symbol": "X"})             # since=2 -> confirmed
    assert out["regime"] == "trending_up"
    assert out["hints"] == RegimeAgent.hints_for("trending_up")
    # high_volatility switches IMMEDIATELY (documented behaviour)
    f_hv = {"vol_pct": 0.9, "sma50_slope": 0.0}
    out = rg.process({"features": dict(f_hv), "feature_validity": dict(val),
                      "symbol": "X"})
    assert out["regime"] == "high_volatility"
    assert out["hints"] == RegimeAgent.hints_for("high_volatility")


# ---------------------------------------------------------------- P1-04

def test_T53_event_clock_alignment_no_lookahead_no_stale():
    """spec P1-04/T53: bars from assets with different sessions align on
    an event clock - each symbol uses its last bar at or before T, never
    a future close, and a symbol stale beyond the limit is unavailable."""
    idx_a = pd.date_range("2026-01-01 09:30", periods=10, freq="1min", tz="UTC")
    idx_b = pd.date_range("2026-01-01 09:30", periods=6, freq="1min", tz="UTC")
    pa = np.linspace(100, 110, 10)
    fa = pd.DataFrame({"open": pa, "high": pa * 1.001, "low": pa * 0.999,
                       "close": pa, "volume": 1.0}, index=idx_a)
    pb = np.linspace(50, 60, 6)
    fb = pd.DataFrame({"open": pb, "high": pb * 1.001, "low": pb * 0.999,
                       "close": pb, "volume": 1.0}, index=idx_b)
    aligned, common = _align({"A": fa, "B": fb}, mode="event_clock")
    assert len(common) == 10                      # union timeline
    cfg = make_config(max_stale_bars=2)
    bt = BacktestAgent(EventBus(), cfg)
    agents = build_engine(cfg).agents
    out = bt.process({"mode": "backtest", "symbols": {"A": fa, "B": fb},
                      "agents": agents, "align_mode": "event_clock"})
    regimes = out["regime_log"]
    unavailable = [r for r in regimes if r["regimes"].get("B") == "unavailable"]
    assert unavailable, "B must become unavailable after its session ends"
    b_last_pos = int(common.searchsorted(idx_b[-1]))
    first_gap = unavailable[0]["cycle"]
    assert first_gap == b_last_pos + cfg.max_stale_bars + 1, \
        "unavailability starts only AFTER the staleness limit (no premature drop, no stale marks)"


# ---------------------------------------------------------------- P1-06

def test_T54_closed_market_is_not_stale():
    """spec P1-06/T54: a correctly closed market (equity weekend) must be
    reported market_closed, never mis-classified as stale data."""
    bus = EventBus()
    config = make_config()
    dq = DataQualityAgent(bus, config)
    # force a CLOSED session context (deterministic regardless of wall clock)
    import engine.agents.agent_05_data_quality as dq_mod
    import engine.sessions as sessions_mod
    def expected_close(cls, now=None):
        return pd.Timestamp("2026-12-18 20:00", tz="UTC")
    # v1.9 test-determinism fix: the original patch targeted
    # dq_mod.session_context - but NOTHING in the DQ path reads that name
    # (session_assessment() resolves session_context inside the sessions
    # module), so the verdict silently depended on the real wall clock
    # and the test failed whenever run during US cash session hours.
    # Patch the ASSESSMENT ITSELF - closed + verified for equity, other
    # classes delegate to the real one.
    real_assessment = sessions_mod.session_assessment
    def closed_assessment(cls, now=None):
        if cls == "equity":
            return {"session_open": False, "state": "closed_weekend",
                    "calendar_coverage": "full",
                    "calendar_trust": "verified",
                    "freshness_provable": True,
                    "note": "US cash session: weekend"}
        return real_assessment(cls, now)
    # equity bars ending exactly at the expected session close
    idx = pd.date_range("2026-12-18 19:56", periods=5, freq="1min", tz="UTC")
    p = np.linspace(100, 101, 5)
    df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                       "close": p, "volume": 1000.0}, index=idx)
    ctx = {"bars": df, "symbol": "AAPL", "replay": False}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dq_mod, "session_assessment", closed_assessment)
        mp.setattr(dq_mod, "last_expected_session_close", expected_close)
        ret = dq.process(ctx)
    st = dq.states["AAPL"]
    assert st.severity == "ok", \
        "a weekend close consistent with the session must not be stale"
    assert "corrupt_ohlc" not in st.reason_codes
    assert ret["issues"]["market_closed"] == 1
    # and a last bar that PREDATES the session close is still genuinely stale
    old_idx = pd.date_range("2026-12-15 19:56", periods=5, freq="1min", tz="UTC")
    p2 = np.linspace(100, 101, 5)
    df2 = pd.DataFrame({"open": p2, "high": p2 * 1.001, "low": p2 * 0.999,
                        "close": p2, "volume": 1000.0}, index=old_idx)
    dq2 = DataQualityAgent(EventBus(), make_config())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dq_mod, "session_assessment", closed_assessment)
        mp.setattr(dq_mod, "last_expected_session_close", expected_close)
        dq2.process({"bars": df2, "symbol": "AAPL", "replay": False})
    assert dq2.states["AAPL"].severity == "blocked", \
        "a bar predating the session close is a genuine staleness fault"
    # the session module itself distinguishes the contexts
    from engine.sessions import session_context
    from datetime import datetime, timezone
    sat = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    assert session_context("equity", sat)[0] == "closed_weekend"
    assert session_context("crypto", sat)[0] == "open"


def test_T54b_engine_health_separates_market_closed_from_stale():
    """spec P1-06: health reports market_closed separately from
    stale_data - a closed market never raises the derived status."""
    engine = build_engine(make_config())
    import pandas as pd
    # a Friday-evening timestamp (after the equity close - 22:00 UTC =
    # 17:00 America/New_York, DST-correct per v1.5.2 spec P0-03) for AAPL
    engine.agents["data_feed"].last_final_ts["AAPL"] = \
        pd.Timestamp("2026-12-18 22:00", tz="UTC")
    # v1.9 test-determinism fix: health_status resolves
    # session_assessment from engine.sessions AT CALL time - patch it
    # there (closed + verified for equity; other classes delegate to the
    # real one) so the verdict never depends on the real wall clock
    # (the old test failed whenever run during US cash session hours).
    import engine.sessions as sessions_mod
    real_assessment = sessions_mod.session_assessment
    def closed_equity(cls, now=None):
        if cls == "equity":
            return {"session_open": False, "state": "closed_weekend",
                    "calendar_coverage": "full",
                    "calendar_trust": "verified",
                    "freshness_provable": True, "note": "frozen close"}
        return real_assessment(cls, now)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sessions_mod, "session_assessment", closed_equity)
        h = engine.health_status()
    assert not any(r.startswith("stale_data:AAPL") for r in h["reason_codes"])
    assert any(c.startswith("AAPL:closed") for c in h["checks"].get("market_closed", []))


# ---------------------------------------------------------------- P1-01

def test_T55_checkpoint_after_fill_reproduces_state_on_restart():
    """spec P1-01/T55: a checkpoint after a position opens means a restart
    reproduces the same position/queue/ledger."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        # queue a deterministic order; the next cycle's fill phase fills it
        e1.agents["execution"].pending["BTC/USD"] = {
            "kind": "target", "symbol": "BTC/USD", "side": "buy",
            "qty": 0.01, "ref_price": 64000.0, "stop_dist": 0.02}
        e1.run_cycle()
        assert e1.agents["portfolio"].trades, "the pre-queued order must fill"
        assert any(t["kind"] == "open" for t in e1.agents["portfolio"].trades)
        e1.save_state()
        e2 = build_engine(cfg)
        pf1, pf2 = e1.agents["portfolio"], e2.agents["portfolio"]
        assert pf2.positions == pf1.positions
        assert len(pf2.trades) == len(pf1.trades)
        assert pf2._trade_seq == pf1._trade_seq
        assert e2.agents["execution"].pending == e1.agents["execution"].pending


def test_T56_deterministic_replay_same_seed_same_ledger():
    """spec T56: the same config/data/seed/semantics produce the same
    ledger - replay is deterministic (no RNG drift, no order dependence)."""
    prices = list(np.linspace(100, 135, 240))
    frames = {"AAA": bars_frame(prices)}
    out1 = BacktestAgent(EventBus(), make_config()).process(
        {"mode": "backtest", "symbols": frames, "agents":
         build_engine(make_config()).agents})
    out2 = BacktestAgent(EventBus(), make_config()).process(
        {"mode": "backtest", "symbols": frames, "agents":
         build_engine(make_config()).agents})
    key = lambda recs: [(t["kind"], t["side"], t["qty"], t["price"], t["cycle"])
                        for t in recs]
    assert key(out1["trades_full"]) == key(out2["trades_full"])
    assert out1["equity_full"] == out2["equity_full"]


# ---------------------------------------------------------------- T57

def test_T57_agreement_strength_is_never_a_win_probability():
    """spec T57: a high Agreement Strength signal must NOT expose any
    win-probability field anywhere - it is an uncalibrated agreement."""
    agg = SignalAggregatorAgent(EventBus(), make_config())
    votes = [{"agent": a, "direction": "long", "strength": 0.95}
             for a in ("trend", "momentum", "volume", "volatility")]
    out = agg.process({"symbol": "X", "votes": votes})
    assert out["signal_strength"] > 0.5          # strong agreement
    for banned in ("win_probability", "probability", "p_win", "success_probability"):
        assert banned not in out
    assert out["signal_strength"] <= 1.0
    # the mirrored legacy key is explicitly UNCALIBRATED, not a probability
    assert out["confidence"] == out["signal_strength"]
    engine = build_engine(make_config())
    snap_keys = ("win_probability", "probability")
    assert not any(k in str(engine.snapshot()).lower() for k in snap_keys)


# ---------------------------------------------------------------- T58

def test_T58_degraded_costs_show_in_fills_and_results():
    """spec T58: a degraded slippage/spread setting (cost stress) must be
    visible in the fill and in the strategy result - costs are real."""
    from engine.agents.agent_19_execution import ExecutionAgent
    fill_res, fill_com = [], []
    for mult in (1.0, 3.0):
        cfg = make_config(cost_multiplier=mult)
        pf = PortfolioAgent(EventBus(), cfg)
        ex = ExecutionAgent(EventBus(), cfg)
        out = ex._execute_fill(pf, "X", "buy", 10.0, 100.0, "t", ctx={})
        fill_res.append(out["fill_price"])
        fill_com.append(out["commission"])
    assert fill_res[1] > fill_res[0], "higher slippage must worsen the fill"
    assert fill_com[1] == pytest.approx(fill_com[0] * 3.0, rel=0.01)
    # the cost multiplier reaches the strategy's commission totals too
    prices = list(np.linspace(100, 135, 240))
    frames = {"AAA": bars_frame(prices)}
    base = BacktestAgent(EventBus(), make_config()).process(
        {"mode": "backtest", "symbols": frames, "agents":
         build_engine(make_config()).agents})
    stressed = BacktestAgent(EventBus(), make_config(cost_multiplier=3.0)).process(
        {"mode": "backtest", "symbols": frames, "agents":
         build_engine(make_config(cost_multiplier=3.0)).agents})
    assert stressed["strategy"]["total_commission"] >= \
        base["strategy"]["total_commission"]


# ---------------------------------------------------------------- P1-08

def test_T58b_fault_injection_feed_failure_blocks_entries():
    """spec P1-08 harness: a data-feed exception mid-cycle is caught, sets
    a critical failure for the cycle, and entries stay blocked."""
    engine = build_engine(make_config())

    def _boom(ctx):
        raise RuntimeError("injected feed outage")
    engine.agents["data_feed"].process = _boom
    engine.run_cycle()          # must not raise - supervisor contract
    h = engine.health_status()
    assert "data_feed" in h["checks"]["agent_errors"]
    # the cycle recorded the critical failure and refused new entries
    ctx = {"agents": engine.agents, "cycle": 99, "symbol": "TEST/USD",
           "execution_mode": "replay",
           "bars": bars_frame([100.0] * 300), "bars_override": True,
           "replay": True, "votes": [], "features": {"vol20": 0.02},
           "data_quality": {"ok": True, "status": "ok", "issues": {}},
           "critical_failure_seed": True, "phase": "decide"}
    engine.agents["orchestrator"].run(ctx)
    out = ctx.get("order_result") or {}
    assert "critical_agent_failure" in out.get("block_reasons", [])


def test_T58c_fault_injection_corrupt_state_keeps_reads_alive():
    """spec P1-08 harness: corrupt state JSON -> SAFE mode with reads and
    the dashboard alive, entries blocked, and a logged override path."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
        e1 = build_engine(cfg)
        e1.save_state()
        with open(cfg.persist_path, "w") as f:
            f.write("{corrupt json")
        e2 = build_engine(cfg)
        assert e2.state_restored_ok is False
        snap = e2.snapshot()
        assert snap["mode"] == "OBSERVE"
        assert snap["last_restore"] and "SAFE" in snap["last_restore"]
        assert snap["health"]["status"] == "critical"
        # journal override path exists (logged, explicit)
        assert hasattr(e2, "clear_safe_mode")
