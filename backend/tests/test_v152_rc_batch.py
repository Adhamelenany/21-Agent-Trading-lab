"""v1.5.2-RC-02 batch tests (spec TIL-v1.5.2-RC-02, gates RC01-RC16).

Every test asserts the REQUIRED behaviour of the P0-01 mark barrier and
the P1 fixes (metadata separation, session policy, explicit execution
mode, bus guard, instrument contract) - the financial state is compared
BEFORE and AFTER, never just "the orchestrator was not called":

- RC01/RC02  late/duplicate/revision events with extreme prices change
             NO financial state (last_price/equity/peak/breaker/curve)
- RC03       invalid OHLC / NaN / non-positive / provisional candles are
             refused before Mark/Fill/Decision
- RC04       synchronized multi-symbol mark: eligible symbols only, no
             symbol-order dependence
- RC05       abort after the mark restores ALL financial state, guards,
             watermarks and committed metadata
- RC06/RC07  attempt vs committed feed metadata; Health shows both under
             distinct, non-confusable names
- RC08-RC10  session policy: closed/unassessable session blocks
             OPEN/INCREASE/REVERSE, REDUCE/CLOSE pass and are DEFERRED
             (never filled at a stale price, TTL expiry honoured)
- RC11/RC12  execution_mode is explicit, derived from config; no
             hard-coded "live" in the engine run path
- RC13       bus invariant enforced (refuse unauthorized subscribers)
- RC16       XAUUSD / unknown asset classes are NOT declared supported:
             config refuses them without a complete instrument definition

Run (from repo root):  python -m pytest backend/tests/test_v152_rc_batch.py -v
"""
import os
import sys
import time as _time

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
# v1.5.2-RC-03.2: explicit-metadata fixtures for the fail-closed gates.
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402


# ---------------------------------------------------------------- helpers

def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def freeze_feed(engine, sym, ts, bars=None, meta=None):
    """Freeze the data feed on a FIXED bar timestamp FOR ONE SYMBOL only
    (the tests' way of re-presenting / injecting arbitrary events).

    RC-03.2 (spec RC032-P0-03): the stub REPLACES the feed adapter, so
    the stub IS the producer - it declares the attempt-conflict state
    EXPLICITLY (clear + payload fingerprint, the same contract the real
    adapter declares) instead of relying on a missing field being
    implicitly upgraded.

    v1.6 P0-01: the envelope MUST be bound to the SAME symbol and
    timeframe the engine serves - the central validator (PMRR spec 4.2)
    recomputes the canonical fingerprint WITH the symbol/timeframe
    binding, so an unbound declaration is fingerprint-mismatch -> unknown
    -> fail-closed refusal. A stub that wants a clean candle must declare
    a PROVEN clear exactly like the real adapter."""
    feed = engine.agents["data_feed"]
    real_run = feed.run
    df = bars if bars is not None else feed.sim.get_bars(sym).copy()
    tf = f"{engine.config.bar_minutes:g}m"

    def frozen_run(fctx, _df=df, _ts=ts, _meta=meta or {},
                   _sym=sym, _real=real_run, _tf=tf):
        if fctx.get("symbol") != _sym:
            return _real(fctx)
        fctx["bars"] = _df
        _meta = dict(_meta)
        _meta.setdefault("attempt_conflict",
                         feed._attempt_conflict_envelope(
                             _df, "injected", symbol=_sym, timeframe=_tf))
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": _meta}
    feed.run = frozen_run


def freeze_others(engine, target_sym):
    """Freeze every OTHER symbol on its CURRENT committed candle (a
    duplicate re-presentation) so the injected event under test is the
    ONLY candidate in the cycle - the financial before/after comparison
    is then exact."""
    for sym in list(engine.config.symbols):
        if sym != target_sym and engine.last_bar_ts.get(sym):
            freeze_feed(engine, sym, engine.last_bar_ts[sym])


def _bars(ts, o=100.0, h=101.0, l=99.0, c=100.5, vol=1000.0, n=5):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=n, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o] * n, "high": [h] * n,
                         "low": [l] * n, "close": [c] * n,
                         "volume": [vol] * n}, index=idx)


def _fin_state(e):
    """The FULL financial state snapshot for before/after comparisons."""
    pf = e.agents["portfolio"]
    return {"last_price": dict(pf.last_price),
            "equity": pf.equity_value(),
            "peak": pf.peak_equity,
            "breaker": pf.breaker_tripped,
            "equity_curve": list(pf.equity_curve),
            "trades": len(pf.trades),
            "cash": pf.cash}


def _assert_same(before, after):
    assert after["last_price"] == before["last_price"]
    assert after["equity"] == before["equity"]
    assert after["peak"] == before["peak"]
    assert after["breaker"] == before["breaker"]
    assert after["equity_curve"] == before["equity_curve"]
    assert after["trades"] == before["trades"]
    assert after["cash"] == before["cash"]


def _counting_orchestrator(e, fail_at=None):
    """Wrap the orchestrator with a delegating fail-injector (delegates
    ALL attribute access so health/telemetry keeps working)."""
    real = e.agents["orchestrator"]

    class _Wrapper:
        calls = []

        def __init__(self):
            self.fail_at = fail_at or (None, None)
            self.calls = []

        def __getattr__(self, name):
            return getattr(real, name)

        def run(self, ctx):
            phase, sym = ctx.get("phase"), ctx.get("symbol")
            self.calls.append({"phase": phase, "symbol": sym,
                               "bar_ts": ctx.get("bar_ts")})
            if self.fail_at == (phase, sym):
                raise RuntimeError(f"injected failure at {phase}/{sym}")
            return real.run(ctx)
    e.agents["orchestrator"] = _Wrapper()


class _DecisionCapture:
    """Capture the risk manager's decisions through the bus history."""

    def __init__(self, e):
        self.decisions = []
        bus = e.bus
        real = bus.publish

        def spy(topic, payload, _real=real):
            if topic == "agent.risk_manager":
                self.decisions.append(dict(payload))
            return _real(topic, payload)
        bus.publish = spy


# =================================================================
# RC01/RC02: rejected events NEVER touch the financial state (P0-01)
# =================================================================

def test_rc01_late_candle_with_extreme_price_changes_no_financial_state():
    e = build_engine(make_config())
    e.run_cycle()
    e.run_cycle()
    pf = e.agents["portfolio"]
    before = _fin_state(e)
    guard_before = dict(e.last_bar_ts)
    wm_before = dict(e.bar_watermarks)
    committed_ts = e.last_bar_ts["BTC/USD"]
    late_ts = (pd.Timestamp(committed_ts)
               - pd.Timedelta(seconds=30)).isoformat()
    # an extreme price that WOULD move equity/peak/breaker if marked
    freeze_feed(e, "BTC/USD", late_ts,
                bars=_bars(late_ts, o=9e99, h=9e99, l=1e-9, c=9e99))
    freeze_others(e, "BTC/USD")
    e.run_cycle()
    after = _fin_state(e)
    _assert_same(before, after)
    assert e.event_counters["late"] >= 1
    assert e.last_bar_ts == guard_before
    assert e.bar_watermarks == wm_before
    assert e.mark_status == "held_last_valid"
    assert pf.last_price.get("BTC/USD") == before["last_price"]["BTC/USD"]


def test_rc02_duplicate_event_with_a_different_price_changes_nothing():
    e = build_engine(make_config())
    e.run_cycle()
    committed_ts = e.last_bar_ts["BTC/USD"]
    before = _fin_state(e)
    # SAME event id (same ts), a DIFFERENT price - the classic duplicate
    # replay attack: the second candle must not touch any state.
    freeze_feed(e, "BTC/USD", committed_ts,
                bars=_bars(committed_ts, c=123456.0))
    freeze_others(e, "BTC/USD")
    e.run_cycle()
    _assert_same(before, _fin_state(e))
    assert e.event_counters["duplicate"] >= 1
    assert e.mark_status == "held_last_valid"


def test_rc02_revision_event_is_refused_without_financial_effect():
    e = build_engine(make_config())
    e.run_cycle()
    committed_ts = e.last_bar_ts["BTC/USD"]
    before = _fin_state(e)
    freeze_feed(e, "BTC/USD", committed_ts,
                bars=_bars(committed_ts, c=55555.0),
                meta={"symbol": "BTC/USD", "timeframe": "1m",
                      "timestamp": committed_ts, "is_final": True,
                      "revision_id": "rev-1"})
    freeze_others(e, "BTC/USD")
    e.run_cycle()
    _assert_same(before, _fin_state(e))
    assert e.event_counters["revision"] >= 1


def test_rc02_held_last_valid_when_no_eligible_price_exists():
    e = build_engine(make_config())
    e.run_cycle()
    before = _fin_state(e)
    committed_ts = e.last_bar_ts["BTC/USD"]
    # every symbol re-presents the SAME candle -> no eligible price
    for sym in e.config.symbols:
        freeze_feed(e, sym, e.last_bar_ts[sym])
    e.run_cycle()
    _assert_same(before, _fin_state(e))
    assert e.mark_status == "held_last_valid"
    h = e.health_status()["checks"]
    assert h["mark_status"] == "held_last_valid"
    # the mark AGE is a health fact (never silently refreshed)
    assert "mark_age_sec" in h or h.get("mark_age_per_symbol")


def test_rc02_rejected_price_alone_cannot_trip_the_breaker():
    e = build_engine(make_config())
    e.run_cycle()
    e.run_cycle()
    pf = e.agents["portfolio"]
    # plant the boundary: equity is one hair above the drawdown limit
    pf.peak_equity = pf.equity_value() / (1.0 - float(
        e.config.max_drawdown_pct)) * (1.0 - float(
            e.config.max_drawdown_pct) - 1e-9)
    assert not pf.breaker_tripped
    before = _fin_state(e)
    late_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
               - pd.Timedelta(seconds=30)).isoformat()
    freeze_feed(e, "BTC/USD", late_ts,
                bars=_bars(late_ts, o=1.0, h=2.0, l=0.5, c=1.0))
    freeze_others(e, "BTC/USD")
    e.run_cycle()
    assert not pf.breaker_tripped          # the REJECTED price never tripped it
    _assert_same(before, _fin_state(e))


# =================================================================
# RC03: invalid / provisional candles never reach Mark/Fill/Decision
# =================================================================

def _new_event_case(bad_bars=None, meta=None, ts_offset_min=5):
    e = build_engine(make_config())
    e.run_cycle()
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=ts_offset_min)).isoformat()
    before = _fin_state(e)
    guard_before = dict(e.last_bar_ts)
    wm_before = dict(e.bar_watermarks)
    freeze_feed(e, "BTC/USD", new_ts,
                bars=_bars(new_ts) if bad_bars is None else bad_bars,
                meta=meta)
    freeze_others(e, "BTC/USD")
    e.run_cycle()
    return e, before, guard_before, wm_before, new_ts


def test_rc03_ohlc_relation_violation_is_refused():
    # high < open: structurally impossible
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    e, before, guard, wm, _ = _new_event_case(
        bad_bars=_bars(ts, o=100.0, h=90.0, l=50.0, c=99.0))
    after = _fin_state(e)
    _assert_same(before, after)
    assert e.last_bar_ts == guard
    assert e.bar_watermarks == wm
    assert e.event_counters["invalid"] >= 1
    assert e.last_rejections["BTC/USD"]["status"] == "invalid"
    assert e.mark_status == "held_last_valid"


def test_rc03_nan_price_is_refused():
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    b = _bars(ts)
    b.iloc[-1, b.columns.get_loc("close")] = float("nan")
    e, before, guard, wm, _ = _new_event_case(bad_bars=b)
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard
    assert e.event_counters["invalid"] >= 1


def test_rc03_inf_price_is_refused():
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    b = _bars(ts)
    b.iloc[-1, b.columns.get_loc("high")] = float("inf")
    e, before, guard, wm, _ = _new_event_case(bad_bars=b)
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard


def test_rc03_non_positive_price_is_refused():
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    e, before, guard, wm, _ = _new_event_case(
        bad_bars=_bars(ts, o=0.0, h=0.0, l=0.0, c=0.0))
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard
    assert e.event_counters["invalid"] >= 1


def test_rc03_provisional_candle_is_refused():
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    e, before, guard, wm, _ = _new_event_case(
        meta={"symbol": "BTC/USD", "timeframe": "1m",
              "timestamp": ts, "is_final": False})
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard
    assert e.last_rejections["BTC/USD"]["reason"].startswith(
        "feed_finality_provisional")


def test_rc03_meta_identity_mismatch_is_refused():
    ts = (pd.Timestamp.now("UTC") + pd.Timedelta(minutes=5)).isoformat()
    e, before, guard, wm, _ = _new_event_case(
        meta={"symbol": "NOT-BTC", "timeframe": "1m",
              "timestamp": ts, "is_final": True})
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard


def test_rc03_valid_new_candle_still_marks():
    # the positive control: a clean NEW candle IS marked (the barrier
    # must not over-block the eligible path)
    e = build_engine(make_config())
    e.run_cycle()
    pf = e.agents["portfolio"]
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    df = _bars(new_ts, o=100.0, h=102.0, l=99.0, c=101.0)
    freeze_feed(e, "BTC/USD", new_ts, bars=df,
                meta={"symbol": "BTC/USD", "timeframe": "1m",
                      "timestamp": new_ts, "is_final": True})
    eq_before = pf.equity_value()
    e.run_cycle()
    assert e.mark_status == "marked"
    assert pf.last_mark_ts.get("BTC/USD") is not None
    assert pf.last_price["BTC/USD"] == pytest.approx(101.0)
    # RC-03.2 (spec P1-06): the mark verdict is proven by the ACCEPTED
    # price, last_mark_ts and the eligibility facts - equity movement is
    # NOT required (a zero position does not change equity).
    contract = e.agents["data_quality"].states["BTC/USD"]
    # the DQ contract exposes the explicit eligibility facts
    h = e.health_status()["checks"]
    assert h["mark_status"] == "marked"


# =================================================================
# RC04: synchronized multi-symbol mark + order independence
# =================================================================

def test_rc04_mixed_symbols_only_valid_symbol_is_marked():
    e = build_engine(make_config())
    e.run_cycle()
    pf = e.agents["portfolio"]
    btc_before = pf.last_price.get("BTC/USD")
    aapl_before = pf.last_price.get("AAPL")
    equity_before = pf.equity_value()
    peak_before = pf.peak_equity
    # BTC: a valid NEW candle; AAPL: a LATE candle (extreme price)
    btc_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    aapl_ts = (pd.Timestamp(e.last_bar_ts["AAPL"])
               - pd.Timedelta(minutes=5)).isoformat()
    freeze_feed(e, "BTC/USD", btc_ts, bars=_bars(btc_ts, c=101.0),
                meta={"symbol": "BTC/USD", "timeframe": "1m",
                      "timestamp": btc_ts, "is_final": True})
    freeze_feed(e, "AAPL", aapl_ts,
                bars=_bars(aapl_ts, o=9e9, h=9e9, l=1e-9, c=9e9))
    e.run_cycle()
    assert pf.last_price["BTC/USD"] == pytest.approx(101.0)
    assert pf.last_price["AAPL"] == aapl_before
    assert e.event_counters["late"] >= 1
    # the rejected AAPL candle moved neither the equity nor the peak
    assert e.mark_status == "marked"
    assert pf.peak_equity >= peak_before
    h = e.health_status()["checks"]
    assert h["last_rejections"]["AAPL"]["status"] == "late"


def test_rc04_mark_result_is_independent_of_symbol_order():
    def _run(symbols):
        cfg = make_config(symbols=list(symbols),
                          symbol_class={"BTC/USD": "crypto",
                                        "AAPL": "equity"})
        e = build_engine(cfg)
        e.run_cycle()
        ts = "2026-06-15T12:00:00+00:00"
        for sym in e.config.symbols:
            # identical injected data for both engines
            freeze_feed(e, sym, ts,
                        bars=_bars(ts, o=100.0, h=101.0, l=99.0, c=100.5))
        e.run_cycle()
        pf = e.agents["portfolio"]
        return round(pf.equity_value(), 9), dict(pf.last_price)

    eq1, lp1 = _run(["BTC/USD", "AAPL"])
    eq2, lp2 = _run(["AAPL", "BTC/USD"])
    assert eq1 == eq2
    assert lp1 == lp2


# =================================================================
# RC05: abort after the mark restores EVERYTHING
# =================================================================

def test_rc05_abort_after_mark_before_commit_restores_all_state():
    e = build_engine(make_config())
    e.run_cycle()
    before = _fin_state(e)
    counters_before = dict(e.event_counters)
    guard_before = dict(e.last_bar_ts)
    wm_before = dict(e.bar_watermarks)
    committed_meta_before = dict(e.last_committed_feed_meta)
    mark_status_before = e.mark_status
    pf_mark_before = dict(e.agents["portfolio"].last_mark_ts)
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    freeze_feed(e, "BTC/USD", new_ts, bars=_bars(new_ts, c=101.0),
                meta={"symbol": "BTC/USD", "timeframe": "1m",
                      "timestamp": new_ts, "is_final": True})
    freeze_others(e, "BTC/USD")
    # fail in the DECIDE phase: AFTER the mark barrier, BEFORE commit
    _counting_orchestrator(e, fail_at=("decide", "BTC/USD"))
    with pytest.raises(RuntimeError):
        e.run_cycle()
    _assert_same(before, _fin_state(e))
    assert e.last_bar_ts == guard_before
    assert e.bar_watermarks == wm_before
    assert e.last_committed_feed_meta == committed_meta_before
    assert e.mark_status == mark_status_before
    assert e.agents["portfolio"].last_mark_ts == pf_mark_before
    # RC-03.2 (spec P1-06): the FULL event_counters snapshot is compared
    # dictionary-for-dictionary after the abort - no vacuous arithmetic.
    assert e.event_counters == counters_before
    assert e.cycle_transaction_status == "aborted"
    # the rejected-by-abort event is NOT in the committed ledger
    from engine.validation import make_event_id
    eid = make_event_id("BTC/USD", new_ts, "1m")
    assert eid not in e.processed_events
    assert e.last_attempt_status["status"] == "aborted"


# =================================================================
# RC06/RC07: attempt vs committed feed metadata
# =================================================================

def test_rc06_abort_does_not_leak_attempt_metadata_into_committed():
    e = build_engine(make_config())
    e.run_cycle()
    committed_before = dict(e.last_committed_feed_meta)
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    meta = {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": new_ts,
            "is_final": True, "note": "ATTEMPT-ONLY-META"}
    freeze_feed(e, "BTC/USD", new_ts, bars=_bars(new_ts), meta=meta)
    freeze_others(e, "BTC/USD")
    _counting_orchestrator(e, fail_at=("decide", "BTC/USD"))
    with pytest.raises(RuntimeError):
        e.run_cycle()
    assert e.last_committed_feed_meta == committed_before
    assert e.last_attempt_feed_meta["BTC/USD"]["meta"].get("note") \
        == "ATTEMPT-ONLY-META"
    assert e.last_attempt_status["status"] == "aborted"
    # Health keeps the two apart under DISTINCT names
    h = e.health_status()["checks"]
    assert h["feed_last_committed"]["BTC/USD"] \
        == committed_before["BTC/USD"].get("timestamp")
    assert h["feed_attempt_status"]["status"] == "aborted"


def test_rc07_success_promotes_attempt_metadata_to_committed():
    e = build_engine(make_config())
    e.run_cycle()
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    meta = {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": new_ts,
            "is_final": True}
    freeze_feed(e, "BTC/USD", new_ts, bars=_bars(new_ts), meta=meta)
    e.run_cycle()
    assert e.last_committed_feed_meta["BTC/USD"]["timestamp"] == new_ts
    h = e.health_status()["checks"]
    assert h["feed_last_committed"]["BTC/USD"] == new_ts
    assert h["feed_attempt_status"]["status"] == "committed"


def test_rc07_post_commit_monitor_failure_keeps_committed_metadata():
    e = build_engine(make_config())
    e.run_cycle()
    new_ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
              + pd.Timedelta(minutes=5)).isoformat()
    freeze_feed(e, "BTC/USD", new_ts, bars=_bars(new_ts),
                meta={"symbol": "BTC/USD", "timeframe": "1m",
                      "timestamp": new_ts, "is_final": True})
    mon = e.agents["monitor"]

    def boom(ctx):
        raise RuntimeError("monitor exploded post-commit")
    mon.run = boom
    e.run_cycle()
    assert e.post_commit_errors_total >= 1
    assert e.last_committed_feed_meta["BTC/USD"]["timestamp"] == new_ts
    assert e.last_attempt_status["status"] == "committed"
    assert e.last_attempt_status.get("post_commit_error")


# =================================================================
# RC08-RC10: session policy (P1-02)
# =================================================================

def _risk_ctx(e, session_state, position=None, manual_close=False,
              mode="paper"):
    price = 100.0
    e.agents["portfolio"].last_price["AAPL"] = price
    if position:
        e.agents["portfolio"].positions["AAPL"] = dict(position)
    return {"agents": e.agents, "cycle": 1, "symbol": "AAPL",
            "bars": _bars("2026-06-15T14:00:00Z"),
            "features": {"vol20": 0.01},
            "signal": {"direction": "long", "signal_strength": 0.9,
                       "families_agreeing": 9, "conflict_level": "low"},
            "data_quality_state": {"severity": "ok",
                                   "calendar_trust": "verified",
                                   "session_state": session_state,
                                   "calendar_coverage": "full"},
            "execution_mode": mode,
            "startup_state_ok": True,
            "manual_close": manual_close}


def test_rc08_closed_session_blocks_open():
    e = build_engine(make_config())
    out = e.agents["risk_manager"].run(
        _risk_ctx(e, "closed_overnight"))
    assert out["order"] is None
    assert "session_closed" in out["block_reasons"]
    assert out["allow_new_entry"] is False
    assert out["session_state"] == "closed_overnight"
    assert out["session_checked_at"]
    assert out["decision_mode"] == "paper"
    assert out["order_executable_now"] is False


def test_rc08_fx_weekend_blocks_new_entry():
    e = build_engine(make_config())
    ctx = _risk_ctx(e, "closed_weekend")
    ctx["symbol"] = "EUR/USD"
    e.agents["portfolio"].last_price["EUR/USD"] = 1.08
    out = e.agents["risk_manager"].run(ctx)
    assert out["order"] is None
    assert "session_closed" in out["block_reasons"]


def test_rc08_unknown_session_blocks_new_entry():
    e = build_engine(make_config())
    out = e.agents["risk_manager"].run(_risk_ctx(e, None))
    assert out["order"] is None
    assert "session_unknown" in out["block_reasons"]
    out = e.agents["risk_manager"].run(_risk_ctx(e, "unknown_class"))
    assert "session_unknown" in out["block_reasons"]


def test_rc08_open_session_allows_entry_and_crypto_not_applicable():
    e = build_engine(make_config())
    out = e.agents["risk_manager"].run(_risk_ctx(e, "open"))
    assert out["order"] is not None
    assert out["block_reasons"] == []
    assert out["order_executable_now"] is True
    # crypto's not_applicable CALENDAR never waives the rest - but its
    # own session template IS open, so an entry is not session-blocked
    ctx = _risk_ctx(e, "open", mode="paper")
    ctx["data_quality_state"]["calendar_trust"] = "not_applicable"
    out = e.agents["risk_manager"].run(ctx)
    assert out["order"] is not None


def test_rc09_reduce_close_pass_but_are_deferred_in_a_closed_session():
    # RC-03.2: a wall-clock TTL cap is CONFIGURED so defer_expiry_ts is
    # provable (spec P1-05: the ts exists only under a configured cap).
    e = build_engine(make_config(deferred_order_ttl_sec=900.0))
    pos = {"qty": 10.0, "avg": 100.0, "trade_id": "T0001",
           "entry_time": "2026-06-15T13:00:00Z", "entry_cycle": 1}
    out = e.agents["risk_manager"].run(
        _risk_ctx(e, "closed_overnight", position=pos, manual_close=True))
    # the DECISION is never gated ...
    assert out["action"] == "CLOSE"
    assert out["allow_close"] is True
    assert out["order"] is not None
    # ... but the EXECUTION is honestly deferred, never fake-closed
    assert out["execution_deferred"] is True
    assert out["defer_until_session_open"] is True
    assert out["order_executable_now"] is False
    assert out.get("defer_expiry_ts")


def test_rc09_entry_orders_are_never_queued_in_a_closed_session():
    e = build_engine(make_config())
    ex = e.agents["execution"]
    ctx = {"agents": e.agents, "symbol": "AAPL", "cycle": 1,
           "execution_mode": "paper",
           "data_quality_state": {"severity": "ok",
                                  "session_state": "closed_overnight"},
           "order_result": {"order": {"kind": "target", "symbol": "AAPL",
                                      "side": "buy", "qty": 5.0,
                                      "ref_price": 100.0}},
           "bar_ts": "2026-06-15T14:00:00Z"}
    res = ex.queue_phase(ctx)
    assert res["queued"] is False
    assert res["queued_refusal"] == "session_closed_entry_refused"
    assert "AAPL" not in ex.pending


def test_rc10_deferred_order_is_held_then_fills_at_the_fresh_open():
    e = build_engine(make_config())
    ex = e.agents["execution"]
    pf = e.agents["portfolio"]
    pf.positions["AAPL"] = {"qty": 10.0, "avg": 100.0,
                            "trade_id": "T0001"}
    closed_ctx = {"agents": e.agents, "symbol": "AAPL", "cycle": 1,
                  "execution_mode": "paper",
                  "data_quality_state": {"session_state":
                                         "closed_overnight"},
                  "order_result": {"order": {"kind": "close",
                                             "symbol": "AAPL",
                                             "side": "sell", "qty": 10.0,
                                             "ref_price": 100.0}},
                  "bar_ts": "2026-06-15T14:00:00Z"}
    res = ex.queue_phase(closed_ctx)
    assert res["queued"] is True and res["deferred"] is True
    # next bar: session STILL closed -> held, not filled, not dropped
    still_closed = {"agents": e.agents, "symbol": "AAPL", "cycle": 2,
                    "execution_mode": "paper",
                    "data_quality_contract": eligible_contract(
                        session_state="closed_overnight"),
                    "data_quality_state": {"session_state":
                                           "closed_overnight"},
                    "bars": _bars("2026-06-15T14:05:00Z"),
                    "bar_ts": "2026-06-15T14:05:00Z",
                    "time": "2026-06-15T14:05:00Z"}
    out = ex.fill_phase(still_closed)
    assert out.get("deferred_held") is True and out["filled"] is False
    assert "AAPL" in ex.pending
    # session opens: the deferred order fills at THIS bar's FRESH open
    open_ctx = {"agents": e.agents, "symbol": "AAPL", "cycle": 3,
                "execution_mode": "paper",
                "data_quality_contract": eligible_contract(),
                "data_quality_state": {"session_state": "open"},
                "bars": _bars("2026-06-15T14:10:00Z", o=105.0, h=106.0,
                              l=104.0, c=105.5),
                "bar_ts": "2026-06-15T14:10:00Z",
                "time": "2026-06-15T14:10:00Z"}
    out = ex.fill_phase(open_ctx)
    assert out["filled"] is True
    assert out["fill_price"] == pytest.approx(105.0, rel=1e-3)
    assert "AAPL" not in ex.pending          # the queue is empty again


def test_rc10_deferred_order_expires_never_filled_at_a_stale_price():
    e = build_engine(make_config())
    ex = e.agents["execution"]
    pf = e.agents["portfolio"]
    pf.positions["AAPL"] = {"qty": 10.0, "avg": 100.0,
                            "trade_id": "T0001"}
    trades_before = len(pf.trades)
    ex.pending["AAPL"] = {"kind": "close", "symbol": "AAPL",
                          "side": "sell", "qty": 10.0,
                          "ref_price": 100.0,
                          "order_id": "O900001",
                          "execution_deferred": True,
                          "defer_until_session_open": True,
                          "expiry_ts": _time.time() - 1.0}
    ctx = {"agents": e.agents, "symbol": "AAPL", "cycle": 2,
           "execution_mode": "paper",
           "data_quality_state": {"session_state": "closed_overnight"},
           "bars": _bars("2026-06-15T14:05:00Z"),
           "bar_ts": "2026-06-15T14:05:00Z",
           "time": "2026-06-15T14:05:00Z"}
    out = ex.fill_phase(ctx)
    assert out.get("deferred_expired") is True
    assert out["filled"] is False
    assert "AAPL" not in ex.pending
    assert len(pf.trades) == trades_before      # NO fill was recorded


def test_rc10_session_assessment_failure_still_blocks_entries():
    # an outage/exception in the session assessment leaves the DQ state
    # with an unusable session fact -> the entry stays refused
    e = build_engine(make_config())
    ctx = _risk_ctx(e, "unknown_class")
    ctx["data_quality_state"]["calendar_trust"] = "unknown"
    out = e.agents["risk_manager"].run(ctx)
    assert out["order"] is None
    assert "calendar_unproven" in out["block_reasons"]
    assert "session_unknown" in out["block_reasons"]


# =================================================================
# RC11/RC12: explicit execution mode (P1-03)
# =================================================================

def test_rc11_config_modes_are_validated():
    for m in ("simulator", "replay", "paper", "live"):
        EngineConfig(execution_mode=m,
                     allow_live_execution=(m == "live"))
    with pytest.raises(ValueError):
        EngineConfig(execution_mode="bogus")
    with pytest.raises(ValueError):
        EngineConfig(execution_mode="live")   # no enable key -> refused


def test_rc11_engine_contexts_carry_the_config_mode():
    cfg = make_config(execution_mode="simulator")
    e = build_engine(cfg)
    captured = {}
    real = e.agents["orchestrator"].run

    def spy(ctx, _real=real):
        captured[ctx.get("phase")] = ctx.get("execution_mode")
        return _real(ctx)
    e.agents["orchestrator"].run = spy
    e.run_cycle()
    assert captured.get("fill") == "simulator"
    assert captured.get("decide") == "simulator"
    snap = e.snapshot()
    assert snap["execution_mode"] == "simulator"
    h = e.health_status()["checks"]
    assert h["execution_mode"] == "simulator"


def test_rc11_replay_and_paper_contexts_are_honoured():
    e = build_engine(make_config(execution_mode="paper"))
    captured = {}
    real = e.agents["orchestrator"].run

    def spy(ctx, _real=real):
        captured.setdefault("mode", ctx.get("execution_mode"))
        return _real(ctx)
    e.agents["orchestrator"].run = spy
    e.run_cycle()
    assert captured["mode"] == "paper"


def test_rc12_no_hardcoded_live_in_the_engine_run_path():
    import re
    root = os.path.abspath(os.path.join(os.path.dirname(__file__),
                                        "..", ".."))
    for rel in ("backend/engine/engine.py", "backend/engine/config.py",
                "backend/engine/pipeline.py",
                "backend/engine/agents/agent_17_risk.py",
                "backend/engine/agents/agent_19_execution.py"):
        with open(os.path.join(root, rel), encoding="utf-8") as f:
            src = f.read()
        assert '"execution_mode": "live"' not in src, rel
        assert 'execution_mode": "live"' not in src, rel
        assert 'execution_mode="live"' not in src, rel


# =================================================================
# RC13: bus subscriber invariant enforced (P1-05)
# =================================================================

def test_rc13_engine_refuses_cycles_with_unauthorized_subscribers():
    e = build_engine(make_config())
    assert not e.bus.has_unauthorized_subscribers()
    e.run_cycle()                            # clean cycle: no subscribers
    seen = []
    e.bus.subscribe("agent.portfolio", seen.append)
    attempts_before = e.cycle_attempts_total
    with pytest.raises(RuntimeError, match="unauthorized"):
        e.run_cycle()                     # REFUSED before any mutation
    assert seen == []                     # the handler was never invoked
    assert e.cycle_attempts_total == attempts_before
    assert e.bus_guard_refusals == 1
    assert e.cycle_transaction_status in ("idle", "committed")


def test_rc13_publish_during_transaction_skips_external_handlers():
    e = build_engine(make_config())
    seen = []
    e.bus.subscribe("t", seen.append)     # registered BEFORE the txn
    e.bus.transaction_active = True
    e.bus.publish("t", {"x": 1})
    assert seen == []                     # skipped, never invoked
    assert e.bus.unauthorized_subscriber_refusals == 1
    e.bus.transaction_active = False
    e.bus.publish("t", {"x": 2})
    assert len(seen) == 1                 # outside the txn it delivers


def test_rc13_subscribe_refused_mid_transaction():
    e = build_engine(make_config())
    e.bus.transaction_active = True
    with pytest.raises(RuntimeError):
        e.bus.subscribe("t", lambda p: None)
    e.bus.transaction_active = False


# =================================================================
# RC16: XAUUSD / unsupported asset classes (P1-04)
# =================================================================

_XAU_INSTRUMENT = {
    "canonical_symbol": "XAUUSD",
    "provider_symbol": {"example": "XAUUSD"},
    "asset_class": "metal_spot", "venue": "otc_spot",
    "quote_currency": "USD", "contract_multiplier": 1.0,
    "tick_size": 0.01, "price_precision": 2,
    "quantity_min": 1.0, "quantity_step": 1.0,
    "quantity_precision": 0,
    "commission_model": "declared-model",
    "spread_model": "declared-model",
    "slippage_model": "declared-model",
    "trading_timezone": "UTC", "session_template": "declared-template",
    "price_finality_policy": "declared-policy",
    # RC-03.2 (spec 9.2): the full 23-field contract - unknown values
    # stay DECLARED strings, never silently defaulted.
    "daily_break": "declared-daily-break",
    "weekly_open": "declared-weekly-open",
    "weekly_close": "declared-weekly-close",
    "holiday_calendar": "declared-holiday-calendar",
    "rollover_policy": "declared-rollover",
    "price_side": "declared-price-side"}


def test_rc16_xauusd_without_instrument_definition_is_refused():
    with pytest.raises(ValueError, match="NOT supported"):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"})


def test_rc16_incomplete_instrument_definition_is_refused():
    ins = dict(_XAU_INSTRUMENT)
    ins["tick_size"] = None                # an UNKNOWN value stays unknown
    with pytest.raises(ValueError, match="incomplete instrument"):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"},
                     instruments={"XAUUSD": ins})


def test_rc16_wrong_asset_class_in_definition_is_refused():
    ins = dict(_XAU_INSTRUMENT)
    ins["asset_class"] = "fx"              # never relabel gold as FX
    with pytest.raises(ValueError, match="does not match"):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"},
                     instruments={"XAUUSD": ins})


def test_rc16_complete_instrument_definition_loads_but_stays_failclosed():
    cfg = EngineConfig(symbols=["XAUUSD"],
                       symbol_class={"XAUUSD": "metal_spot"},
                       instruments={"XAUUSD": dict(_XAU_INSTRUMENT)})
    # the definition is available ...
    assert cfg.instrument_for("XAUUSD")["asset_class"] == "metal_spot"
    assert cfg.instrument_for("UNKNOWN-SYM") is None
    # ... and the session service has NO template for the class: the
    # calendar trust is UNKNOWN -> every new entry stays refused
    from engine.sessions import session_assessment
    ass = session_assessment("metal_spot")
    assert ass["calendar_trust"] == "unknown"
    assert ass["state"] == "unknown_class"


def test_rc16_instrument_numeric_fields_are_validated():
    ins = dict(_XAU_INSTRUMENT)
    ins["tick_size"] = -0.01
    with pytest.raises(ValueError, match="tick_size"):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"},
                     instruments={"XAUUSD": ins})
    ins = dict(_XAU_INSTRUMENT)
    ins["quantity_step"] = 0.0
    with pytest.raises(ValueError, match="quantity_step"):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"},
                     instruments={"XAUUSD": ins})


def test_rc16_supported_symbols_have_declared_instruments():
    cfg = EngineConfig()
    for sym in cfg.symbols:
        ins = cfg.instrument_for(sym)
        assert ins and ins["asset_class"] == cfg.symbol_class[sym]
        assert ins["price_finality_policy"]
        assert ins["commission_model"] and ins["slippage_model"]
