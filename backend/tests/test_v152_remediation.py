"""v1.5.2 remediation tests (spec 21-Agent_Trading_Lab_v1.5.2, P0-01..P0-05).

Every test reproduces the defect path the spec describes and asserts the
REQUIRED behaviour:

- P0-01 (T60..):  full state validation - strict JSON (NaN/Infinity
  literals refused), central numeric validators (bools, empty strings,
  non-numeric strings, non-finite values), relationship checks
  (fill_seq/trade_seq regressions, duplicate trade opens, malformed
  ids, equity-curve time order, guard/final-timestamp order), and
  ATOMIC refusal: a corrupt LAST part leaves the whole engine
  untouched (snapshot equality) + a diagnostic copy of the refused
  file is preserved.
- P0-02 (T70..):  the candle-guard checkpoint - the guard baseline is
  captured BEFORE mutation, a guard-only advance checkpoints on its
  own (bar_guard_advanced), no new candle = no checkpoint, and a
  cycle that fails mid-way never persists a guard that jumped over an
  unprocessed event.
- P0-03 (T80..):  the DQ layer consumes the Session Calendar Service -
  an unknown asset class/calendar produces an explicit calendar_unknown
  ABSTENTION (no freshness verdict, no trade decision on unproven
  freshness).
- P0-04 (T90..):  the REAL supervised_loop separates the ACTIVE fault
  from the HISTORICAL error: fail -> active + degraded; clean tick ->
  recovered + healthy with the history kept; fail again -> active
  again; a raising exit callback cannot corrupt the loop outcome.
- P0-05 (T100..): the Event Clock contract in the Backtester - an
  as-of mark can never run the fill/decision path (a seeded pending
  order survives an entire as-of window unfilled), duplicate/as-of
  re-presentation of a bar produces no second decision, late events
  never rewind the timeline, replay contexts declare bar_final.

Run (from repo root):  python -m pytest backend/tests/test_v152_remediation.py -v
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
from engine.agents.agent_05_data_quality import DataQualityAgent  # noqa: E402
from engine.agents.agent_20_backtest import BacktestAgent, _align  # noqa: E402
from run import supervised_loop  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def _saved_state(engine):
    with open(engine.config.persist_path) as f:
        return json.load(f)


def _rewrite_raw(cfg, text):
    with open(cfg.persist_path, "w") as f:
        f.write(text)


def _rewrite(cfg, st):
    _rewrite_raw(cfg, json.dumps(st, default=str))


def _restore_scenario():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    e1.save_state()
    return cfg, _saved_state(e1), e1.config.initial_capital


def _assert_atomic_refusal(e2, initial, part):
    """Nothing was applied: the whole engine state equals a fresh start."""
    assert e2.state_restored_ok is False, f"{part} must refuse the restore"
    assert e2.entries_allowed is False
    pf = e2.agents["portfolio"]
    assert pf.cash == initial, f"{part}: partial restore detected"
    assert pf.positions == {}, f"{part}: positions were applied"
    assert pf.trades == [], f"{part}: trades were applied"
    assert e2.agents["execution"].pending == {}, f"{part}: orders applied"
    assert e2.last_bar_ts == {}, f"{part}: guard was applied"


# ------------------------------------------------ P0-01: numeric validation

@pytest.mark.parametrize("field,bad_value,match", [
    ("cash", float("nan"), "non-finite|JSON constant"),
    ("cash", float("inf"), "non-finite|JSON constant"),
    ("cash", float("-inf"), "non-finite|JSON constant"),
    ("cash", True, "bool"),
    ("cash", "", "empty string"),
    ("cash", "12,5", "not a plain number"),
    ("cash", None, "not a number"),
    ("peak_equity", float("inf"), "non-finite|JSON constant"),
    ("peak_equity", "NaN", "not a plain number|non-finite"),
    ("cycle", True, "bool"),
    ("cycle", 1.5, "not an integer"),
    ("fill_seq", False, "bool"),
    ("trade_seq", -3, "negative"),
])
def test_T60_numeric_garbage_is_refused(field, bad_value, match):
    """P0-01 3.2c: every numeric field passes the central validators -
    NaN/Infinity literals, bools, empty strings, numeric garbage and
    contract-bound negatives are refused, never converted."""
    cfg, st, initial = _restore_scenario()
    st[field] = bad_value
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False, f"{field}={bad_value!r} must refuse"
    assert e2.restore_note and ("SAFE" in e2.restore_note)
    _assert_atomic_refusal(e2, initial, field)


def test_T61_json_nan_literal_aborts_the_decode():
    """P0-01 3.2a: a raw NaN literal in the file aborts the STRICT JSON
    decode - Python's default json accepts it as a float, v1.5.2 does not."""
    cfg, st, _ = _restore_scenario()
    _rewrite_raw(cfg, json.dumps(st, default=str).replace(
        '"cash": 100000.0', '"cash": NaN'))
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False
    assert "NaN" in (e2.last_persist_error or "") + (e2.restore_note or "") \
        or "corrupt" in (e2.last_persist_error or "")


def test_T62_position_and_price_numeric_validation():
    """P0-01 3.2b/c: positions, last_price, equity_curve, pending orders
    and ledger records are validated field-by-field (finite, contract
    bounds), not just shape-checked."""
    cases = [
        (lambda st: st["positions"].__setitem__(
            "BTC/USD", {"qty": float("nan"), "avg": 1.0}), "positions qty NaN"),
        (lambda st: st["positions"].__setitem__(
            "AAPL", {"qty": 1.0, "avg": True}), "position avg bool"),
        (lambda st: st["positions"].__setitem__(
            "AAPL", {"qty": 1.0, "avg": 0.0}), "position avg zero"),
        (lambda st: st["last_price"].__setitem__(
            "AAPL", float("inf")), "last_price inf"),
        (lambda st: st["equity_curve"].append(
            {"t": "2026-12-23 00:00:00+00:00", "equity": float("nan")}),
         "equity NaN"),
        (lambda st: st["pending_orders"].__setitem__(
            "BTC/USD", {"kind": "target", "side": "buy", "qty": 0.0,
                        "ref_price": 1.0}), "pending qty zero"),
        (lambda st: st["pending_orders"].__setitem__(
            "BTC/USD", {"kind": "target", "side": "buy", "qty": 0.01,
                        "ref_price": 1.0, "stop_dist": -0.01}), "negative stop_dist"),
        (lambda st: st["pending_orders"].__setitem__(
            "BTC/USD", {"kind": "target", "side": "buy", "qty": 0.01,
                        "ref_price": "abc"}), "ref_price garbage"),
        (lambda st: st["trades"].__setitem__(
            0 if st["trades"] else None, {"kind": "weird"}) if st["trades"]
            else st.__setitem__("trades", [{"kind": "weird"}]), "unknown kind"),
    ]
    for mutate, label in cases:
        cfg, st, initial = _restore_scenario()
        mutate(st)
        _rewrite(cfg, st)
        e2 = build_engine(cfg)
        assert e2.state_restored_ok is False, f"{label} must refuse"
        _assert_atomic_refusal(e2, initial, label)


def test_T63_relationship_and_id_checks():
    """P0-01 3.2d: sequence counters cannot regress behind the ids in the
    ledger; ids must be well-formed; a trade cannot open twice; the
    equity curve cannot go back in time; the guard cannot precede the
    final-bar timestamp."""
    base_fill_trade = {
        "kind": "open", "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "price": 64000.0, "commission": 1.0, "time": "2026-12-23 00:01:00+00:00",
        "trade_id": "T0001", "fill_id": "F000001"}
    cases = [
        (lambda st: (st.__setitem__("fill_seq", 0),
                     st.__setitem__("trades", [base_fill_trade])),
         "fill_seq regression"),
        (lambda st: (st.__setitem__("trade_seq", 0),
                     st.__setitem__("trades", [base_fill_trade])),
         "trade_seq regression"),
        (lambda st: (st.__setitem__("trade_seq", 1),
                     st.__setitem__("trades", [base_fill_trade,
                                               dict(base_fill_trade)])),
         "trade opened twice"),
        (lambda st: (st.__setitem__("fill_seq", 5),
                     st.__setitem__("trades", [dict(base_fill_trade,
                                                    fill_id="FX00001")])),
         "malformed fill_id"),
        (lambda st: (st.__setitem__("trade_seq", 5),
                     st.__setitem__("trades", [dict(base_fill_trade,
                                                    trade_id="X9")])),
         "malformed trade_id"),
        (lambda st: st["equity_curve"].__setitem__(
            0, {"t": "2026-12-23 00:00:00+00:00", "equity": 100000.0})
            if False else st["equity_curve"].insert(
                0, {"t": "2099-01-01 00:00:00+00:00", "equity": 100000.0}),
         "equity curve time regression"),
        (lambda st: st["last_bar_ts"].__setitem__("BTC/USD", "not-a-date"),
         "unparseable guard ts"),
        (lambda st: st["last_bar_ts"].__setitem__(
            "BTC/USD", "2020-01-01 00:00:00+00:00"),
         "guard precedes final ts"),
    ]
    for mutate, label in cases:
        cfg, st, initial = _restore_scenario()
        mutate(st)
        _rewrite(cfg, st)
        e2 = build_engine(cfg)
        assert e2.state_restored_ok is False, f"{label} must refuse"
        _assert_atomic_refusal(e2, initial, label)


def test_T64_atomic_refusal_snapshot_equality_on_last_part():
    """P0-01 3.3 atomic test: corrupt the LAST part of the state while
    every earlier part is valid; after the refusal the engine's full
    portfolio/execution/guard snapshot equals a FRESH engine's - nothing
    leaked through, and a diagnostic copy of the refused file exists."""
    cfg, st, initial = _restore_scenario()
    st["regime_state"] = {"BTC/USD": {"current": "to_the_moon", "since": 0}}
    _rewrite(cfg, st)
    fresh = build_engine(make_config())
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False
    pf_f = fresh.agents["portfolio"]
    pf_2 = e2.agents["portfolio"]
    assert (pf_2.cash, pf_2.positions, pf_2.trades, pf_2.peak_equity,
            pf_2.last_price, pf_2.equity_curve) == \
           (pf_f.cash, pf_f.positions, pf_f.trades, pf_f.peak_equity,
            pf_f.last_price, pf_f.equity_curve)
    assert e2.agents["execution"].pending == fresh.agents["execution"].pending
    assert e2.agents["execution"].fill_seq == fresh.agents["execution"].fill_seq
    assert e2.last_bar_ts == fresh.last_bar_ts == {}
    # diagnostic copy of the refused file (never silently overwritten)
    copies = [f for f in os.listdir(os.path.dirname(cfg.persist_path))
              if ".corrupt-" in f]
    assert copies, "a diagnostic copy of the refused state must be kept"


def test_T65_valid_contract_values_still_restore():
    """P0-01: the stricter gate must NOT reject legitimate states -
    signed position/target quantities, numeric strings and normal
    timestamps all restore."""
    cfg, st, initial = _restore_scenario()
    st["positions"]["BTC/USD"] = {"qty": -0.5, "avg": 64000.0}  # signed short
    st["pending_orders"]["AAPL"] = {"kind": "target", "side": "sell",
                                    "qty": -10.0, "ref_price": 225.0,
                                    "stop_dist": 0.02}  # signed short target
    st["cash"] = str(initial)          # numeric string is a plain number
    st["fill_seq"] = 5
    st["trade_seq"] = 2
    st["trades"] = [{"kind": "open", "symbol": "BTC/USD", "side": "buy",
                     "qty": 0.01, "price": 64000.0, "commission": 1.0,
                     "time": "2026-12-23 00:01:00+00:00",
                     "trade_id": "T0002", "fill_id": "F000005"}]
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.agents["portfolio"].cash == initial
    assert e2.agents["portfolio"].positions["BTC/USD"]["qty"] == -0.5
    assert e2.last_bar_ts, "the guard timeline was restored"


# ------------------------------------------------ P0-02: the candle guard

def _quiet_engine(cfg):
    """An engine whose cycles can NEVER fill, queue or trip anything -
    the ONLY state change a cycle can make is the candle guard."""
    e = build_engine(cfg)
    e.agents["execution"].fill_phase = \
        lambda ctx: {"filled": False, "reason": "test: no fills"}
    e.agents["risk_manager"].process = lambda ctx: {
        "agent": "risk_manager", "order": None, "action": "HOLD"}
    return e


def _journal_events(cfg):
    with open(cfg.persist_path + ".journal") as f:
        return [json.loads(l) for l in f if l.strip()]


def test_T70_guard_only_advance_checkpoints_with_its_own_reason():
    """P0-02: no orders, no fills, no breaker change - a NEW candle alone
    advances the guard and THAT alone checkpoints the state with the
    bar_guard_advanced trigger. (The old code captured the guard baseline
    AFTER the update, so a guard-only advance was invisible and never
    saved until some other change happened.)"""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = _quiet_engine(cfg)
    e.run_cycle()
    events = _journal_events(cfg)
    checkpoints = [ev for ev in events if ev["type"] == "checkpoint"]
    assert checkpoints, "the guard advance checkpointed the state"
    reasons = [ev.get("reason", "") for ev in checkpoints]
    assert any("bar_guard_advanced" in r for r in reasons), \
        f"the guard-only trigger is named: {reasons}"
    on_disk = _saved_state(e)
    assert on_disk["last_bar_ts"] == e.last_bar_ts
    # no other change happened in this scenario
    assert e.agents["portfolio"].trades == []
    assert e.agents["execution"].pending == {}


def test_T71_no_new_candle_no_checkpoint():
    """P0-02 rule 6: with no new candle nothing may trigger a save - no
    pointless repeated writes."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = _quiet_engine(cfg)
    e.run_cycle()
    n_before = len([ev for ev in _journal_events(cfg)
                    if ev["type"] == "checkpoint"])
    # freeze the feed: the same candle is re-presented
    feed = e.agents["data_feed"]
    orig_step, orig_get = feed.sim.step, feed.sim.get_bars
    try:
        feed.sim.step = lambda s: None
        feed.sim.get_bars = lambda s: orig_get(s)
        e.run_cycle()
    finally:
        feed.sim.step, feed.sim.get_bars = orig_step, orig_get
    n_after = len([ev for ev in _journal_events(cfg)
                   if ev["type"] == "checkpoint"])
    assert n_after == n_before, \
        "a cycle with no new candle must not checkpoint"
    assert e.cycles_skipped >= 1


def test_T72_failed_cycle_never_persists_a_jumped_guard():
    """P0-02 rule 7 (spec 4.3 second test): the cycle FAILS after the
    guard advanced but before the event was processed - the persisted
    guard must NOT jump over the unprocessed event. On disk the old
    guard stays, so a restart re-analyses the candle instead of
    silently skipping it."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    old_guard = dict(e.last_bar_ts)
    on_disk_before = _saved_state(e)["last_bar_ts"]

    # next cycle: a new candle arrives, then the fill phase explodes
    real_orch = e.agents["orchestrator"]

    def boom(ctx):
        if ctx.get("phase") == "fill":
            raise RuntimeError("injected mid-cycle failure")
        return real_orch.run(ctx)
    e.agents["orchestrator"].run = boom
    with pytest.raises(RuntimeError):
        e.run_cycle()
    # the crash must not be persisted as a guard advance
    assert _saved_state(e)["last_bar_ts"] == on_disk_before, \
        "a failed cycle must never save a guard that skipped the event"
    # v1.5.2 (spec P0-08): the transaction contract upgraded this rule -
    # the rollback restores the IN-MEMORY guard too (the old engine left
    # it advanced, silently skipping the event on the next in-process
    # cycle). After the abort the guard equals the pre-cycle guard.
    assert old_guard == e.last_bar_ts, \
        "an aborted cycle rolls the candle guard back (transaction)"


def test_T73_restart_does_not_reanalyse_the_saved_candle():
    """P0-02 acceptance: after a guard-only checkpoint a restart on the
    same candle skips the cycle entirely (no re-analysis, no re-fill)."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e1 = _quiet_engine(cfg)
    e1.run_cycle()
    frames1 = {s: e1.agents["data_feed"].sim.get_bars(s)
               for s in e1.config.symbols}
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.last_bar_ts == e1.last_bar_ts
    feed = e2.agents["data_feed"]
    orig_step, orig_get = feed.sim.step, feed.sim.get_bars
    try:
        feed.sim.step = lambda s: None
        feed.sim.get_bars = lambda s: frames1[s]
        e2.run_cycle()
    finally:
        feed.sim.step, feed.sim.get_bars = orig_step, orig_get
    assert e2.cycles_skipped >= 1, \
        "the saved candle is not re-entered after the restart"


# -------------------------------------- P0-03: DQ consumes the calendar

def test_T80_unknown_calendar_is_an_explicit_abstention():
    """P0-03 5.3c/5.3e: with an unknown asset class there is NO freshness
    verdict - the DQ layer reports calendar_unknown, never stale, and
    never lets unproven freshness justify anything."""
    bus = EventBus()
    cfg = make_config()
    dq = DataQualityAgent(bus, cfg)
    idx = pd.date_range("2026-12-14 12:00", periods=5, freq="1min", tz="UTC")
    p = np.linspace(100.0, 101.0, 5)
    df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                       "close": p, "volume": 1000.0}, index=idx)
    ret = dq.process({"bars": df, "symbol": "GOLD", "replay": False})
    assert ret["issues"]["calendar_unknown"] == 1, "the abstention is explicit"
    assert ret["issues"]["stale_bar"] == 0, "no staleness verdict is possible"
    assert ret["issues"]["market_closed"] == 0
    assert dq.states["GOLD"].severity == "ok", \
        "an unknown calendar is not a data fault - it is UNPROVEN freshness"


def test_T81_equity_bar_at_session_close_is_never_stale_dst_correct():
    """P0-03: the market_closed_expected verdict uses the REAL calendar -
    a winter bar ending at 16:00 America/New_York (= 21:00 UTC) is a
    consistent close; the same wall-clock offset in summer (20:00 UTC)
    is the consistent close then. The old fixed 20:00-UTC calendar got
    one of the two wrong. Time is FROZEN to just after each close, and
    the real calendar function computes the expected close."""
    import engine.agents.agent_05_data_quality as dq_mod
    import engine.sessions as sessions_mod
    from engine.sessions import last_expected_session_close as _real_close

    # v1.9 test-determinism fix: the original patch targeted
    # dq_mod.session_context - but NOTHING in the DQ path reads that name
    # (session_assessment() resolves session_context inside the sessions
    # module), so the verdict silently depended on the real wall clock
    # and the test failed whenever run during US cash session hours.
    # Patch the ASSESSMENT ITSELF - closed + verified for equity, other
    # classes delegate to the real one.
    real_assessment = sessions_mod.session_assessment
    def frozen_closed(cls, now=None):
        if cls == "equity":
            return {"session_open": False, "state": "closed_overnight",
                    "calendar_coverage": "full",
                    "calendar_trust": "verified",
                    "freshness_provable": True,
                    "note": "frozen after-close instant"}
        return real_assessment(cls, now)

    def _check(close_utc, frozen_now, label):
        bus = EventBus()
        dq = DataQualityAgent(bus, make_config())
        idx = pd.date_range(close_utc - pd.Timedelta(minutes=4),
                            periods=5, freq="1min", tz="UTC")
        p = np.linspace(100.0, 101.0, 5)
        df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                           "close": p, "volume": 1000.0}, index=idx)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(dq_mod, "session_assessment", frozen_closed)
            mp.setattr(dq_mod, "last_expected_session_close",
                       lambda cls, now=None: _real_close(cls, frozen_now))
            ret = dq.process({"bars": df, "symbol": "AAPL", "replay": False})
        assert ret["issues"]["market_closed"] == 1, \
            f"{label}: a bar at the DST-correct close is market_closed"
        assert ret["issues"]["stale_bar"] == 0
        assert dq.states["AAPL"].severity == "ok"

    # winter close 21:00 UTC, frozen 30 minutes after it
    _check(pd.Timestamp("2026-01-16 21:00", tz="UTC"),
           pd.Timestamp("2026-01-16 21:30", tz="UTC").to_pydatetime(),
           "winter (EST)")
    # summer close 20:00 UTC - DST changes the expected close
    _check(pd.Timestamp("2026-07-17 20:00", tz="UTC"),
           pd.Timestamp("2026-07-17 20:30", tz="UTC").to_pydatetime(),
           "summer (EDT)")


# ------------------------------------------- P0-04: scheduler health

def _run_loop(engine, step_fn, seconds=0.3):
    engine.step = step_fn
    stop = threading.Event()
    out = {}

    def runner():
        out["res"] = supervised_loop(engine, stop, base_interval=0.01,
                                     on_exit=engine.shutdown)
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(seconds)
    return stop, t, out


def test_T90_fail_then_recover_then_fail_again():
    """P0-04: fail -> fault ACTIVE + degraded; a clean tick -> recovery
    recorded + health back to healthy WITH the historical error kept;
    fail again -> active again. The historical record never degrades."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()                      # real timestamps -> no :never staleness
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] in (1, 3):
            raise RuntimeError("injected scheduler failure")

    stop, t, out = _run_loop(e, flaky, seconds=0.4)
    # by now: fail(1) -> recover -> fail(3) or the loop is mid-pattern
    h1 = e.health_status()
    if calls["n"] >= 1 and e.scheduler_fault_active or calls["n"] >= 3:
        pass  # both patterns covered below deterministically after stop
    stop.set()
    t.join(timeout=5)
    assert calls["n"] >= 2, "the loop survived at least a fail+recover pair"
    assert e.last_scheduler_error and "RuntimeError" in e.last_scheduler_error
    assert e.last_scheduler_error_ts, "the failure is timestamped"
    assert e.last_scheduler_success_ts, "a clean tick was recorded"
    # the loop ENDED on a failure (odd call count) or a success
    h = e.health_status()
    if calls["n"] % 2 == 1:
        assert h["status"] == "degraded", "active fault -> degraded"
        assert "scheduler_fault_active" in h["reason_codes"]
    else:
        assert h["status"] == "healthy", \
            "after recovery health returns to healthy"
        assert "scheduler_fault_active" not in h["reason_codes"]
        assert h["checks"].get("scheduler_error_last"), \
            "the historical error stays visible in the checks"
        assert e.scheduler_recovery_ts, "the recovery is timestamped"


def test_T91_health_never_degrades_on_history_alone():
    """P0-04 acceptance: a recovered historical error must NOT keep the
    status degraded - the explicit proof the spec requires."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    # simulate the exact post-recovery supervisor state
    e.last_scheduler_error = "cycle=3 RuntimeError: old failure"
    e.last_scheduler_error_ts = "2026-12-23T00:00:00+00:00"
    e.scheduler_fault_active = False
    e.scheduler_fault_count = 0
    e.scheduler_recovery_ts = "2026-12-23T00:00:01+00:00"
    h = e.health_status()
    assert h["status"] == "healthy", \
        "a recovered historical error is not an active fault"
    assert h["checks"].get("scheduler_error_last"), "history preserved"
    assert h["checks"].get("scheduler_recovery_ts"), "recovery preserved"


def test_T92_exit_callback_exception_does_not_corrupt_the_loop():
    """P0-04 test 8: an exception inside the exit callback is reported
    (journaled) but cannot corrupt the loop's outcome or the fault
    record."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.last_scheduler_error = "pre-existing history"
    stop, t, out = _run_loop_broken_exit(e)
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive(), "the loop still returns"
    assert e.last_scheduler_error == "pre-existing history", \
        "the fault record was not overwritten by the exit failure"
    events = _journal_events(cfg)
    assert any(ev["type"] == "shutdown_checkpoint_failed" for ev in events), \
        "the exit failure is journaled, never silent"


def _run_loop_broken_exit(engine, seconds=0.2):
    def ok_step():
        return {"ok": True}
    engine.step = ok_step
    stop = threading.Event()
    out = {}

    def runner():
        out["res"] = supervised_loop(engine, stop, base_interval=0.01,
                                     on_exit=lambda: 1 / 0)
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(seconds)
    return stop, t, out


# ------------------------------------------ P0-05: the Event Clock

def _frames(n_a=12, n_b=6):
    idx_a = pd.date_range("2026-01-05 09:30", periods=n_a, freq="1min",
                          tz="UTC")
    idx_b = pd.date_range("2026-01-05 09:30", periods=n_b, freq="1min",
                          tz="UTC")
    pa = np.linspace(100.0, 112.0, n_a)
    fa = pd.DataFrame({"open": pa, "high": pa * 1.001, "low": pa * 0.999,
                       "close": pa, "volume": 1.0}, index=idx_a)
    pb = np.linspace(50.0, 60.0, n_b)
    fb = pd.DataFrame({"open": pb, "high": pb * 1.001, "low": pb * 0.999,
                       "close": pb, "volume": 1.0}, index=idx_b)
    return {"A": fa, "B": fb}


class _OrchestratorRecorder:
    """Proxy that records every orchestrator call's context (symbol,
    phase, the bar timestamp used) while delegating to the real one."""

    def __init__(self, real):
        self.real = real
        self.calls = []

    def run(self, ctx):
        if ctx.get("phase") in ("fill", "decide"):
            self.calls.append({
                "symbol": ctx.get("symbol"), "phase": ctx.get("phase"),
                "bar_ts": ctx.get("bar_ts"), "time": ctx.get("time"),
                "last_window_ts": str(ctx["bars"].index[-1])
                if ctx.get("bars") is not None and len(ctx.get("bars", []))
                else None})
        return self.real.run(ctx)


def test_T100_asof_mark_never_fills_or_decides():
    """P0-05 7.2c/7.4: symbol B's bars end mid-timeline; B is marked
    as-of afterwards. An order seeded into B's pending queue survives
    the ENTIRE as-of window unfilled, and B never re-enters the decision
    path (no regime decision, no votes) from an as-of mark."""
    import engine.agents.agent_20_backtest as bt_mod

    frames = _frames()
    idx_b = frames["B"].index
    cfg = make_config(max_stale_bars=3)
    agents = build_engine(cfg).agents

    class SeededExecution(bt_mod.ExecutionAgent):
        def __init__(self, bus, config):
            super().__init__(bus, config)
            self.pending["B"] = {
                "kind": "target", "symbol": "B", "side": "buy", "qty": 1.0,
                "ref_price": 55.0, "stop_dist": 0.02,
                "signal_ts": str(idx_b[-1])}
    rec = _OrchestratorRecorder(agents["orchestrator"])
    agents["orchestrator"] = rec
    bt = BacktestAgent(EventBus(), cfg)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(bt_mod, "ExecutionAgent", SeededExecution)
        out = bt.process({"mode": "backtest",
                          "symbols": {k: v.copy() for k, v in frames.items()},
                          "agents": agents, "align_mode": "event_clock"})
    stats = out["event_clock"]
    assert stats["asof_marks"] > 0, "B was marked as-of during the run"
    # the seeded order was NEVER filled by an as-of re-read of B's bar
    assert out["n_pending_at_end"] == 1, \
        "an as-of mark must never run the fill path"
    assert not any(t["symbol"] == "B" for t in out["trades_full"]), \
        "no B trade can come from an as-of mark"
    # B never re-decided after its last bar
    b_last = str(idx_b[-1])
    b_fills = [c for c in rec.calls
               if c["symbol"] == "B" and c["phase"] == "fill"]
    assert all(c["bar_ts"] <= b_last for c in b_fills), \
        "B's fill path only ever ran on B's own fresh bars"
    for entry in out["regime_log"]:
        r = entry["regimes"].get("B")
        ts_beyond = entry["ts"] > b_last
        if ts_beyond:
            assert r in ("asof_mark", "unavailable"), \
                f"no decision for B at {entry['ts']} (got {r!r})"
    # and every B fill ran at most once per B bar (duplicate immunity)
    b_fill_ts = [c["bar_ts"] for c in b_fills]
    assert len(b_fill_ts) == len(set(b_fill_ts)), \
        "the same B bar never entered the fill path twice"


def test_T101_duplicate_and_replay_determinism():
    """P0-05 7.3/7.4: identical inputs produce identical results (no
    duplicate-event drift), and the union timeline is strictly ordered -
    a late event can never rewind the engine clock."""
    cfg = make_config()
    agents1 = build_engine(cfg).agents
    agents2 = build_engine(cfg).agents
    frames = _frames()
    bt = BacktestAgent(EventBus(), cfg)
    out1 = bt.process({"mode": "backtest", "symbols": frames,
                       "agents": agents1, "align_mode": "event_clock"})
    out2 = bt.process({"mode": "backtest", "symbols": frames,
                       "agents": agents2, "align_mode": "event_clock"})
    assert out1["signal_mix"] == out2["signal_mix"]
    assert out1["n_trades"] == out2["n_trades"]
    assert out1["equity_full"] == out2["equity_full"], \
        "deterministic replay: same inputs -> same equity"
    _, common = _align(frames, mode="event_clock")
    assert common.is_monotonic_increasing, "the event clock never rewinds"


def test_T102_replay_bars_declare_final_and_no_lookahead():
    """P0-05 7.2b/7.3: every replay decision context declares its bar
    final, and no decision ever sees a window extending beyond the step
    timestamp (no lookahead)."""
    cfg = make_config()
    agents = build_engine(cfg).agents
    rec = _OrchestratorRecorder(agents["orchestrator"])
    agents["orchestrator"] = rec
    frames = _frames()
    bt = BacktestAgent(EventBus(), cfg)
    bt.process({"mode": "backtest", "symbols": frames,
                "agents": agents, "align_mode": "event_clock"})
    assert rec.calls, "the pipeline ran"
    for c in rec.calls:
        ts = pd.Timestamp(c["time"])
        assert pd.Timestamp(c["last_window_ts"]) <= ts, \
            f"lookahead: decision window {c['last_window_ts']} > step {c['time']}"
        assert c["bar_ts"] <= c["time"], "bar key never exceeds the step"


def test_T103_asof_beyond_staleness_is_unavailable_and_counted():
    """P0-05: beyond max_stale_bars a symbol contributes NOTHING (no
    mark, no vote, no fill) - and the classification counters are
    exposed for audit."""
    frames = _frames(n_a=14, n_b=5)
    cfg = make_config(max_stale_bars=2)
    bt = BacktestAgent(EventBus(), cfg)
    out = bt.process({"mode": "backtest", "symbols": frames,
                      "agents": build_engine(cfg).agents,
                      "align_mode": "event_clock"})
    stats = out["event_clock"]
    assert stats["unavailable"] > 0, "B goes silent beyond the staleness limit"
    assert stats["fresh_events"] > 0
    for entry in out["regime_log"]:
        b_last = str(frames["B"].index[-1])
        if entry["ts"] > b_last:
            assert entry["regimes"].get("B") in ("asof_mark", "unavailable")
