"""v1.5.1 hardening tests - the 8-item execution order (Dec 2026).

Covers the parts of the hardening order that the v1.5.1 baseline on main
did not yet close. Every test reproduces the OLD behaviour's defect path
and asserts the REQUIRED new one:

- T41a..T41j  corrupt EACH state part -> atomic refusal, zero partial
              restore (previously the DQ states were parsed during the
              APPLY phase, so a rejected DQ record left a partial restore)
- T39b        a restored pending order is NOT filled on the same old
              candle (event clock) and fills at the next NEW candle open
- T55b        queueing a pending order / advancing the candle guard
              checkpoints state IMMEDIATELY (crash-safe queue+guard)
- T47c/T48b   the REAL supervised_loop from run.py: one exception ->
              recorded + survives; repeated -> latch blocks entries;
              shutdown -> final checkpoint on disk
- T54d/T54e   REAL session close times (equity 20:00 UTC, fx Fri 22:00
              close, fx Sun 22:00 reopen) + last_expected_session_close
- T46b        fill_id on every fill and every ledger record (flip legs
              share the id), n_fill_events metric, fill_seq persists
- T41k        DQ audit trail: raises/recoveries/resets recorded,
              persisted through to_dict/from_dict; engine journals
              dq_transition events

Run (from repo root):  python -m pytest backend/tests/test_v151_hardening.py -v
"""
import json
import os
import sys
import tempfile
import threading
import time

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.contracts import DataQualityState  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402
from engine.agents.agent_21_report import compute_metrics  # noqa: E402
from engine.sessions import session_context, last_expected_session_close  # noqa: E402
from run import supervised_loop  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def _saved_state(engine):
    with open(engine.config.persist_path) as f:
        return json.load(f)


def _rewrite(cfg, st):
    with open(cfg.persist_path, "w") as f:
        json.dump(st, f)


def _restore_scenario():
    """e1 runs one live cycle and checkpoints; returns (cfg, st, initial)."""
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    e1.save_state()
    return cfg, _saved_state(e1), e1.config.initial_capital


# ------------------------------------------------- item 1: per-part corruption

def _corrupt_part(st, part):
    """Return a corrupted copy of the saved state for ONE state part."""
    st = json.loads(json.dumps(st, default=str))
    if part == "positions":
        st["positions"] = {"BTC/USD": {"qty": "not-a-number", "avg": 1.0}}
    elif part == "trades":
        st["trades"] = ["not-a-dict"]
    elif part == "last_price":
        st["last_price"] = {"BTC/USD": "nan-not-float"}
    elif part == "equity_curve":
        st["equity_curve"] = [{"t": 1, "equity": 100}, "not-a-dict"]
    elif part == "pending_orders":
        st["pending_orders"] = {"BTC/USD": {"side": "sideways", "qty": 1.0}}
    elif part == "last_final_ts":
        st["last_final_ts"] = ["not-a-dict"]
    elif part == "last_bar_ts":
        st["last_bar_ts"] = {"BTC/USD": 12345}   # must be a STRING ts
    elif part == "dq_states":
        st["dq_states"] = {"BTC/USD": {"symbol": "BTC/USD",
                                       "severity": "catastrophic"}}
    elif part == "regime_state":
        st["regime_state"] = {"BTC/USD": {"current": "to_the_moon",
                                          "since": 0}}
    elif part == "cash":
        st["cash"] = "not-a-number"
    else:
        raise ValueError(part)
    return st


@pytest.mark.parametrize("part", [
    "positions", "trades", "last_price", "equity_curve", "pending_orders",
    "last_final_ts", "last_bar_ts", "dq_states", "regime_state", "cash"])
def test_T41_parts_corruption_refuses_restore_atomically(part):
    """hardening item 1: corrupting ANY state part refuses the WHOLE
    restore - nothing is applied (cash stays the initial capital) and the
    engine starts in SAFE mode. Especially the DQ states, which used to
    be parsed during the APPLY phase (partial restore was possible)."""
    cfg, st, initial = _restore_scenario()
    _rewrite(cfg, _corrupt_part(st, part))
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False, f"part {part} must refuse restore"
    assert e2.entries_allowed is False
    pf = e2.agents["portfolio"]
    # ATOMICITY: nothing was applied
    assert pf.cash == initial, f"part {part}: partial restore detected"
    assert pf.positions == {}, f"part {part}: positions were applied"
    assert e2.agents["execution"].pending == {}, \
        f"part {part}: pending orders were applied"


def test_T41b_dq_corruption_is_refused_before_anything_is_applied():
    """regression of the partial-restore bug: a DQ record that fails
    validation must abort during STAGING - cash/positions must never be
    applied and then half-rolled-back."""
    cfg, st, initial = _restore_scenario()
    st = json.loads(json.dumps(st, default=str))
    st["dq_states"] = {"BTC/USD": {"symbol": "BTC/USD", "severity": 3.7}}
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False
    assert e2.agents["portfolio"].cash == initial
    assert "SAFE" in (e2.restore_note or "")


def test_T41c_regime_state_survives_a_clean_restore():
    """the validated regime hysteresis state is actually restored when it
    is well-formed (the gate must not reject valid states)."""
    cfg, st, _ = _restore_scenario()
    st = json.loads(json.dumps(st, default=str))
    st["regime_state"] = {"BTC/USD": {"current": "trending_up",
                                      "candidate": None, "since": 0}}
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.agents["regime"]._state["BTC/USD"]["current"] == "trending_up"


# ------------------------------------------------- item 2: event clock

def test_T39b_restored_pending_order_never_fills_on_the_old_candle():
    """hardening item 2: a pending order restored from state must NOT be
    filled by re-entering the OLD candle's fill path; it waits for the
    next NEW candle and fills at that new candle's open."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    # capture e1's exact frames - a rebuilt simulator seeds its OWN
    # history, so the frozen feed must replay e1's real frames
    frames1 = {s: e1.agents["data_feed"].sim.get_bars(s)
               for s in e1.config.symbols}
    sym = e1.config.symbols[0]
    old_ts = e1.last_bar_ts[sym]
    # an order queued on the LAST processed candle, then a crash
    e1.agents["execution"].pending[sym] = {
        "kind": "target", "symbol": sym, "side": "buy", "qty": 0.01,
        "ref_price": 64000.0, "stop_dist": 0.02, "signal_ts": old_ts}
    e1.save_state()
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.agents["execution"].pending.get(sym) is not None

    feed = e2.agents["data_feed"]
    orig_step, orig_get = feed.sim.step, feed.sim.get_bars
    try:
        # freeze the feed on the SAME candle (e1's frames, no new bar)
        feed.sim.step = lambda s: None
        feed.sim.get_bars = lambda s: frames1[s]
        e2.run_cycle()
        pf = e2.agents["portfolio"]
        assert pf.positions.get(sym) is None, \
            "the OLD candle's fill path must not run"
        assert not pf.trades, "no fill may happen on the old candle"
        assert e2.agents["execution"].pending.get(sym) is not None, \
            "the order must stay queued"
    finally:
        feed.sim.step, feed.sim.get_bars = orig_step, orig_get
    # the NEXT NEW candle fills the order at that candle's open. The
    # rebuilt simulator's own first bar may coincide with the saved guard
    # timestamp, so allow the next two cycles - but the fill must come
    # from a NEW candle, never the old one.
    for _ in range(2):
        e2.run_cycle()
    pf = e2.agents["portfolio"]
    assert any(t["kind"] == "open" and t["symbol"] == sym
               for t in pf.trades), "the order fills on the next NEW candle"
    assert e2.agents["execution"].pending.get(sym) is None
    # the fill happened at the NEW candle's open (never the old close)
    assert e2.last_bar_ts[sym] != old_ts


def test_T39c_old_candle_is_not_re_analysed_after_restart():
    """hardening item 2: with the feed frozen on the same candle, the
    engine must SKIP the cycle entirely (cycles_skipped grows) - the old
    candle never re-enters the decision path either."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    frames1 = {s: e1.agents["data_feed"].sim.get_bars(s)
               for s in e1.config.symbols}
    e1.save_state()
    e2 = build_engine(cfg)
    skipped_before = e2.cycles_skipped
    run_before = e2.cycles_run
    feed = e2.agents["data_feed"]
    orig_step, orig_get = feed.sim.step, feed.sim.get_bars
    try:
        feed.sim.step = lambda s: None
        feed.sim.get_bars = lambda s: frames1[s]
        e2.run_cycle()
    finally:
        feed.sim.step, feed.sim.get_bars = orig_step, orig_get
    assert e2.cycles_skipped == skipped_before + 1
    assert e2.cycles_run == run_before, "no new cycle was processed"


# ------------------------------------------------- item 3: immediate save

def test_T55b_pending_order_checkpointed_immediately_after_queueing():
    """hardening item 3: the engine checkpoints the moment the pending
    queue changes - a crash right after queueing (before any fill) can
    never lose the queued order."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = build_engine(cfg)
    # no fills, no trades, no breaker change - only NEW queued orders
    e1.agents["execution"].fill_phase = \
        lambda ctx: {"filled": False, "reason": "test: no fills"}

    def forced_order(ctx):
        out = {"agent": "risk_manager", "order":
               {"kind": "target", "symbol": ctx["symbol"], "side": "buy",
                "qty": 0.01, "ref_price": 100.0, "stop_dist": 0.02},
               "action": "OPEN", "allow_new_entry": True}
        ctx["order_result"] = out
        return out
    e1.agents["risk_manager"].process = forced_order
    e1.run_cycle()
    assert e1.agents["execution"].pending, "orders were queued"
    assert not e1.agents["portfolio"].trades, "no fill happened"
    # the ORDER is already on disk - no 20-cycle wait, no fill needed
    on_disk = _saved_state(e1)
    assert on_disk["pending_orders"] == e1.agents["execution"].pending, \
        "queued orders must be checkpointed immediately"


def test_T55c_candle_guard_checkpointed_immediately_after_a_new_candle():
    """hardening item 3: the moment the candle guard advances, the new
    key is already on disk - a crash right after the candle cannot make a
    restart re-analyse it (guards T39 against a crash window)."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    assert e1.last_bar_ts
    on_disk = _saved_state(e1)
    assert on_disk["last_bar_ts"] == e1.last_bar_ts, \
        "the candle guard must be checkpointed with the cycle"


# ------------------------------------------------- item 4: real supervisor

def test_T47c_supervised_loop_survives_one_exception_and_records_it():
    """hardening item 4: the REAL run.py loop - one injected exception is
    recorded (type/time/cycle), the loop survives, a clean tick resets
    the counter, entries stay allowed."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    engine = build_engine(cfg)
    calls = {"n": 0}

    def flaky_step():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected one-shot scheduler failure")
        # subsequent ticks succeed
    engine.step = flaky_step
    stop = threading.Event()
    result = {}

    def runner():
        result["out"] = supervised_loop(engine, stop, base_interval=0.01,
                                        on_exit=engine.shutdown)
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(0.25)
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive(), "the loop must return after the stop signal"
    assert engine.last_scheduler_error and \
        "RuntimeError" in engine.last_scheduler_error, "recorded"
    assert engine.scheduler_fault_count == 0, "clean tick reset the count"
    assert engine.execution_fault_latch is False, "no latch for one fault"
    assert engine.entries_allowed is True
    with open(cfg.persist_path + ".journal") as f:
        journal = f.read()
    assert "scheduler_exception" in journal


def test_T48b_repeated_exceptions_latch_through_the_real_loop():
    """hardening item 4: repeated exceptions beyond the tolerance latch
    the fault (entries blocked) while the loop keeps running degraded;
    the stop signal still produces the final shutdown checkpoint."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    engine = build_engine(cfg)

    def always_boom():
        raise RuntimeError("persistent scheduler failure")
    engine.step = always_boom
    stop = threading.Event()

    def runner():
        supervised_loop(engine, stop, base_interval=0.01,
                        on_exit=engine.shutdown)
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(0.25)
    assert engine.execution_fault_latch is True, "latched after tolerance"
    assert engine.entries_allowed is False, "degraded: entries blocked"
    with open(cfg.persist_path + ".journal") as f:
        journal = f.read()
    assert "scheduler_fault_latched" in journal
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
    # graceful exit wrote the final checkpoint (spec P0-08)
    assert os.path.exists(cfg.persist_path)
    assert "shutdown" in journal or os.path.exists(cfg.persist_path)


# ------------------------------------------------- item 5: session calendar

def test_T54d_real_session_close_times():
    """v1.5.2 (spec P0-03): REAL session times in the MARKET's timezone.
    The equity session is 09:30-16:00 America/New_York, converted to UTC
    with the DST rule of the date - 21:00 UTC in winter (EST), 20:00 UTC
    in summer (EDT). The old fixed 13:30-20:00 UTC window was wrong half
    the year. Boundary convention (errs toward "open"): the CLOSE minute
    itself is still 'open' (the final bar forms there); one minute later
    the market is closed."""
    # ---- winter (EST = UTC-5): open 14:30 UTC, close 21:00 UTC
    win = lambda h, m: pd.Timestamp("2026-01-02 %02d:%02d" % (h, m),
                                    tz="UTC").to_pydatetime()
    assert session_context("equity", win(14, 29))[0] == "closed_overnight"
    assert session_context("equity", win(14, 30))[0] == "open"
    assert session_context("equity", win(20, 59))[0] == "open"
    assert session_context("equity", win(21, 0))[0] == "open"   # final bar
    assert session_context("equity", win(21, 1))[0] == "closed_overnight"
    # ---- summer (EDT = UTC-4): close 20:00 UTC - DST changes the answer
    sum_f = pd.Timestamp("2026-07-10 20:00", tz="UTC").to_pydatetime()
    assert session_context("equity", sum_f)[0] == "open"
    sum_after = pd.Timestamp("2026-07-10 20:01", tz="UTC").to_pydatetime()
    assert session_context("equity", sum_after)[0] == "closed_overnight"
    # ---- weekends are always closed for equities
    sat = pd.Timestamp("2026-01-03 14:00", tz="UTC").to_pydatetime()
    assert session_context("equity", sat)[0] == "closed_weekend"
    # ---- a market holiday is its OWN state (no longer a fake weekend)
    hol = pd.Timestamp("2026-07-03 15:00", tz="UTC").to_pydatetime()  # July 3 2026
    assert session_context("equity", hol)[0] == "closed_holiday"
    # ---- early-close day: session ends 13:00 New York = 18:00 UTC (winter)
    early = pd.Timestamp("2025-11-28 17:59", tz="UTC").to_pydatetime()
    assert session_context("equity", early)[0] == "open"
    early_end = pd.Timestamp("2025-11-28 18:00", tz="UTC").to_pydatetime()
    assert session_context("equity", early_end)[0] == "open"      # final bar
    early_after = pd.Timestamp("2025-11-28 18:01", tz="UTC").to_pydatetime()
    assert session_context("equity", early_after)[0] == "closed_overnight"
    # fx 24/5: closes Friday 22:00 UTC, reopens Sunday 22:00 UTC
    assert session_context("fx", win(21, 59))[0] == "open"
    assert session_context("fx", win(22, 0))[0] == "closed_weekend"
    assert session_context("fx", win(23, 30))[0] == "closed_weekend"
    sun_before = pd.Timestamp("2026-01-04 21:59", tz="UTC").to_pydatetime()
    sun_after = pd.Timestamp("2026-01-04 22:01", tz="UTC").to_pydatetime()
    assert session_context("fx", sun_before)[0] == "closed_weekend"
    assert session_context("fx", sun_after)[0] == "open"
    # crypto never closes; unknown classes are explicit
    assert session_context("crypto", sat)[0] == "open"
    assert session_context("commodity", win(12, 0))[0] == "unknown_class"


def test_T54e_last_expected_session_close():
    """v1.5.2 (spec P0-03): the expected-close reference walks the REAL
    calendar of the class - weekend AND holiday days are skipped, and the
    session close converts from New York time with the DST rule of the
    date (21:00 UTC winter, 20:00 UTC summer)."""
    # Friday evening (winter) -> that Friday's 16:00 EST = 21:00 UTC close
    fri_2300 = pd.Timestamp("2026-01-02 23:00", tz="UTC").to_pydatetime()
    exp = last_expected_session_close("equity", fri_2300)
    assert (exp.hour, exp.minute) == (21, 0) and exp.weekday() == 4
    # New Year's Day 2026 is a HOLIDAY: Thursday 05:00 UTC walks back over
    # the holiday to Wednesday 2025-12-31 21:00 UTC
    thu_0500 = pd.Timestamp("2026-01-01 05:00", tz="UTC").to_pydatetime()
    exp2 = last_expected_session_close("equity", thu_0500)
    assert exp2.weekday() == 2 and (exp2.hour, exp2.minute) == (21, 0)
    assert exp2.day == 31 and exp2.month == 12, "the holiday was skipped"
    # summer (DST): the same wall-clock close converts to 20:00 UTC
    thu_summer = pd.Timestamp("2026-07-16 05:00", tz="UTC").to_pydatetime()
    exp3 = last_expected_session_close("equity", thu_summer)
    assert exp3.weekday() == 2 and (exp3.hour, exp3.minute) == (20, 0)
    # fx on a Saturday -> Friday's 22:00 UTC close
    sat = pd.Timestamp("2026-01-03 12:00", tz="UTC").to_pydatetime()
    exp4 = last_expected_session_close("fx", sat)
    assert exp4.weekday() == 4 and (exp4.hour, exp4.minute) == (22, 0)
    # a Friday HOLIDAY (2026-07-03) -> the close is Thursday's, DST-correct
    hol_fri = pd.Timestamp("2026-07-03 19:00", tz="UTC").to_pydatetime()
    exp5 = last_expected_session_close("equity", hol_fri)
    assert exp5.weekday() == 3 and (exp5.hour, exp5.minute) == (20, 0)
    assert exp5.day == 2, "the holiday Friday was skipped"


# ------------------------------------------------- item 6: fill_id

def test_T46b_fill_id_on_every_fill_and_ledger_record():
    """hardening item 6: every execution event carries a unique fill_id,
    every ledger record carries it (both flip legs share ONE event id),
    and the metrics disclose n_fill_events."""
    cfg = make_config()
    pf = PortfolioAgent(EventBus(), cfg)
    ex = ExecutionAgent(EventBus(), cfg)
    r1 = ex._execute_fill(pf, "X", "buy", 10.0, 100.0, "t", ctx={"cycle": 1})
    r2 = ex._execute_fill(pf, "X", "sell", 15.0, 100.0, "t", ctx={"cycle": 2})
    assert r1["fill_id"] == "F000001" and r2["fill_id"] == "F000002"
    kinds = [(t["kind"], t["fill_id"]) for t in pf.trades]
    assert kinds[0][1] == "F000001", "the open record carries the fill id"
    # the flip's close + overflow-open legs share the SAME execution event
    assert kinds[1][1] == kinds[2][1] == "F000002"
    m = compute_metrics([100000.0] * 5, pf.trades)
    assert m["n_fill_events"] == 2, "two execution events, three records"
    assert m["distinct_trade_ids"] == 2
    assert m["n_fills"] == 3


def test_T46c_fill_seq_persists_across_restart():
    """hardening item 6: the fill-id counter survives a restart so ids
    are never reused (audit integrity)."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = build_engine(cfg)
    e1.agents["execution"].pending["BTC/USD"] = {
        "kind": "target", "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "ref_price": 64000.0, "stop_dist": 0.02}
    e1.run_cycle()
    seq1 = e1.agents["execution"].fill_seq
    assert seq1 >= 1, "a fill happened"
    e1.save_state()
    e2 = build_engine(cfg)
    assert e2.agents["execution"].fill_seq == seq1
    r = e2.agents["execution"]._execute_fill(
        e2.agents["portfolio"], "BTC/USD", "buy", 0.01, 64000.0, "t", ctx={})
    assert int(r["fill_id"][1:]) == seq1 + 1, "no id reuse after restart"


# ------------------------------------------------- item 7: DQ audit log

def test_T41k_dq_audit_trail_records_and_persists():
    """hardening item 7: severity raises, recoveries and explicit resets
    are recorded on the state, bounded, and persist through a restart."""
    st = DataQualityState("X")
    st.raise_severity("degraded", "volume_missing")
    st.raise_severity("blocked", "corrupt_ohlc")
    assert [a["event"] for a in st.audit] == ["severity_raised",
                                              "severity_raised"]
    st.consecutive_good_bars = 25
    assert st.try_recover(20) is True
    assert st.audit[-1]["event"] == "recovered"
    assert st.audit[-1]["from_severity"] == "blocked"
    st.explicit_reset(by="ops", reason="validated manually")
    assert st.audit[-1]["event"] == "explicit_reset"
    assert st.audit[-1]["by"] == "ops"
    # bounded trail + roundtrip through persistence
    for _ in range(30):
        st.raise_severity("degraded", "volume_missing")
    d = st.to_dict()
    assert len(d["audit"]) <= 10
    st2 = DataQualityState.from_dict(d)
    assert st2.audit == d["audit"]
    # FIC-06 (8.2.6): foreign garbage in the audit field REFUSES the
    # whole record - silent dropping is exactly what the closure spec
    # forbids (evidence must not disappear without a trace).
    import pytest as _pytest
    with _pytest.raises(ValueError):
        DataQualityState.from_dict({"symbol": "X", "audit": ["junk", 5]})


def test_T41l_engine_journals_dq_transitions():
    """hardening item 7: the engine journals every DQ severity transition
    so the operational log always explains why a symbol is blocked."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    engine = build_engine(cfg)
    dq = engine.agents["data_quality"]
    dq.state_for("BTC/USD").raise_severity("blocked", "corrupt_ohlc")
    engine._check_dq_transitions()
    engine._check_dq_transitions()          # no change -> no new event
    with open(cfg.persist_path + ".journal") as f:
        lines = [json.loads(l) for l in f if l.strip()]
    transitions = [l for l in lines if l["type"] == "dq_transition"]
    assert len(transitions) == 1
    assert transitions[0]["symbol"] == "BTC/USD"
    assert transitions[0]["to"] == "blocked"


def test_T41m_snapshot_exposes_dq_states_with_audit():
    """hardening item 7: the dashboard snapshot carries the per-symbol DQ
    states (with the audit trail) as first-class fields."""
    engine = build_engine(make_config())
    dq = engine.agents["data_quality"]
    dq.state_for("AAPL").raise_severity("degraded", "volume_missing")
    snap = engine.snapshot()
    assert "data_quality_states" in snap
    aapl = snap["data_quality_states"]["AAPL"]
    assert aapl["severity"] == "degraded"
    assert any(a["event"] == "severity_raised" for a in aapl["audit"])
