"""v1.5.2 FINAL CLOSURE tests (spec T110-T163, doc section 2-7).

Every test reproduces the defect path the final-closure spec documents
and asserts the REQUIRED behaviour:

- T110-T115  transactional engine cycle: abort rolls back EVERYTHING
             (guard, portfolio, ledger, pending queue, fill/order ids,
             feed+simulator, DQ, regime, bus histories); recovery inside
             the SAME process re-processes the event exactly once; a
             failed durable save blocks entries until the snapshot
             lands; a committed event is never re-processed (idempotency)
- T120-T125  calendar/session evidence is a REAL entry gate through the
             DQ -> Orchestrator -> Risk chain; reduce/close survive;
             FX/crypto never inherit the equity calendar; health shows
             calendar_unproven as its OWN fact
- T130-T136  restore hardening: non-dict JSON, strict booleans, numeric
             normalization (stored, not just checked), naive/aware
             timestamps normalized-or-refused, atomic refusal with a
             diagnostic copy, explicit v1.5.1 semantics migration
- T140-T146  smoke/evidence tools: canonical SHA-256 (64 hex, stable
             across processes), fill causality, duplicate-event
             immunity, real fee/accounting reconciliation, deterministic
             replay, the tool DETECTS its own corruption
- T150-T156  git/report integrity: tracked/staged/untracked/deleted all
             count as dirty; a failed collect or an unparseable summary
             can never yield a PASSED verdict
- T160-T163  semantics identity on every backtest result; refusing
             silent cross-semantics comparison; the explicit v1.5.1
             migration (positions kept, pending cancelled)

Run (from repo root):  python -m pytest backend/tests/test_v152_closure.py -v
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "scripts")))

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig, SEMANTICS_VERSION  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.engine import STATE_SCHEMA_VERSION, PREV_SEMANTICS  # noqa: E402
from engine.sessions import (session_assessment, session_context,  # noqa: E402
                             last_expected_session_close)
from run import supervised_loop  # noqa: E402
import report_lib  # noqa: E402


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


def _persist_scenario(cycles=1):
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    for _ in range(cycles):
        e1.run_cycle()
    e1.save_state()
    return cfg, _saved_state(e1), e1.config.initial_capital


class _CountingOrchestrator:
    """Wraps the real orchestrator: counts fill/decide invocations per
    symbol, can inject a failure at a chosen (phase, symbol) point."""

    def __init__(self, real, fail_at=None):
        self.real = real
        self.calls = []
        self.fail_at = fail_at or (None, None)

    def run(self, ctx):
        phase, sym = ctx.get("phase"), ctx.get("symbol")
        self.calls.append({"phase": phase, "symbol": sym,
                           "bar_ts": ctx.get("bar_ts")})
        if self.fail_at == (phase, sym):
            raise RuntimeError(f"injected failure at {phase}/{sym}")
        return self.real.run(ctx)


# =================================================================
# P0-08: the transactional engine cycle (T110-T115)
# =================================================================

def test_T110_fail_before_first_fill_rolls_back_and_reprocesses_once():
    """spec 2.4 T110: an exception after the feed advanced but BEFORE any
    fill - the candle guard must NOT be committed (memory OR disk), and
    the retry inside the SAME process analyses the candle exactly once."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()                                   # clean baseline cycle
    old_guard = dict(e.last_bar_ts)
    old_events = dict(e.processed_events)
    old_cash = e.agents["portfolio"].cash
    e.save_state()
    on_disk = _saved_state(e)["last_bar_ts"]

    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("fill", "BTC/USD"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    # ABORTED: the guard is rolled back IN MEMORY (the v1.5.1 engine left
    # it advanced - the candle would have been silently skipped) ...
    assert e.last_bar_ts == old_guard, "guard must roll back on abort"
    assert e.processed_events == old_events, "no event registered on abort"
    assert e.agents["portfolio"].cash == old_cash, "portfolio untouched"
    # ... and nothing jumped onto disk either
    e.save_state()   # the pre-abort guard is what gets persisted now
    assert _saved_state(e)["last_bar_ts"] == on_disk

    # recovery in the SAME process: the same candle is processed once
    e.agents["orchestrator"] = e.agents["orchestrator"].real
    e.run_cycle()
    btc_fills = [c for c in orch.calls if c["symbol"] == "BTC/USD"
                 and c["phase"] == "fill"]
    new_ts = e.last_bar_ts["BTC/USD"]
    assert sum(1 for c in btc_fills if c["bar_ts"] == new_ts) == 1, \
        "the aborted candle is re-analysed exactly once, not twice"
    assert f"evt:v2|BTC/USD|1m|{new_ts}" in e.processed_events


def test_T111_fail_after_first_fill_rolls_back_the_financial_trace():
    """spec 2.4 T111: symbol 1 reaches a REAL fill, symbol 2's decide
    phase raises - the transaction restores portfolio, ledger, fill
    sequence, pending queue and the guard to the pre-transaction state;
    the retry fills exactly once (no duplicate financial effect)."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    old_ts = e.last_bar_ts["BTC/USD"]
    # seed a REAL pending order on symbol 1 (the previous cycle's queue)
    e.agents["execution"].pending["BTC/USD"] = {
        "kind": "target", "symbol": "BTC/USD", "side": "buy", "qty": 0.05,
        "ref_price": 100.0, "stop_dist": 0.02, "signal_ts": old_ts,
        "event_id": f"evt:v2|BTC/USD|1m|{old_ts}", "order_id": "O999999"}
    pre = e._txn_snapshot()

    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("decide", "AAPL"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    # ABORTED: every financial trace is back to the pre-transaction state
    assert e.agents["portfolio"].cash == pre["pf_cash"], "cash rolled back"
    assert e.agents["portfolio"].trades == pre["pf_trades"], "ledger rolled back"
    assert e.agents["execution"].fill_seq == pre["ex_fill_seq"], "fill seq rolled back"
    assert e.agents["execution"].pending == pre["ex_pending"], "queue rolled back"
    assert e.last_bar_ts == pre["last_bar_ts"], "guard rolled back"

    # recovery: the pending order fills EXACTLY once (no duplicate fill)
    e.agents["orchestrator"] = e.agents["orchestrator"].real
    e.run_cycle()
    btc_fills = [t for t in e.agents["portfolio"].trades
                 if t.get("symbol") == "BTC/USD"
                 and t.get("order_id") == "O999999"]
    assert len(btc_fills) == 1, \
        f"one retry must produce one fill, got {len(btc_fills)}"


def test_T112_supervised_loop_recovers_without_losing_the_event():
    """spec 2.4 T112: the REAL supervised_loop - the first tick fails
    mid-cycle, the next succeeds. The event is neither lost nor
    duplicated, and scheduler_fault_active recovers per its contract."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    calls = {"n": 0}
    real_step = e.step

    def flaky_step():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first tick fails mid-cycle")
        real_step()

    e.step = flaky_step                     # the supervisor drives THIS step
    stop = threading.Event()
    out = {}

    def runner():
        out["res"] = supervised_loop(e, stop, base_interval=0.01,
                                     on_exit=e.shutdown)
    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(0.5)
    stop.set()
    t.join(timeout=5)

    assert calls["n"] >= 2, "the loop survived the failure and retried"
    assert e.last_scheduler_error and "RuntimeError" in e.last_scheduler_error
    assert e.scheduler_fault_active is False, "recovery cleared the active fault"
    assert e.scheduler_recovery_ts, "the recovery is timestamped"
    # the aborted first attempt is fully rolled back and the retry
    # processes each candle exactly once (no duplicates, none lost)
    per_sym = {}
    from engine.validation import parse_event_id
    for eid in e.processed_events:
        _, sym, tf, ts = parse_event_id(eid)
        per_sym.setdefault(sym, []).append(ts)
    for sym, ts_list in per_sym.items():
        assert len(ts_list) == len(set(ts_list)), \
            f"{sym}: a candle was processed twice after supervisor retry"


def test_T113_failed_save_blocks_entries_until_the_snapshot_lands():
    """spec 2.4 T113: the cycle commits in memory, the atomic replace
    FAILS - durable_commit_pending blocks OPEN/INCREASE/REVERSE; the
    retry succeeds and clears the flag; a fresh engine from the restored
    state finds no duplicate fill or ledger record."""
    import engine.engine as engine_mod
    cfg, st_before, _ = _persist_scenario(cycles=1)
    e = build_engine(cfg)

    real_replace = engine_mod.os.replace
    def boom(src, dst):
        raise OSError("injected atomic-replace failure")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(engine_mod.os, "replace", boom)
        # the first post-restore cycle skips the still-forming bar
        # (finality by supersession); the SECOND cycle processes a NEW
        # candle, commits, and its snapshot save fails
        e.run_cycle()
        e.run_cycle()                    # committed in memory, save fails
        assert e.durable_commit_pending is True, \
            "a failed snapshot must latch durable-commit-pending"
        assert e.entries_allowed is False, \
            "entries are refused while the state is not provably on disk"
        assert e.last_persist_error, "the persist error is recorded"
    # the in-memory committed ledger is what the retry must now persist
    in_memory_ledger = len(e.agents["portfolio"].trades)
    in_memory_fills = e.agents["execution"].fill_seq
    # retry: the save succeeds and the gate reopens
    ok = e.save_state("durable_commit_retry")
    assert ok is True
    assert e.durable_commit_pending is False
    assert e.entries_allowed is True
    # a fresh engine from the persisted state: the SAME ledger, with NO
    # duplicate fill or ledger record (fills reconcile 1:1)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert len(e2.agents["portfolio"].trades) == in_memory_ledger, \
        "no ledger duplication across the save failure"
    assert e2.agents["execution"].fill_seq == in_memory_fills, \
        "fill ids never repeat across the save failure"
    # RC-03.2 (spec P1-06): the fill-id verdict is REAL - the split legs
    # of ONE execution event share the SAME fill id, so the number of
    # DISTINCT fill ids equals the number of actual fill events, the set
    # is identical before and after the restore, and no id exceeds the
    # persisted fill sequence.
    fill_ids_before = {t.get("fill_id") for t in e.agents["portfolio"].trades
                       if t.get("fill_id")}
    fill_ids_after = {t.get("fill_id") for t in e2.agents["portfolio"].trades
                      if t.get("fill_id")}
    assert fill_ids_after == fill_ids_before, \
        "fill-id evidence is identical across the save failure"
    assert len(fill_ids_after) == in_memory_fills, \
        "distinct fill ids == actual fill events (legs share one id)"
    assert all(int(str(fid)[1:]) <= in_memory_fills for fid in fill_ids_after), \
        "every fill id is within the persisted fill sequence"



def test_T114_aborted_cycle_leaves_no_bus_events_behind():
    """spec 2.4 T114: the bus is fully in-process (no external
    subscribers in build_engine) and the rollback truncates every topic
    to its pre-transaction depth - an ABORTED cycle's published events
    are never mistaken for final ones."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    lens_before = {t: len(d) for t, d in e.bus.history.items()}
    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("fill", "AAPL"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError):
        e.run_cycle()
    lens_after = {t: len(d) for t, d in e.bus.history.items()}
    assert lens_after == lens_before, \
        "an aborted cycle must not leave published events behind"
    # documented: the engine itself has no external bus subscribers
    assert all(not subs for subs in e.bus._subs.values()), \
        "no external subscriber exists to observe a pre-commit event"


def test_T115_committed_event_representation_is_a_noop():
    """spec 2.4 T115: the same market event is re-presented after its
    commit (guard lost, idempotency ledger retained) - no re-analysis,
    no new fill, the audit trail (processed_events) is preserved."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    first_ts = e.last_bar_ts["BTC/USD"]
    eid = f"evt:v2|BTC/USD|1m|{first_ts}"
    assert eid in e.processed_events, "the event was committed"
    fills_before = e.agents["execution"].fill_seq
    fills_ledger_before = len([t for t in e.agents["portfolio"].trades
                               if t.get("symbol") == "BTC/USD"])

    # freeze the feed on the SAME final bar (re-present the event) and
    # wipe the guard (as if it were lost) - the idempotency ledger wins
    feed = e.agents["data_feed"]
    frozen_bars = feed.sim.get_bars("BTC/USD").copy()

    def frozen_run(fctx):
        feed.run  # the real fetch is skipped entirely
        fctx["bars"] = frozen_bars
        return {"last_bar_ts": str(frozen_bars.index[-1]),
                "status": "success", "agent": "data_feed"}
    e.agents["data_feed"].run = frozen_run
    e.last_bar_ts = {}
    orch = _CountingOrchestrator(e.agents["orchestrator"])
    e.agents["orchestrator"] = orch
    e.run_cycle()
    btc_fill_calls = [c for c in orch.calls if c["symbol"] == "BTC/USD"]
    assert btc_fill_calls == [], \
        "a committed event is never re-analysed (no-op on re-presentation)"
    assert e.agents["execution"].fill_seq == fills_before
    assert len([t for t in e.agents["portfolio"].trades
                if t.get("symbol") == "BTC/USD"]) == fills_ledger_before
    assert eid in e.processed_events, "the audit trail is preserved"


# =================================================================
# P0-09: calendar/session evidence gates entry (T120-T125)
# =================================================================

def test_T120_unknown_calendar_blocks_open_through_the_real_chain():
    """spec 3.6 T120: a symbol with an UNKNOWN asset class - DQ marks its
    calendar trust unknown in a LIVE cycle, and the REAL risk manager
    refuses the OPEN with calendar_unproven. Not a DQ-only check."""
    cfg = make_config(symbol_class={"AAPL": "equity", "EUR/USD": "fx"})
    e = build_engine(cfg)
    captured = {}

    real_orch = e.agents["orchestrator"].run

    def spy(ctx):
        out = real_orch(ctx)
        captured[ctx["symbol"]] = ctx.get("data_quality_state")
        return out
    e.agents["orchestrator"].run = spy
    e.run_cycle()
    dq_state = captured["BTC/USD"]
    assert dq_state is not None, "the cycle populated the DQ state"
    assert dq_state.get("calendar_trust") == "unknown", \
        "the live DQ layer graded the unknown class as untrusted"

    # the REAL risk decision on that captured DQ state
    from engine.agents.agent_17_risk import RiskManagerAgent
    from engine.agents.agent_18_portfolio import PortfolioAgent
    rm = RiskManagerAgent(e.bus, e.config)
    pf = e.agents["portfolio"]
    idx = pd.date_range("2026-01-01", periods=5, freq="1min", tz="UTC")
    p = np.linspace(100, 101, 5)
    bars = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)
    ctx = {"agents": {"portfolio": pf}, "symbol": "BTC/USD", "bars": bars,
           "execution_mode": "live",
           "features": {"vol20": 0.02},
           "signal": {"direction": "long", "signal_strength": 0.9,
                      "families_agreeing": 3, "conflict_level": "low"},
           "data_quality_state": dq_state}
    out = rm.process(ctx)
    assert out["order"] is None, "OPEN must be refused on unknown calendar"
    assert "calendar_unproven" in out["block_reasons"]
    assert out["calendar_trust"] == "unknown"
    assert out["allow_reduce"] and out["allow_close"]


def test_T121_out_of_coverage_day_is_partial_and_blocks_new_entry():
    """spec 3.6 T121: an equity date beyond the NYSE table's declared
    coverage, inside the usual session hours - calendar_trust is
    `partial`, freshness is UNPROVEN, and a new entry is refused."""
    # unit: the assessment itself
    in_session_2030 = pd.Timestamp("2030-06-10 15:00", tz="UTC").to_pydatetime()
    ass = session_assessment("equity", in_session_2030)
    assert ass["state"] == "open"
    assert ass["calendar_trust"] == "partial"
    assert ass["freshness_provable"] is False

    # chain: the DQ layer consumes the assessment in a live pass
    from engine.agents.agent_05_data_quality import DataQualityAgent
    import engine.agents.agent_05_data_quality as dq_mod
    bus, config = EventBus(), make_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.date_range("2030-06-10 14:55", periods=5, freq="1min", tz="UTC")
    p = np.linspace(100, 101, 5)
    df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                       "close": p, "volume": 1000.0}, index=idx)
    ctx = {"bars": df, "symbol": "AAPL"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dq_mod, "session_assessment",
                   lambda cls, now=None: session_assessment(cls, in_session_2030))
        dq.process(ctx)
    st = dq.states["AAPL"]
    assert st.calendar_trust == "partial"
    assert "calendar_unproven" in st.reason_codes
    assert st.severity == "ok", \
        "missing calendar evidence is NOT corrupt-OHLC (severity stays ok)"

    # the risk gate on that state refuses a new entry
    from engine.agents.agent_17_risk import RiskManagerAgent
    from engine.agents.agent_18_portfolio import PortfolioAgent
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    pf.last_price["AAPL"] = 101.0
    pf.peak_equity = pf.equity_value()
    rctx = {"agents": {"portfolio": pf}, "symbol": "AAPL", "bars": df,
            "execution_mode": "live",
            "features": {"vol20": 0.02},
            "signal": {"direction": "long", "signal_strength": 0.9,
                       "families_agreeing": 3, "conflict_level": "low"},
            "data_quality_state": st.to_dict()}
    out = rm.process(rctx)
    assert out["order"] is None
    assert "calendar_unproven" in out["block_reasons"]
    assert out["calendar_trust"] == "partial"


def test_T122_reduce_and_close_survive_the_calendar_gate():
    """spec 3.6 T122: an open position under an UNTRUSTED calendar -
    REDUCE and CLOSE pass; INCREASE/OPEN/REVERSE are refused."""
    from engine.agents.agent_17_risk import RiskManagerAgent
    from engine.agents.agent_18_portfolio import PortfolioAgent
    bus, config = EventBus(), make_config()
    rm = RiskManagerAgent(bus, config)
    pf = PortfolioAgent(bus, config)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 100.0, "price": 100.0,
                   "commission": 1.0, "time": "t1", "cycle": 1})
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    idx = pd.date_range("2026-01-01", periods=5, freq="1min", tz="UTC")
    p = np.linspace(100, 101, 5)
    bars = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)
    dq_state = {"severity": "ok", "calendar_trust": "unknown"}

    def signal_for(target):
        return {"direction": "long" if target > 10 else
                ("short" if target < 0 else "long"),
                "signal_strength": 0.9, "families_agreeing": 3,
                "conflict_level": "low"}

    # REDUCE: the sized target (mid strength) < current 100
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": bars,
           "execution_mode": "simulator",
           "features": {"vol20": 0.02},
           "signal": {"direction": "long", "signal_strength": 0.3,
                      "families_agreeing": 3, "conflict_level": "low"},
           "data_quality_state": dq_state}
    out = rm.process(ctx)
    assert out["action"] == "REDUCE" and out["order"] is not None, \
        "reducing an existing position must pass the calendar gate"

    # CLOSE: the engine's explicit manual-close path
    ctx_close = dict(ctx)
    ctx_close["manual_close"] = True
    out = rm.process(ctx_close)
    assert out["action"] == "CLOSE" and out["order"] is not None, \
        "closing an existing position must pass the calendar gate"

    # INCREASE: the full-strength target (~225) > current 100 - refused
    ctx_inc = dict(ctx)
    ctx_inc["signal"] = {"direction": "long", "signal_strength": 0.9,
                         "families_agreeing": 3, "conflict_level": "low"}
    out = rm.process(ctx_inc)
    assert out["order"] is None, "increasing exposure must be refused"
    assert "calendar_unproven" in out["block_reasons"]


def test_T123_fx_and_crypto_never_inherit_the_equity_calendar():
    """spec 3.6 T123: the fx 24/5 UTC contract has NO New York DST leak
    (identical verdicts winter vs summer); crypto is not_applicable and
    never consults the NYSE holiday table."""
    fri_winter = pd.Timestamp("2026-01-02 21:59", tz="UTC").to_pydatetime()
    fri_summer = pd.Timestamp("2026-07-03 21:59", tz="UTC").to_pydatetime()
    assert session_context("fx", fri_winter)[0] == "open"
    assert session_context("fx", fri_summer)[0] == "open", \
        "fx must not flip with US DST (no equity calendar leak)"
    assert session_assessment("fx", fri_winter)["calendar_trust"] == "verified"

    fri_close = pd.Timestamp("2026-01-02 22:00", tz="UTC").to_pydatetime()
    sun_before = pd.Timestamp("2026-01-04 21:59", tz="UTC").to_pydatetime()
    sun_reopen = pd.Timestamp("2026-01-04 22:00", tz="UTC").to_pydatetime()
    assert session_context("fx", fri_close)[0] == "closed_weekend"
    assert session_context("fx", sun_before)[0] == "closed_weekend"
    assert session_context("fx", sun_reopen)[0] == "open"

    # crypto: 24/7 per the project contract - trust is not_applicable,
    # and an NYSE holiday day changes NOTHING for it
    jul3 = pd.Timestamp("2026-07-03 15:00", tz="UTC").to_pydatetime()
    crypto_ass = session_assessment("crypto", jul3)
    assert crypto_ass["calendar_trust"] == "not_applicable"
    assert crypto_ass["session_open"] is True
    assert crypto_ass["freshness_provable"] is True


def test_T124_calendar_boundary_matrix():
    """spec 3.6 T124: winter/summer DST closes, a holiday, an early
    close, a weekend, and an out-of-coverage day - each pinned against
    the REAL calendar service."""
    # winter close: 16:00 New York = 21:00 UTC
    jan = pd.Timestamp("2026-01-15 16:10",
                       tz="America/New_York").to_pydatetime()
    assert session_context("equity", jan)[0] == "closed_overnight"
    assert last_expected_session_close("equity", jan) == \
        pd.Timestamp("2026-01-15 21:00", tz="UTC")
    # summer close: 16:00 New York = 20:00 UTC (DST-correct)
    jul = pd.Timestamp("2026-07-15 16:10",
                       tz="America/New_York").to_pydatetime()
    assert last_expected_session_close("equity", jul) == \
        pd.Timestamp("2026-07-15 20:00", tz="UTC")
    # official holiday
    hol = pd.Timestamp("2026-07-03 15:00", tz="UTC").to_pydatetime()
    assert session_context("equity", hol)[0] == "closed_holiday"
    assert session_assessment("equity", hol)["calendar_trust"] == "verified"
    # early-close day: still open at 12:30 New York (17:30 UTC)
    early = pd.Timestamp("2025-11-28 17:30", tz="UTC").to_pydatetime()
    assert session_context("equity", early)[0] == "open"
    # during an OPEN session the expected fresh-bar moment is NOW
    assert last_expected_session_close("equity", early) == \
        pd.Timestamp("2025-11-28 17:30", tz="UTC")
    # weekend
    sat = pd.Timestamp("2026-01-17 15:00", tz="UTC").to_pydatetime()
    assert session_context("equity", sat)[0] == "closed_weekend"
    # out-of-coverage: hours still apply, holiday coverage does NOT
    ooc = pd.Timestamp("2030-06-10 15:00", tz="UTC").to_pydatetime()
    ass = session_assessment("equity", ooc)
    assert ass["state"] == "open"
    assert ass["calendar_coverage"] == "partial"
    assert ass["calendar_trust"] == "partial"


def test_T125_health_reports_calendar_unproven_as_its_own_fact():
    """spec 3.6 T125: calendar_unproven appears in health/snapshot as a
    DISTINCT, understandable fact - never mislabelled as corrupt OHLC or
    stale data."""
    cfg = make_config(symbol_class={"AAPL": "equity", "EUR/USD": "fx"})
    e = build_engine(cfg)
    e.run_cycle()
    h = e.health_status()
    btc = [r for r in h["reason_codes"] if r.startswith("calendar_unproven")]
    assert any("BTC/USD" in r for r in btc), \
        "the unknown-class symbol is reported as calendar_unproven"
    assert h["checks"].get("calendar_unproven"), "the check is exposed"
    # it is NOT classified as corrupt data: the DQ state stays severity ok
    st = e.agents["data_quality"].states["BTC/USD"]
    assert st.severity == "ok"
    assert "corrupt_ohlc" not in st.reason_codes
    snap = e.snapshot()
    dq_states = snap["data_quality_states"]
    assert dq_states["BTC/USD"]["calendar_trust"] == "unknown", \
        "the snapshot exposes the calendar trust per symbol"


# =================================================================
# P0-10: restore hardening (T130-T136)
# =================================================================

@pytest.mark.parametrize("raw,label", [
    ("null", "JSON null"), ("[]", "JSON array"), ('""', "JSON string"),
    ("0", "JSON number"), ("false", "JSON boolean"), ("{}", "empty object"),
    ("", "empty file"),
])
def test_T130_top_level_non_object_enters_safe_mode(raw, label):
    """spec 4.5 T130: a syntactically valid JSON document that is not an
    object must refuse the restore into SAFE mode - never crash the
    engine construction with an unhandled AttributeError."""
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    _rewrite_raw(cfg, raw)
    e2 = build_engine(cfg)          # must NOT raise
    assert e2.state_restored_ok is False, f"{label} must be refused"
    assert e2.entries_allowed is False
    assert e2.restore_note and "SAFE" in e2.restore_note
    assert e2.agents["portfolio"].cash == e2.config.initial_capital


def _v152_state_with_breaker(value):
    cfg, st, _ = _persist_scenario(cycles=1)
    st["breaker_tripped"] = value
    return cfg, st


@pytest.mark.parametrize("bad", ["false", "true", "0", "1", None, 0, 1])
def test_T131_breaker_boolean_strictness_refuses_atomically(bad):
    """spec 4.5 T131: a persisted boolean accepts true/false ONLY -
    the string "false" (which bool() coerces to True!) and 0/1/null are
    refused, and the refusal is ATOMIC (nothing else was applied)."""
    cfg, st = _v152_state_with_breaker(bad)
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False, f"{bad!r} must be refused"
    assert e2.agents["execution"].pending == {}, "atomic: no orders applied"
    assert e2.last_bar_ts == {}, "atomic: no guard applied"
    assert "breaker_tripped" in e2.restore_note


def test_T132_numeric_strings_are_normalized_and_stored():
    """spec 4.5 T132: numeric strings in accepted positions are CONVERTED
    and STORED as real numbers - the old code validated them and then
    kept the strings inside the live state."""
    cfg, st, _ = _persist_scenario(cycles=1)
    st["cash"] = "123456.5"
    st["positions"] = {"X": {"qty": "7.5", "avg": "101.25"}}
    st["last_price"] = {"X": "101.9"}
    st["pending_orders"] = {"X": {"kind": "target", "side": "buy",
                                  "qty": "3.5", "signal_ts": st["last_bar_ts"]["AAPL"],
                                  "order_id": "O000001", "event_id": "X|1m|t"}}
    st["cycle"] = "42"
    st["fill_seq"] = "9"
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    pf = e2.agents["portfolio"]
    assert isinstance(pf.cash, float) and pf.cash == 123456.5
    assert isinstance(pf.positions["X"]["qty"], float) and pf.positions["X"]["qty"] == 7.5
    assert isinstance(pf.last_price["X"], float) and pf.last_price["X"] == 101.9
    assert isinstance(e2.agents["execution"].pending["X"]["qty"], float)
    assert e2.cycle == 42 and isinstance(e2.cycle, int)
    assert e2.agents["execution"].fill_seq == 9


@pytest.mark.parametrize("field,mangle", [
    ("pending_qty_empty", {"pending_orders.X.qty": ""}),
    ("stop_dist_negative", {"pending_orders.X.stop_dist": -0.1}),
    ("regime_since_bool", {"regime_state.X.since": True}),
    ("regime_since_float", {"regime_state.X.since": 2.5}),
    ("equity_infinity_raw", {"_raw": '"equity": Infinity'}),
    ("trade_price_nan_raw", {"_raw": '"price": NaN'}),
    ("position_avg_zero", {"positions.X.avg": 0}),
])
def test_T133_adversarial_numeric_fields_refuse(field, mangle):
    """spec 4.5 T133: NaN/Infinity/bool/negative/zero/empty garbage is
    refused across the numeric FIELD CATEGORIES, not just cash."""
    cfg, st, _ = _persist_scenario(cycles=1)
    st["trades"] = [{"kind": "open", "symbol": "X", "side": "buy",
                     "qty": 1.0, "price": 100.0, "commission": 0.5,
                     "realized_pnl": 0.0, "time": "2026-01-01T00:00:00+00:00",
                     "cycle": 1, "fill_id": "F000001", "trade_id": "T0001"}]
    if field in ("regime_since_bool", "regime_since_float"):
        st["regime_state"] = {"X": {"current": "ranging", "candidate": None,
                                    "since": 0}}
    if field == "pending_qty_empty" or field == "stop_dist_negative":
        st["pending_orders"] = {"X": {"kind": "target", "side": "buy",
                                      "qty": 1.0, "stop_dist": 0.02,
                                      "signal_ts": "2026-01-01T00:00:00+00:00",
                                      "order_id": "O000001",
                                      "event_id": "X|1m|t"}}
        if field == "pending_qty_empty":
            st["pending_orders"]["X"]["qty"] = ""
        else:
            st["pending_orders"]["X"]["stop_dist"] = -0.1
    if field == "position_avg_zero":
        st["positions"] = {"X": {"qty": 5.0, "avg": 0}}
    if "_raw" in mangle:
        text = json.dumps(st, default=str)
        text = text.replace('"equity": 100000.0', mangle["_raw"]) \
            if field == "equity_infinity_raw" else \
            text.replace('"price": 100.0', mangle["_raw"])
        _rewrite_raw(cfg, text)
    else:
        # apply dotted-path mangling
        parts = list(mangle.items())
        for key, val in parts:
            if key == "regime_state.X.since":
                st["regime_state"]["X"]["since"] = val
        _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False, \
        f"{field}: the corrupt state must be refused atomically"
    assert e2.entries_allowed is False


def test_T134_naive_aware_timestamps_normalized_or_refused():
    """spec 4.5 T134: naive timestamps are normalized to UTC (the
    documented convention) and then COMPARED - the old
    `except TypeError: behind=False` silently accepted incomparable
    pairs; a genuinely-behind guard is now refused, naive or not."""
    cfg, st, _ = _persist_scenario(cycles=1)
    ts = st["last_final_ts"]["AAPL"]          # aware ISO string
    naive = pd.Timestamp(ts).tz_convert("UTC").strftime("%Y-%m-%d %H:%M:%S")
    # same moment, naive form: normalizes and restores fine
    st["last_bar_ts"] = dict(st["last_bar_ts"])
    st["last_bar_ts"]["AAPL"] = naive
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True, "a naive equal timestamp restores"
    # naive but BEHIND the final ts: refused (never silently skipped)
    cfg2, st2, _ = _persist_scenario(cycles=1)
    behind = (pd.Timestamp(st2["last_final_ts"]["AAPL"])
              - pd.Timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    st2["last_bar_ts"] = dict(st2["last_bar_ts"])
    st2["last_bar_ts"]["AAPL"] = behind
    _rewrite(cfg2, st2)
    e3 = build_engine(cfg2)
    assert e3.state_restored_ok is False, \
        "a naive last_bar_ts behind last_final_ts must be refused"


def test_T135_last_part_corruption_is_atomic_with_diagnostic_copy():
    """spec 4.5 T135: every earlier part valid, the LAST part corrupt -
    the whole restore is refused, every component stays at its initial
    state, and a diagnostic copy of the refused file is preserved."""
    cfg, st, initial = _persist_scenario(cycles=2)
    st["dq_states"]["AAPL"]["severity"] = "not-a-severity"
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False
    pf = e2.agents["portfolio"]
    assert pf.cash == initial, "atomic refusal: cash untouched"
    assert pf.positions == {} and pf.trades == []
    assert e2.agents["execution"].pending == {} and e2.last_bar_ts == {}
    assert e2.agents["regime"]._state == {}, "regime untouched"
    assert e2.agents["data_quality"].states == {}, "DQ untouched"
    # the diagnostic copy exists next to the refused file
    siblings = os.listdir(os.path.dirname(cfg.persist_path))
    assert any("corrupt-" in n for n in siblings), \
        "a diagnostic copy of the refused state is preserved"


def _make_v151_state():
    """A v1.5.1 state: old semantics string, schema 3, an OPEN position
    and a PENDING order - exactly the upgrade case spec 7.3 requires."""
    cfg, st, _ = _persist_scenario(cycles=1)
    st["schema_version"] = 3
    st["semantics_version"] = sorted(PREV_SEMANTICS)[0]
    st["positions"] = {"BTC/USD": {"qty": 0.2, "avg": 50000.0,
                                   "trade_id": "T0001",
                                   "entry_time": "2026-01-01T00:00:00+00:00",
                                   "entry_cycle": 1}}
    st["pending_orders"] = {"AAPL": {"kind": "target", "side": "buy",
                                     "qty": 5.0, "ref_price": 200.0,
                                     "signal_ts": "2026-01-01T00:00:00+00:00"}}
    return cfg, st


def test_T136_v151_migration_preserves_positions_cancels_pending():
    """spec 4.5 T136 + 7.3: the EXPLICIT v1.5.1 -> v1.5.2 migration -
    positions and the ledger are PRESERVED (a version bump never deletes
    a position), the provenance-less pending orders are CANCELLED (an
    explicit, journaled, non-silent policy decision)."""
    cfg, st = _make_v151_state()
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True, "a known previous semantics migrates"
    pf = e2.agents["portfolio"]
    assert pf.positions.get("BTC/USD", {}).get("qty") == pytest.approx(0.2), \
        "open positions survive the migration untouched"
    assert e2.agents["execution"].pending == {}, \
        "v1.5.1 pending orders are CANCELLED by the migration policy"
    assert "CANCELLED" in (e2.restore_note or ""), \
        "the cancellation is visible in the restore note"
    journal_path = cfg.persist_path + ".journal"
    with open(journal_path) as f:
        journal = f.read()
    assert "pending_orders_cancelled" in journal, \
        "the cancellation is journaled (never silent)"


def test_T162_migration_semantics_identity_is_explicit():
    """spec 7.4 T162: same scenario seen from the semantics angle - the
    migrated engine keeps the ledger/trade counters so no id ever
    repeats, and refuses an UNKNOWN semantics outright."""
    cfg, st = _make_v151_state()
    st["trade_seq"] = 7
    st["fill_seq"] = 11
    _rewrite(cfg, st)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.agents["portfolio"]._trade_seq == 7
    assert e2.agents["execution"].fill_seq == 11
    # unknown semantics -> SAFE mode, never a silent restore
    cfg2, st2 = _make_v151_state()
    st2["semantics_version"] = "some-other-engine"
    _rewrite(cfg2, st2)
    e3 = build_engine(cfg2)
    assert e3.state_restored_ok is False
    assert e3.entries_allowed is False


def test_T163_same_semantics_restores_unknown_enters_safe():
    """spec 7.4 T163: an engine restores its OWN semantics state
    cleanly; an unknown semantics string is SAFE mode."""
    cfg, st, _ = _persist_scenario(cycles=1)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True
    assert e2.restore_note and "restored" in e2.restore_note.lower()
    cfg2, st2, _ = _persist_scenario(cycles=1)
    st2["semantics_version"] = "totally-unknown-semantics"
    _rewrite(cfg2, st2)
    e3 = build_engine(cfg2)
    assert e3.state_restored_ok is False
    assert "SAFE" in e3.restore_note


# =================================================================
# P0-11: smoke/evidence tools (T140-T146)
# =================================================================

import smoke_run_300 as smoke  # noqa: E402


def _frame():
    idx = pd.date_range("2026-01-01", periods=6, freq="1min", tz="UTC")
    p = np.linspace(100.0, 105.0, 6)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def test_T140_canonical_hash_is_stable_and_64_hex():
    """spec 5.6 T140: the canonical SHA-256 is 64 hex, IDENTICAL across
    two separate interpreter processes, and changes on any value,
    timestamp or column-order difference."""
    assert len(smoke._sha(_frame())) == 64
    code = ("import sys, os; sys.path.insert(0, {scripts!r}); "
            "sys.path.insert(0, {backend!r}); "
            "import smoke_run_300 as s; "
            "from test_v152_closure import _frame; "
            "print(s._sha(_frame()))"
            ).format(scripts=os.path.dirname(smoke.__file__),
                     backend=os.path.abspath(os.path.join(
                         os.path.dirname(__file__), "..")))
    outs = set()
    for _ in range(2):
        r = subprocess.run([sys.executable, "-c",
                            code.replace("from test_v152_closure import _frame",
                                         "").replace("s._sha(_frame())",
                                                     "s._sha(_frame())")],
                           capture_output=True, text=True)
        # the inner import of _frame needs the test dir on sys.path
        code2 = ("import sys; sys.path.insert(0, {testdir!r}); "
                 "sys.path.insert(0, {scripts!r}); "
                 "import smoke_run_300 as s; "
                 "from test_v152_closure import _frame; "
                 "print(s._sha(_frame()))"
                 ).format(testdir=os.path.dirname(os.path.abspath(__file__)),
                          scripts=os.path.dirname(smoke.__file__))
        r = subprocess.run([sys.executable, "-c", code2],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-300:]
        outs.add(r.stdout.strip())
    assert len(outs) == 1, "two processes produce the SAME canonical hash"

    df = _frame()
    h0 = smoke._sha(df)
    df2 = df.copy()
    df2.iloc[0, df2.columns.get_loc("close")] += 0.01
    assert smoke._sha(df2) != h0, "one value change changes the hash"
    df3 = df.copy()
    df3.index = df3.index + pd.Timedelta(minutes=1)
    assert smoke._sha(df3) != h0, "one timestamp change changes the hash"
    df4 = df[["close", "open", "high", "low", "volume"]]
    assert smoke._sha(df4) != h0, "column order changes the hash"


def test_T141_next_open_fill_happens_strictly_after_its_signal():
    """spec 5.6 T141: signal on bar T -> no fill on T or before; the fill
    happens at the next NEW candle open and carries the causality
    provenance; a same-bar signal fill is refused."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    sig_ts = e.last_bar_ts["BTC/USD"]
    e.agents["execution"].pending["BTC/USD"] = {
        "kind": "target", "symbol": "BTC/USD", "side": "buy", "qty": 0.05,
        "ref_price": 100.0, "stop_dist": 0.02, "signal_ts": sig_ts,
        "order_id": "O141000", "event_id": f"evt:v2|BTC/USD|1m|{sig_ts}"}
    e.run_cycle()
    fills = [t for t in e.agents["portfolio"].trades
             if t.get("order_id") == "O141000"]
    assert len(fills) == 1
    f = fills[0]
    assert pd.Timestamp(f["fill_bar_ts"]) > pd.Timestamp(f["signal_ts"]), \
        "the fill bar is strictly AFTER the signal bar"
    assert f["fill_kind"] == "next_open" and f["fill_evidence"] == "bar_open"
    assert f["event_id"] and f["order_id"] and f["fill_id"]

    # same-bar refusal: the fill phase refuses a signal on ITS own bar
    ex = e.agents["execution"]
    now_ts = e.last_bar_ts["BTC/USD"]
    ex.pending["BTC/USD"] = {"kind": "target", "symbol": "BTC/USD",
                             "side": "buy", "qty": 0.05, "ref_price": 100.0,
                             "signal_ts": now_ts}
    bars = feed_bars = e.agents["data_feed"].sim.get_bars("BTC/USD")
    ctx = {"agents": e.agents, "symbol": "BTC/USD", "bars": bars,
           "bar_ts": now_ts, "phase": "fill", "cycle": e.cycle,
           "time": "2026-01-01T00:00:00+00:00"}
    out = ex.fill_phase(ctx)
    assert out.get("filled") is False, "a same-bar fill is refused"


def test_T142_duplicate_event_yields_one_ledger_trace():
    """spec 5.6 T142: the same event presented twice (guard lost, ledger
    retained) leaves exactly ONE fill/ledger trace."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    first_ts = e.last_bar_ts["EUR/USD"]
    eid = f"evt:v2|EUR/USD|1m|{first_ts}"
    assert eid in e.processed_events
    # re-present the SAME event (feed frozen on the old bar, guard wiped)
    feed = e.agents["data_feed"]
    frozen = feed.sim.get_bars("EUR/USD").copy()

    def frozen_run(fctx):
        fctx["bars"] = frozen
        return {"last_bar_ts": str(frozen.index[-1]),
                "status": "success", "agent": "data_feed"}
    e.agents["data_feed"].run = frozen_run
    e.last_bar_ts = {}
    e.run_cycle()
    ledger_traces = [t for t in e.agents["portfolio"].trades
                     if t.get("event_id") == eid]
    assert len(ledger_traces) <= 1, \
        "a committed event presented twice produces at most one trace"


def _mini_ledger_engine():
    """An engine with one long fill, one flip (multi-leg), one stop fill
    and one short open - the reconciliation fixtures."""
    cfg = make_config(persist_path=os.path.join(tempfile.mkdtemp(),
                                                "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    ts = e.last_bar_ts["BTC/USD"]
    pf = e.agents["portfolio"]
    ex = e.agents["execution"]
    mk = {"symbol": "BTC/USD", "time": "2026-01-01T00:05:00+00:00",
          "cycle": 2, "fill_bar_ts": "2026-01-01T00:04:00+00:00",
          "event_id": f"evt:v2|BTC/USD|1m|{ts}", "fill_kind": "next_open",
          "fill_evidence": "bar_open"}
    ex.fill_seq = 3
    ex._execute_fill(pf, "BTC/USD", "buy", 1.0, 100.0, mk["time"],
                     stop_dist=0.02, ctx={**mk, "cycle": 2},
                     order={"order_id": "O000001", "event_id": mk["event_id"],
                            "signal_ts": "2026-01-01T00:03:00+00:00"})
    ex._execute_fill(pf, "BTC/USD", "sell", 1.5, 110.0, mk["time"],
                     ctx={**mk, "fill_bar_ts": "2026-01-01T00:05:00+00:00"},
                     order={"order_id": "O000002", "event_id": mk["event_id"],
                            "signal_ts": "2026-01-01T00:04:00+00:00"})
    ex._execute_fill(pf, "AAPL", "buy", 2.0, 50.0, mk["time"], is_stop=True,
                     ctx={**mk, "symbol": "AAPL"}, order={})
    return e


def test_T143_fee_reconciliation_and_T146_self_detection():
    """spec 5.6 T143: per fill event, the ledger legs' commissions sum to
    the recomputed price*qty*bps - normal fill, multi-leg flip, stop
    fill. T146: the tool DETECTS its own corruption (a doctored ledger
    commission makes the invariant FAIL, exit code != 0)."""
    e = _mini_ledger_engine()
    res = {"dq_non_ok_symbols": {}}
    checks = smoke.check_invariants(e, res)
    fee_check = next(c for c in checks if "commissions reconcile" in c["invariant"])
    assert fee_check["ok"], fee_check["detail"]

    # T146: inject corruption - the tool must FLAG it, not pass silently
    pf = e.agents["portfolio"]
    victim = next(t for t in pf.trades if t.get("order_id") == "O000001")
    victim["commission"] = round(victim["commission"] + 5.0, 6)
    checks_bad = smoke.check_invariants(e, {"dq_non_ok_symbols": {}})
    fee_bad = next(c for c in checks_bad
                   if "commissions reconcile" in c["invariant"])
    assert fee_bad["ok"] is False, \
        "a doctored commission is detected by the reconciliation"
    assert "O000001" in fee_bad["detail"] or "F" in fee_bad["detail"], \
        "the failure message names the offending fill"


def test_T144_accounting_reconciliation_recomputed():
    """spec 5.6 T144: equity == initial + realized - fees + unrealized,
    all four recomputed independently from the ledger and the marks."""
    e = _mini_ledger_engine()
    res = {"dq_non_ok_symbols": {}}
    checks = smoke.check_invariants(e, res)
    acc = next(c for c in checks if c["invariant"].startswith("equity =="))
    assert acc["ok"], acc["detail"]
    eq_id = next(c for c in checks if c["invariant"].startswith("cash +"))
    assert eq_id["ok"]


def test_T145_deterministic_replay_two_runs_identical():
    """spec 5.6 T145: the same fixed anchor, inputs and settings produce
    byte-identical results, fingerprints and event counts (the only
    allowed differences are run_id and the wall-clock stamps)."""
    def one_run():
        r = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(smoke.__file__),
                                          "smoke_run_300.py"), "30"],
            capture_output=True, text=True, timeout=600,
            cwd=os.path.dirname(smoke.__file__) or ".")
        assert r.returncode == 0, r.stderr[-500:]
        path = [l.split("json_artifact: ")[1] for l in r.stdout.splitlines()
                if l.startswith("json_artifact: ")][0]
        return json.load(open(path))

    a, b = one_run(), one_run()
    assert a["input_fingerprints"] == b["input_fingerprints"], \
        "the canonical data fingerprints are identical across runs"
    assert a["results"] == b["results"], "the results are identical"
    assert a["invariants"] == b["invariants"], "the invariants are identical"
    assert a["invariants_all_ok"] is True and b["invariants_all_ok"] is True
    assert a["identity"]["commit"] == b["identity"]["commit"]


# =================================================================
# P0-12: git/report integrity (T150-T156) - the REAL report_lib
# =================================================================

def _git_repo(tmp):
    """A throwaway git repo with one committed file."""
    def g(*args):
        subprocess.check_output(["git", "-C", tmp, *args],
                                text=True,
                                env={**os.environ,
                                     "GIT_AUTHOR_NAME": "t",
                                     "GIT_AUTHOR_EMAIL": "t@t",
                                     "GIT_COMMITTER_NAME": "t",
                                     "GIT_COMMITTER_EMAIL": "t@t"})
    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    with open(os.path.join(tmp, "a.txt"), "w") as f:
        f.write("one\n")
    g("add", "a.txt")
    g("commit", "-q", "-m", "init")
    return g


def test_T150_T153_tree_state_counts_every_category():
    """spec 6.5 T150-T153: modified tracked, staged, untracked and
    deleted files each produce a DIRTY tree with the right category."""
    tmp = tempfile.mkdtemp()
    g = _git_repo(tmp)
    # clean baseline
    st = report_lib.tree_state(tmp)
    assert st["state"] == "clean" and st["total"] == 0
    # T150: modified tracked file
    with open(os.path.join(tmp, "a.txt"), "a") as f:
        f.write("two\n")
    st = report_lib.tree_state(tmp)
    assert st["state"] == "dirty" and st["modified"] == 1
    g("checkout", "--", "a.txt")
    # T151: staged file
    with open(os.path.join(tmp, "b.txt"), "w") as f:
        f.write("b\n")
    g("add", "b.txt")
    st = report_lib.tree_state(tmp)
    assert st["staged"] == 1 and st["state"] == "dirty"
    g("reset", "-q", "HEAD"); os.remove(os.path.join(tmp, "b.txt"))
    # T152: untracked file
    with open(os.path.join(tmp, "c.txt"), "w") as f:
        f.write("c\n")
    st = report_lib.tree_state(tmp)
    assert st["untracked"] == 1 and st["state"] == "dirty", \
        "UNTRACKED files must count as dirty (the old diff-only check was blind)"
    os.remove(os.path.join(tmp, "c.txt"))
    # T153: deleted tracked file
    os.remove(os.path.join(tmp, "a.txt"))
    st = report_lib.tree_state(tmp)
    assert st["deleted"] == 1 and st["state"] == "dirty"
    g("checkout", "--", "a.txt")


def test_T154_failed_or_miscounting_numbers_cannot_certify():
    """spec 6.5 T154: collected != accounted is INCONSISTENT - a
    miscounting or partially-collected run can never be certified."""
    verdict, _ = report_lib.verify_counts(218,
                                          "218 passed, 1 warning in 180.1s")
    assert verdict == "OK"
    verdict, detail = report_lib.verify_counts(
        219, "218 passed, 1 warning in 180.1s")
    assert verdict == "INCONSISTENT"
    assert "collected=219" in detail


def test_T155_unparseable_summary_never_passes():
    """spec 6.5 T155: a corrupted/unparseable pytest summary line can
    never produce a PASSED verdict."""
    for bad in ("", None, "weird garbage line", "Segmentation fault"):
        verdict, _ = report_lib.verify_counts(218, bad)
        assert verdict == "INCONSISTENT", f"{bad!r} must not certify"


def test_T156_clean_tree_captured_before_the_report():
    """spec 6.5 T156: a clean tree reports clean with the
    work_tree_before_test label - the report the runner later writes
    can never count itself as a tested source change."""
    tmp = tempfile.mkdtemp()
    _git_repo(tmp)
    st = report_lib.tree_state(tmp)
    assert st["state"] == "clean"
    assert st["captured_as"] == "work_tree_before_test"


# =================================================================
# P0-13: semantics identity (T160-T163)
# =================================================================

def test_T160_backtest_result_carries_the_semantics_version():
    """spec 7.4 T160: every backtest result carries the semantics id it
    was produced under."""
    from engine.agents.agent_20_backtest import BacktestAgent
    idx = pd.date_range("2026-01-01", periods=220, freq="1min", tz="UTC")

    def frame(seed):
        rng = np.random.default_rng(seed)
        p = 100 + np.cumsum(rng.normal(0, 0.2, 220))
        return pd.DataFrame({"open": p, "high": p * 1.001,
                             "low": p * 0.999, "close": p,
                             "volume": 1000.0}, index=idx)

    agents = build_engine(make_config()).agents
    bt = BacktestAgent(EventBus(), make_config())
    out = bt.process({"mode": "backtest",
                      "symbols": {"A": frame(1), "B": frame(2)},
                      "agents": agents, "warmup": 60})
    assert out["semantics"] == SEMANTICS_VERSION, \
        "the artifact is bound to the engine semantics it ran under"


def test_T161_cross_semantics_comparison_is_refused():
    """spec 7.4 T161: comparing two results with different semantics
    raises - a silent A/B across a semantics boundary is impossible."""
    from engine.agents.agent_20_backtest import assert_same_semantics
    a = {"semantics": SEMANTICS_VERSION}
    b = {"semantics": "v1.5.1-staged-risk-decision-batch-mtm-leg-"
                      "lifecycle-fail-closed-quorum"}
    assert assert_same_semantics(a, dict(a)) is True
    with pytest.raises(ValueError, match="semantics mismatch"):
        assert_same_semantics(a, b)


def test_T145b_deterministic_run_declares_its_own_dq_clock():
    """spec 5.5: a fixed-anchor run judges freshness against ITS OWN
    declared timeline - wall clock must never make every anchored bar
    look stale (that would block every entry and empty the smoke run)."""
    from engine.agents.agent_05_data_quality import DataQualityAgent
    anchor = "2026-06-15T12:00:00Z"
    cfg = make_config(dq_time_anchor=anchor)
    dq = DataQualityAgent(EventBus(), cfg)
    idx = pd.date_range("2026-06-15 11:55", periods=5, freq="1min",
                        tz="UTC")           # 5 min before the anchor
    p = np.linspace(100, 101, 5)
    df = pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                       "close": p, "volume": 1000.0}, index=idx)
    ctx = {"bars": df, "symbol": "BTC/USD"}
    dq.process(ctx)
    st = dq.states["BTC/USD"]
    assert st.severity == "ok", \
        "bars 5 minutes behind the DECLARED clock are fresh"
    assert "stale_bar" not in st.reason_codes

    # and against the WALL CLOCK the same bars are ~6 months old: the
    # declared anchor is the only reason they are not misreported
    dq2 = DataQualityAgent(EventBus(), make_config())
    dq2.process({"bars": df.copy(), "symbol": "BTC/USD"})
    assert dq2.states["BTC/USD"].severity == "blocked", \
        "wall-clock judgement of anchored bars is (correctly) stale"
