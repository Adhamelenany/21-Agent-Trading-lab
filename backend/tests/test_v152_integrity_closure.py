"""v1.5.2 FINAL INTEGRITY CLOSURE tests (spec FIC-01..FIC-14).

Every test reproduces a defect path documented by the v1.5.2 Final
Integrity Closure spec and asserts the REQUIRED behaviour:

- FIC-01   watermark ordering: LATE/DUPLICATE/REVISION/INVALID
           classification, ledger rotation cannot re-admit old events,
           the watermark never regresses, counters are health facts
- FIC-02   versioned event identity evt:v2|sym|tf|ts: the timeframe is
           mandatory (no silent "1m"), naive/aware normalize to ONE id
- FIC-03   calendar fail-closed: reset-to-unknown, exception -> unknown
           + calendar_assessment_error, non-DatetimeIndex -> unknown,
           missing DQ state in LIVE blocks entries, REDUCE/CLOSE pass
- FIC-04   transaction participants: frames/_last_eq_key/order_seq/
           aggregator/bus-content rollback; deque rotation is repairable;
           subscribe() refused mid-transaction
- FIC-05   commit boundary: post-commit Monitor/Report failures NEVER
           roll back a committed cycle (post_commit_observation_error)
- FIC-06   DataQualityState.from_dict validation: NaN/Inf/bool/negative/
           fractional/non-string-list-item/corrupt-audit all REFUSE
- FIC-07   smoke chronology: arrival order checked (no sorting);
           a planted regression FAILS
- FIC-08   exact canonical fingerprints: NaN sentinel collision fixed,
           recursive config fingerprint is key-order independent
- FIC-09   smoke accounting: mutated commission/fill price FAIL the
           recomputation invariants
- FIC-12   schema 4 -> 5 migration: legacy event ids re-encoded
           explicitly, watermarks seeded, positions preserved
- FIC-14   health exposes the independent facts

Run (from repo root):  python -m pytest backend/tests/test_v152_integrity_closure.py -v
"""
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "scripts")))

from engine.config import EngineConfig, SEMANTICS_VERSION  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.validation import (make_event_id, parse_event_id,  # noqa: E402
                               migrate_legacy_event_id, _canonical_json)
from engine.contracts import DataQualityState  # noqa: E402
import smoke_run_300 as smoke  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


class _CountingOrchestrator:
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


def freeze_feed(engine, sym, ts, bars=None, meta=None):
    """Freeze the data feed on a FIXED bar timestamp FOR ONE SYMBOL only
    (the tests' way of re-presenting / injecting arbitrary events); every
    other symbol keeps its normal feed behaviour."""
    feed = engine.agents["data_feed"]
    real_run = feed.run
    df = bars if bars is not None else feed.sim.get_bars(sym).copy()

    def frozen_run(fctx, _df=df, _ts=ts, _meta=meta or {},
                   _sym=sym, _real=real_run):
        if fctx.get("symbol") != _sym:
            return _real(fctx)
        fctx["bars"] = _df
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": _meta}
    feed.run = frozen_run


def _seed_pending_fill(engine, sym):
    """Seed a pending order on the PREVIOUS bar so the next cycle fills
    it (a guaranteed ledger record for the accounting tests)."""
    ts = engine.last_bar_ts[sym]
    engine.agents["execution"].pending[sym] = {
        "kind": "target", "symbol": sym, "side": "buy", "qty": 0.05,
        "ref_price": 100.0, "stop_dist": 0.02, "signal_ts": ts,
        "event_id": make_event_id(sym, ts, "1m"), "order_id": "O999999"}


# =================================================================
# FIC-01: watermark ordering / event classification
# =================================================================

def test_fic01_late_event_is_refused_and_counted():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    e.run_cycle()
    committed_ts = e.last_bar_ts["BTC/USD"]
    wm_before = dict(e.bar_watermarks)
    guard_before = dict(e.last_bar_ts)
    late_ts = (pd.Timestamp(committed_ts) - pd.Timedelta(seconds=30)).isoformat()
    freeze_feed(e, "BTC/USD", late_ts)
    orch = _CountingOrchestrator(e.agents["orchestrator"])
    e.agents["orchestrator"] = orch
    e.run_cycle()
    e.agents["orchestrator"] = orch.real
    # the late candle never reaches the Orchestrator/Execution path
    btc_calls = [c for c in orch.calls if c["symbol"] == "BTC/USD"]
    assert btc_calls == [], "a LATE event must be refused before analysis"
    btc_wm = f"BTC/USD|1m"
    assert e.bar_watermarks[btc_wm] == wm_before[btc_wm], \
        "watermark untouched by a late event"
    assert e.last_bar_ts["BTC/USD"] == guard_before["BTC/USD"], \
        "guard untouched by a late event"
    assert e.event_counters["late"] == 1


def test_fic01_duplicate_event_produces_no_fill_or_order():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    same_ts = e.last_bar_ts["BTC/USD"]
    freeze_feed(e, "BTC/USD", same_ts)
    btc_fills_before = len([t for t in e.agents["portfolio"].trades
                            if t.get("symbol") == "BTC/USD"])
    e.run_cycle()
    btc_fills_after = len([t for t in e.agents["portfolio"].trades
                           if t.get("symbol") == "BTC/USD"])
    assert btc_fills_after == btc_fills_before, "no new BTC fill/order"
    assert e.event_counters["duplicate"] >= 1


def test_fic01_rotation_cannot_re_admit_old_events():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    e.run_cycle()
    committed_ts = e.last_bar_ts["BTC/USD"]
    committed_eid = make_event_id("BTC/USD", committed_ts, "1m")
    # force the LEDGER ROTATION the spec describes: 2000 newer junk ids
    # evict every real event id out of the bounded ledger
    for i in range(2100):
        e.processed_events[f"junk|{i}"] = "2027-01-01T00:00:00+00:00"
    while len(e.processed_events) > 2000:
        e.processed_events.pop(next(iter(e.processed_events)))
    assert committed_eid not in e.processed_events, "setup: id was rotated out"
    freeze_feed(e, "BTC/USD", committed_ts)
    fills_before_cycle = len([t for t in e.agents["portfolio"].trades
                              if t.get("fill_bar_ts") == committed_ts])
    e.run_cycle()
    fills_after = len([t for t in e.agents["portfolio"].trades
                       if t.get("fill_bar_ts") == committed_ts])
    assert e.event_counters["duplicate"] >= 1
    assert fills_after == fills_before_cycle, \
        "a rotated-out event must never re-enter trading"


def test_fic01_rotation_older_event_is_late_not_new():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    e.run_cycle()
    old_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              - pd.Timedelta(minutes=1)).isoformat()
    for i in range(2100):
        e.processed_events[f"junk|{i}"] = "2027-01-01T00:00:00+00:00"
    while len(e.processed_events) > 2000:
        e.processed_events.pop(next(iter(e.processed_events)))
    freeze_feed(e, "BTC/USD", old_ts)
    e.run_cycle()
    assert e.event_counters["late"] == 1, \
        "an older uncommitted event is LATE (watermark), not NEW"


def test_fic01_unparseable_ts_is_invalid_and_changes_nothing():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    guard_before = e.last_bar_ts["BTC/USD"]
    wm_before = e.bar_watermarks["BTC/USD|1m"]
    freeze_feed(e, "BTC/USD", "this-is-not-a-timestamp")
    e.run_cycle()
    assert e.event_counters["invalid"] >= 1
    assert e.last_bar_ts["BTC/USD"] == guard_before
    assert e.bar_watermarks["BTC/USD|1m"] == wm_before


def test_fic01_revision_is_refused_not_re_decided():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    committed_ts = e.last_bar_ts["BTC/USD"]
    btc_fills_before = len([t for t in e.agents["portfolio"].trades
                            if t.get("symbol") == "BTC/USD"])
    freeze_feed(e, "BTC/USD", committed_ts,
                meta={"finality": {"revision_id": "rev-2"}})
    e.run_cycle()
    assert e.event_counters["revision"] == 1, \
        "a declared revision of a committed candle is classified REVISION"
    btc_fills_after = len([t for t in e.agents["portfolio"].trades
                           if t.get("symbol") == "BTC/USD"])
    assert btc_fills_after == btc_fills_before, \
        "no new fill may be born from a revision"


def test_fic01_watermark_does_not_advance_on_abort_and_survives_restart():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e = build_engine(cfg)
    e.run_cycle()
    wm_after_commit = dict(e.bar_watermarks)
    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("decide", "AAPL"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    e.agents["orchestrator"] = orch.real
    assert e.bar_watermarks == wm_after_commit, \
        "a failed cycle never advances the watermark"
    assert e.event_counters["new"] == 3, "the aborted attempt registered no NEW"
    # restart: the persisted watermark is restored, never lowered
    e.save_state()
    e2 = build_engine(cfg)
    assert e2.bar_watermarks == wm_after_commit


def test_fic01_gap_is_not_out_of_order():
    """A correct sequence WITH a time gap must NOT be flagged as a
    chronology regression (gap != out-of-order)."""
    cfg = make_config()
    e = build_engine(cfg)
    for _ in range(3):
        e.run_cycle()
    res = smoke.collect_results(e)
    inv = smoke.check_invariants(e, res)
    chrono = [c for c in inv if "chronologically monotonic" in c["invariant"]]
    assert chrono and chrono[0]["ok"], "a gapped-but-ordered stream passes"


# =================================================================
# FIC-02: versioned event identity
# =================================================================

def test_fic02_timeframe_is_mandatory_no_default():
    with pytest.raises(TypeError):
        make_event_id("BTC/USD", "2026-01-01T00:00:00Z")
    with pytest.raises(ValueError):
        make_event_id("BTC/USD", "2026-01-01T00:00:00Z", "7z")


@pytest.mark.parametrize("tf", ["1m", "5m", "15m", "60m"])
def test_fic02_each_timeframe_produces_its_own_identity(tf):
    eid = make_event_id("BTC/USD", "2026-01-01T00:00:00Z", tf)
    v, sym, parsed_tf, ts = parse_event_id(eid)
    assert (sym, parsed_tf) == ("BTC/USD", tf)
    assert eid.startswith("evt:v2|")


def test_fic02_same_moment_different_timeframe_different_identity():
    a = make_event_id("BTC/USD", "2026-01-01T00:00:00Z", "1m")
    b = make_event_id("BTC/USD", "2026-01-01T00:00:00Z", "5m")
    assert a != b, "an event of one timeframe must never collide with another"


def test_fic02_naive_and_aware_normalize_to_one_identity():
    naive = make_event_id("X", "2026-01-01T00:00:00", "1m")
    aware = make_event_id("X", "2026-01-01T00:00:00+00:00", "1m")
    assert naive == aware


def test_fic02_engine_uses_the_configured_timeframe():
    cfg = make_config(bar_minutes=5)
    e = build_engine(cfg)
    e.run_cycle()
    eids = list(e.processed_events.keys())
    assert eids and all("|5m|" in eid for eid in eids), \
        f"5m engine stamps 5m identities: {eids[:2]}"


def test_fic02_unparseable_or_foreign_ids_cannot_enter_the_ledger():
    with pytest.raises(ValueError):
        parse_event_id("BTC/USD|1m|2026-01-01T00:00:00+00:00")   # legacy
    with pytest.raises(ValueError):
        parse_event_id("evt:v2|BTC/USD|1m|not-a-date")
    with pytest.raises(ValueError):
        parse_event_id("evt:v2|BTC/USD|2026-01-01T00:00:00+00:00")  # no tf


def test_fic02_legacy_id_migration_is_explicit_and_lossless():
    legacy = "BTC/USD|5m|2026-01-01T00:00:00+00:00"
    migrated = migrate_legacy_event_id(legacy)
    v, sym, tf, ts = parse_event_id(migrated)
    assert (sym, tf) == ("BTC/USD", "5m")
    assert migrated == make_event_id("BTC/USD", ts, "5m")


# =================================================================
# FIC-03: calendar fail-closed DQ -> Risk
# =================================================================

def test_fic03_session_assessment_grades():
    from engine.sessions import session_assessment
    inside = session_assessment("equity",
                                datetime(2026, 3, 10, 15, 0, tzinfo=timezone.utc))
    assert inside["calendar_trust"] == "verified"
    outside = session_assessment("equity",
                                 datetime(2030, 3, 10, 15, 0, tzinfo=timezone.utc))
    assert outside["calendar_trust"] == "partial"
    unknown = session_assessment("mystery_asset")
    assert unknown["calendar_trust"] == "unknown"
    crypto = session_assessment("crypto")
    assert crypto["calendar_trust"] == "not_applicable"


def test_fic03_assessment_exception_yields_unknown_not_stale_verified():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()   # a normal cycle may leave a verified/partial grade
    dq_mod = sys.modules["engine.agents.agent_05_data_quality"]
    real_assessment = dq_mod.session_assessment

    def raiser(*a, **k):
        raise RuntimeError("calendar service down")
    dq_mod.session_assessment = raiser
    try:
        e.run_cycle()
    finally:
        dq_mod.session_assessment = real_assessment
    st = e.agents["data_quality"].state_for("AAPL")
    assert st.calendar_trust == "unknown", \
        "an assessment exception must produce unknown, never stale verified"
    assert "calendar_assessment_error" in st.reason_codes


def test_fic03_non_datetime_live_index_is_unknown():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    df = pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0],
                       "close": [1.0], "volume": [1.0]},
                      index=pd.Index([0], name="i"))
    ctx = {"bars": df, "symbol": "AAPL", "cycle": 1}
    e.agents["data_quality"].process(ctx)
    st = e.agents["data_quality"].state_for("AAPL")
    assert st.calendar_trust == "unknown", \
        "a live non-DatetimeIndex frame cannot prove freshness"


def test_fic03_missing_dq_state_in_live_blocks_entry():
    """FIC-03 5.5.1/5.5.3: no data_quality_state in a LIVE context is
    'unknown', not the permissive not_applicable."""
    from engine.agents.agent_17_risk import RiskManagerAgent
    cfg = make_config()
    e = build_engine(cfg)
    risk = e.agents["risk_manager"]
    bars = e.agents["data_feed"].sim.get_bars("BTC/USD").tail(50)
    ctx = {"agents": e.agents, "symbol": "BTC/USD", "bars": bars,
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "signal_strength": 0.8,
                      "families_agreeing": 3},
           "execution_mode": "live"}
    out = risk.process(ctx)
    assert out["allow_new_entry"] is False
    assert "calendar_unproven" in out["block_reasons"]
    assert out["calendar_trust"] == "unknown"
    assert out["decision_mode"] == "live"


def test_fic03_garbage_trust_value_fails_closed_in_live():
    from engine.agents.agent_17_risk import RiskManagerAgent
    cfg = make_config()
    e = build_engine(cfg)
    risk = e.agents["risk_manager"]
    bars = e.agents["data_feed"].sim.get_bars("BTC/USD").tail(50)
    ctx = {"agents": e.agents, "symbol": "BTC/USD", "bars": bars,
           "features": {"vol20": 0.01},
           "signal": {"direction": "long", "signal_strength": 0.8,
                      "families_agreeing": 3},
           "data_quality_state": {"calendar_trust": "definitely-fine"},
           "execution_mode": "live"}
    out = risk.process(ctx)
    assert out["allow_new_entry"] is False
    assert out["calendar_trust"] == "unknown"


def test_fic03_open_increase_reverse_refused_reduce_close_pass():
    from engine.agents.agent_17_risk import RiskManagerAgent
    cfg = make_config()
    e = build_engine(cfg)
    risk = e.agents["risk_manager"]
    bars = e.agents["data_feed"].sim.get_bars("BTC/USD").tail(50)
    base = {"agents": e.agents, "symbol": "BTC/USD", "bars": bars,
            "features": {"vol20": 0.01},
            "signal": {"direction": "long", "signal_strength": 0.8,
                       "families_agreeing": 3},
            "data_quality_state": {"calendar_trust": "unknown"},
            "execution_mode": "live"}
    out = risk.process(dict(base))
    assert out["action"] in ("OPEN", "INCREASE") and out["order"] is None
    # REDUCE: existing long + weak signal -> smaller target passes
    e.agents["portfolio"].positions["BTC/USD"] = {
        "qty": 1.0, "avg": 100.0, "stop_price": None}
    out = risk.process(dict(base,
                            signal={"direction": "long",
                                    "signal_strength": 0.1,
                                    "families_agreeing": 1}))
    assert out["allow_reduce"] is True
    # CLOSE passes even under the calendar block
    out = risk.process(dict(base, manual_close=True))
    assert out["action"] == "CLOSE" and out["order"] is not None


def test_fic03_crypto_exempt_but_freshness_still_checked():
    """crypto -> not_applicable (documented exemption) while the
    freshness verdict stays a separate DQ finding."""
    from engine.sessions import session_assessment
    ass = session_assessment("crypto")
    assert ass["calendar_trust"] == "not_applicable"
    assert ass["freshness_provable"] is True   # staleness remains a DQ check


# =================================================================
# FIC-04: transaction participants
# =================================================================

def test_fic04_abort_restores_frames_last_eq_key_order_seq_aggregator():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    _seed_pending_fill(e, "BTC/USD")
    pre = e._txn_snapshot()
    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("decide", "AAPL"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    e.agents["orchestrator"] = orch.real
    feed = e.agents["data_feed"]
    pf = e.agents["portfolio"]
    ex = e.agents["execution"]
    agg = e.agents["aggregator"]
    for s, df in pre["feed_frames"].items():
        assert feed.frames[s].equals(df), \
            f"feed frame for {s} must roll back to the pre-cycle content"
    assert pf._last_eq_key == pre["pf_last_eq_key"], \
        "the one-equity-point guard rolls back (an aborted cycle must not " \
        "consume the next cycle's equity point)"
    assert ex.order_seq == pre["ex_order_seq"], "order ids never repeat"
    assert agg.by_symbol == pre["agg_by_symbol"], "aggregator votes roll back"


def test_fic04_bus_rotation_is_repaired_by_content_rollback():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    # fill a topic to maxlen with known junk, then abort a cycle that
    # publishes on top of the FULL deque (the oldest junk is evicted and
    # a length-based rollback could never restore it)
    topic = "agent.data_feed"
    for i in range(e.bus.history[topic].maxlen):
        e.bus.history[topic].append({"junk": i})
    before = list(e.bus.history[topic])
    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("decide", "AAPL"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    e.agents["orchestrator"] = orch.real
    assert list(e.bus.history[topic]) == before, \
        "the FULL pre-transaction content (incl. evicted rows) is restored"


def test_fic04_subscribe_refused_during_transaction():
    cfg = make_config()
    e = build_engine(cfg)
    e.bus.transaction_active = True
    with pytest.raises(RuntimeError):
        e.bus.subscribe("x", lambda p: None)
    e.bus.transaction_active = False
    e.bus.subscribe("x", lambda p: None)   # fine outside a transaction


def test_fic04_aborted_cycle_leaves_no_frames_trace():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    frames_before = {s: df.copy()
                     for s, df in e.agents["data_feed"].frames.items()}
    orch = _CountingOrchestrator(e.agents["orchestrator"],
                                 fail_at=("decide", "EUR/USD"))
    e.agents["orchestrator"] = orch
    with pytest.raises(RuntimeError, match="injected failure"):
        e.run_cycle()
    e.agents["orchestrator"] = orch.real
    feed = e.agents["data_feed"]
    for s, df in frames_before.items():
        assert feed.frames[s].equals(df), \
            "an aborted cycle's candle must never be presented as committed"


# =================================================================
# FIC-05: commit boundary
# =================================================================

def test_fic05_monitor_failure_after_commit_does_not_rollback():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    committed_eids = dict(e.processed_events)
    fills_before = e.agents["execution"].fill_seq
    monitor = e.agents["monitor"]

    def broken_run(ctx):
        raise RuntimeError("monitor exploded after commit")
    e.agents["monitor"].run = broken_run
    try:
        out = e.run_cycle()          # must NOT raise
        assert out is None
    finally:
        e.agents["monitor"] = monitor
    assert e.cycle_transaction_status == "committed"
    assert e.post_commit_errors_total == 1
    assert len(e.processed_events) >= len(committed_eids) + 3, \
        "the committed cycle's events STAY committed (no rollback)"
    assert e.agents["execution"].fill_seq >= fills_before, \
        "the committed cycle's fills are NOT rolled back"


def test_fic05_report_failure_after_commit_leaves_state_committed():
    cfg = make_config()
    e = build_engine(cfg)
    # land exactly on a cycle where the report layer runs (cycle % 10 == 0)
    for _ in range(9):
        e.run_cycle()
    committed = dict(e.processed_events)
    report = e.agents["report"]

    def broken_run(ctx):
        raise RuntimeError("report exploded after commit")
    e.agents["report"].run = broken_run
    try:
        e.run_cycle()                # cycle 10 -> report would run
    finally:
        e.agents["report"] = report
    assert e.cycle_transaction_status == "committed"
    assert e.post_commit_errors_total >= 1
    assert len(e.processed_events) >= len(committed) + 3, \
        "the committed cycle's events are NOT rolled back by a report error"


def test_fic05_transaction_facts_are_recorded():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    assert e.last_transaction_id and e.last_transaction_id.startswith("txn-")
    assert e.last_commit_ts and e.cycle_transaction_status == "committed"
    assert e.cycle_attempts_total == 1 and e.cycle_aborts_total == 0


# =================================================================
# FIC-06: DataQualityState validation
# =================================================================

def _valid_dq_dict():
    d = DataQualityState("X").to_dict()
    d["audit"] = [{"t": 1234.5, "event": "severity_raised"}]
    return d


@pytest.mark.parametrize("bad_age", [float("nan"), float("inf"),
                                     float("-inf"), True, "", "abc", -1.0])
def test_fic06_freshness_age_refuses_garbage(bad_age):
    d = _valid_dq_dict()
    d["freshness_age"] = bad_age
    with pytest.raises(ValueError):
        DataQualityState.from_dict(d)


@pytest.mark.parametrize("bad_cnt", [True, 1.5, -1, "abc", float("nan")])
def test_fic06_counter_refuses_garbage(bad_cnt):
    d = _valid_dq_dict()
    d["consecutive_good_bars"] = bad_cnt
    with pytest.raises(ValueError):
        DataQualityState.from_dict(d)


def test_fic06_non_string_list_items_refuse():
    d = _valid_dq_dict()
    d["reason_codes"] = ["ok", 7]
    with pytest.raises(ValueError):
        DataQualityState.from_dict(d)


def test_fic06_corrupt_audit_refuses_the_whole_record():
    for bad in (["junk"], [{"t": "not-a-number", "event": "x"}],
                [{"t": 1.0, "event": 42}], [{"t": 1.0}]):
        d = _valid_dq_dict()
        d["audit"] = bad
        with pytest.raises(ValueError):
            DataQualityState.from_dict(d)


def test_fic06_unknown_enums_refuse():
    d = _valid_dq_dict()
    d["calendar_trust"] = "absolutely_verified"
    with pytest.raises(ValueError):
        DataQualityState.from_dict(d)
    d = _valid_dq_dict()
    d["session_state"] = "maybe_open"
    with pytest.raises(ValueError):
        DataQualityState.from_dict(d)


def test_fic06_valid_roundtrip_is_exact():
    st = DataQualityState("BTC/USD")
    st.raise_severity("degraded", "volume_missing")
    st.session_state = "open"
    st.calendar_coverage = "full"
    st.calendar_trust = "verified"
    d = st.to_dict()
    st2 = DataQualityState.from_dict(d)
    assert st2.to_dict() == d


def test_fic06_corrupt_dq_record_refuses_the_whole_state_file():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    e1.save_state()
    with open(cfg.persist_path) as f:
        st = json.load(f)
    st["dq_states"]["BTC/USD"]["freshness_age"] = float("nan")
    import math as _m
    with open(cfg.persist_path, "w") as f:
        f.write(json.dumps(st, default=str, allow_nan=True))
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False, \
        "a corrupt DQ record refuses the WHOLE restore (no partial apply)"


# =================================================================
# FIC-07: smoke chronology detects planted regressions
# =================================================================

def _smoke_engine(cycles=3):
    cfg = make_config()
    e = build_engine(cfg)
    for _ in range(cycles):
        e.run_cycle()
    return e


def test_fic07_clean_stream_passes_and_planted_regression_fails():
    e = _smoke_engine()
    res = smoke.collect_results(e)
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    chrono_key = [k for k in inv if "chronologically monotonic" in k][0]
    assert inv[chrono_key]["ok"], "the clean run passes the chronology check"
    # PLANT the corruption the old sorted() check hid: an older event
    # appended at the END of the ledger (arrival order = regression)
    old_iso = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)) \
        .isoformat()
    e.processed_events[make_event_id("BTC/USD", old_iso, "1m")] = old_iso
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    assert inv[chrono_key]["ok"] is False, \
        "a planted chronological regression must FAIL (no sorting to hide it)"


def test_fic07_unparseable_event_id_fails_the_chronology_invariant():
    e = _smoke_engine()
    e.processed_events["garbage-id"] = "x"
    res = smoke.collect_results(e)
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    chrono_key = [k for k in inv if "chronologically monotonic" in k][0]
    assert inv[chrono_key]["ok"] is False


# =================================================================
# FIC-08: canonical fingerprints
# =================================================================

def _sample_df():
    return pd.DataFrame({
        "open": [1.0, 2.5], "high": [1.1, 2.6], "low": [0.9, 2.4],
        "close": [1.05, 2.55], "volume": [10.0, 20.0]},
        index=pd.DatetimeIndex(["2026-01-01T00:00:00Z",
                                "2026-01-01T00:01:00Z"]))


def test_fic08_hash_is_stable_and_any_value_change_changes_it():
    h1 = smoke._sha(_sample_df())
    h2 = smoke._sha(_sample_df())
    assert h1 == h2 and len(h1) == 64
    df2 = _sample_df()
    df2.iloc[0, df2.columns.get_loc("close")] = 1.0500001
    assert smoke._sha(df2) != h1, "a tiny exact change MUST change the hash"


def test_fic08_nan_inf_typed_sentinels_never_collide_with_real_values():
    df_nan = _sample_df()
    df_nan.iloc[0, df_nan.columns.get_loc("volume")] = float("nan")
    df_real = _sample_df()
    df_real.iloc[0, df_real.columns.get_loc("volume")] = 9e99
    df_inf = _sample_df()
    df_inf.iloc[0, df_inf.columns.get_loc("volume")] = float("inf")
    hashes = {smoke._sha(df_nan), smoke._sha(df_real), smoke._sha(df_inf)}
    assert len(hashes) == 3, "NaN / 9e99 / +Inf are three distinct values"


def test_fic08_column_order_and_dtype_change_the_hash():
    df = _sample_df()
    h = smoke._sha(df)
    h_rev = smoke._sha(df[list(reversed(df.columns))])
    assert h != h_rev
    df2 = _sample_df().astype({"volume": "float32"})
    assert smoke._sha(df2) != h


def test_fic08_config_fingerprint_is_key_order_independent():
    cfg = make_config()
    fp = smoke._config_fingerprint(cfg)
    reordered = EngineConfig(**{k: vars(cfg)[k]
                                for k in reversed(list(vars(cfg).keys()))})
    assert smoke._config_fingerprint(reordered) == fp


def test_fic08_canonical_json_is_recursive_and_typed():
    a = {"x": {"b": 1, "a": 2}, "y": [1, 2.5, True]}
    b = {"y": [1, 2.5, True], "x": {"a": 2, "b": 1}}
    assert json.dumps(_canonical_json(a), sort_keys=True) == \
        json.dumps(_canonical_json(b), sort_keys=True)
    assert _canonical_json(1) != _canonical_json("1")


# =================================================================
# FIC-09: smoke accounting recomputation
# =================================================================

def _engine_with_fills(cycles=2):
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    _seed_pending_fill(e, "BTC/USD")
    e.run_cycle()
    return e


def test_fic09_mutated_commission_fails_fee_invariant():
    e = _engine_with_fills()
    trades = e.agents["portfolio"].trades
    assert trades, "setup: at least one ledger record"
    res = smoke.collect_results(e)
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    fee_key = [k for k in inv if "commissions reconcile" in k][0]
    assert inv[fee_key]["ok"], "clean ledger reconciles"
    trades[0]["commission"] = float(trades[0]["commission"]) * 1.1
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    assert inv[fee_key]["ok"] is False, "a mutated commission must FAIL"


def test_fic09_mutated_fill_price_fails_slippage_invariant():
    e = _engine_with_fills()
    trades = e.agents["portfolio"].trades
    res = smoke.collect_results(e)
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    slip_key = [k for k in inv if "recomputes from ref_price" in k][0]
    assert inv[slip_key]["ok"], "clean fill prices recompute"
    t0 = next(t for t in trades if t.get("fill_kind") != "forced_liquidation")
    t0["price"] = float(t0["price"]) + 0.01
    inv = {c["invariant"]: c for c in smoke.check_invariants(e, res)}
    assert inv[slip_key]["ok"] is False, \
        "a mutated fill price must FAIL the recomputation"


def test_fic09_fill_records_carry_the_price_model_inputs():
    e = _engine_with_fills()
    t0 = next(t for t in e.agents["portfolio"].trades
              if t.get("fill_kind") == "next_open")
    for k in ("ref_price", "slippage_bps", "commission_bps",
              "cost_multiplier", "fill_evidence"):
        assert t0.get(k) is not None, f"fill record lacks {k}"
    sign = 1.0 if t0["side"] == "buy" else -1.0
    # v1.6-dev2 (P0-04): the price model now includes the ASSUMED
    # half-spread (spread_bps/2); records predating dev2 carry no field
    # and default to 0 - the recomputation stays valid for both.
    expected = float(t0["ref_price"]) + sign * (
        float(t0["slippage_bps"])
        + float(t0.get("spread_bps") or 0.0) / 2.0) \
        / 1e4 * float(t0["ref_price"])
    # the ledger rounds the fill price to 6 decimals (portfolio contract)
    assert abs(expected - float(t0["price"])) <= abs(t0["ref_price"]) * 1e-8


# =================================================================
# FIC-12: schema/semantics migration
# =================================================================

def test_fic12_schema4_state_migrates_ids_seeds_watermarks_keeps_positions():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    OLD_SEMANTICS = ("v1.5.2-event-clock-fill-provenance-"
                     "calendar-gates-transactional-cycle")
    e1 = build_engine(cfg)
    e1.run_cycle()
    e1.save_state()
    with open(cfg.persist_path) as f:
        st = json.load(f)
    # DOWNGRADE to a schema-4 file: legacy 3-field ids, no watermarks
    st["schema_version"] = 4
    st["semantics_version"] = OLD_SEMANTICS
    st["processed_events"] = {
        eid.replace("evt:v2|", "", 1): tsv
        for eid, tsv in st["processed_events"].items()}
    st.pop("bar_watermarks", None)
    st.pop("order_seq", None)
    st.pop("event_counters", None)
    st["positions"] = {"BTC/USD": {"qty": 0.5, "avg": 64000.0,
                                   "stop_price": None}}
    with open(cfg.persist_path, "w") as f:
        json.dump(st, f)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is True, \
        f"a schema-4 state migrates explicitly: {e2.restore_note}"
    assert e2.restore_note and "evt:v2" in e2.restore_note
    assert all(eid.startswith("evt:v2|")
               for eid in e2.processed_events), "ids re-encoded explicitly"
    assert e2.agents["portfolio"].positions["BTC/USD"]["qty"] == 0.5, \
        "an open position is NEVER dropped by a semantics migration"
    # watermarks seeded from the migrated ledger - the old events cannot
    # re-enter as NEW
    assert e2.bar_watermarks, "watermarks seeded from migrated events"
    last_legacy_ts = sorted(eid.rsplit("|", 1)[1]
                            for eid in e2.processed_events)[-1]
    key = [k for k in e2.bar_watermarks if k.startswith("BTC/USD|")][0]
    assert e2.bar_watermarks[key] >= last_legacy_ts


def test_fic12_unknown_semantics_enters_safe_mode():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    e1.save_state()
    with open(cfg.persist_path) as f:
        st = json.load(f)
    st["semantics_version"] = "v9.9.9-unknown-engine"
    with open(cfg.persist_path, "w") as f:
        json.dump(st, f)
    e2 = build_engine(cfg)
    assert e2.state_restored_ok is False
    assert "SAFE mode" in e2.restore_note


def test_fic12_sequence_counters_never_regress():
    tmp = tempfile.mkdtemp()
    cfg = make_config(persist_path=os.path.join(tmp, "state.json"))
    e1 = build_engine(cfg)
    e1.run_cycle()
    _seed_pending_fill(e1, "BTC/USD")
    e1.run_cycle()                      # produces a REAL fill
    e1.save_state()
    with open(cfg.persist_path) as f:
        st = json.load(f)
    assert st["fill_seq"] > 1, "setup: the ledger carries real fills"
    st["fill_seq"] = 0                  # far below the ledger's fill ids
    st["trade_seq"] = 0
    with open(cfg.persist_path, "w") as f:
        json.dump(st, f)
    e2 = build_engine(cfg)              # regression REFUSES the restore
    assert e2.state_restored_ok is False, \
        "fill/trade counters must never regress (fill ids never reused)"
    assert "SAFE mode" in e2.restore_note


# =================================================================
# FIC-14: health facts
# =================================================================

def test_fic14_health_exposes_the_independent_facts():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    checks = e.health_status()["checks"]
    for key in ("cycle_transaction_status", "late_events_total",
                "duplicate_events_total", "invalid_events_total",
                "revision_events_total", "cycle_attempts_total",
                "committed_cycle_count", "last_transaction_id",
                "last_commit_ts", "feed_source", "last_final_ts",
                "calendar_unproven", "durable_commit_pending" if
                e.durable_commit_pending else "cycle_transaction_status"):
        assert key in checks, f"health lacks the fact {key}"


def test_fic14_snapshot_marks_attempt_telemetry_and_transaction():
    cfg = make_config()
    e = build_engine(cfg)
    e.run_cycle()
    snap = e.snapshot()
    assert all(a.get("telemetry_kind") == "attempt"
               for a in snap["agents"]), \
        "agent telemetry is explicitly ATTEMPT telemetry (FIC-13)"
    assert snap["transaction"]["status"] == "committed"
    assert "bar_watermarks" in snap["candle_guard"]
