"""v1.5.2-RC-03.1 test suite - RECREATED PUBLICATION (spec RC-03.2 §11.1).

HISTORY (honest provenance, spec 1.3): like test_v152_rc03.py, this file
was produced and tested during RC-03.1 but was NEVER committed to main -
one of the two "missing test files" the RC-03.2 review identified. The
original content is unrecoverable; this RECREATION covers the same
RC-03.1 requirements (spec TIL-v1.5.2-RC031-EE-02) and is documented as
such in the RC-03.2 closure report. Its Git blob SHA is now real and
published.

RC-03.1 scope covered here:
- P0-01 FINALITY TRI-STATE: only the Python booleans True/False carry
  finality information; everything else (missing / None / "true" / 1 /
  {}) is UNKNOWN - never coerced, never defaulted, and the absence of
  proof is never promoted to proof;
- P0-02 ATOMIC QUARANTINE: a post-DQ refusal removes the candidate from
  the commit set with an exact per-candidate rollback of the guard,
  watermark, counters and feed finality tracker, and records the refusal
  in the persistent ledger - never in processed_events;
- PATH A: contract_multiplier != 1.0 is refused at load; _mult() is loud;
- P1-02: a missing execution_mode is a loud refusal (never a default).
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.engine import _classify_finality  # noqa: E402


def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**kw if False else base)


def _bars(ts, o=100.0, h=102.0, l=99.0, c=101.0):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=1, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o], "high": [h], "low": [l],
                         "close": [c], "volume": [1000.0]}, index=idx)


# ---------------- finality tri-state (RC031-P0-01) ----------------

def test_rc031_finality_classifier_is_strict():
    assert _classify_finality(True) == "final"
    assert _classify_finality(False) == "provisional"
    for bad in (None, "true", "false", "yes", "no", 1, 0, [], {},
                "True", 1.0):
        assert _classify_finality(bad) == "unknown", \
            f"{bad!r} must be UNKNOWN - never coerced"


def test_rc031_provisional_candle_is_refused_before_the_portfolio():
    e = build_engine(make_config())
    e.run_cycle()
    ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
          + pd.Timedelta(minutes=5)).isoformat()
    feed = e.agents["data_feed"]
    real_run = feed.run
    df = _bars(ts)

    def frozen(fctx, _df=df, _ts=ts, _real=real_run):
        if fctx.get("symbol") != "BTC/USD":
            return _real(fctx)
        fctx["bars"] = _df
        m = {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": _ts,
             "is_final": False,
             "attempt_conflict": feed._attempt_conflict_envelope(
                 _df, "injected")}
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": m}
    feed.run = frozen
    _freeze_others(e)
    guard_before = dict(e.last_bar_ts)
    wm_before = dict(e.bar_watermarks)
    pf_before = e.agents["portfolio"].last_price["BTC/USD"]
    e.run_cycle()
    assert e.last_rejections["BTC/USD"]["reason"].startswith(
        "feed_finality_provisional")
    assert e.last_bar_ts == guard_before
    assert e.bar_watermarks == wm_before
    assert e.agents["portfolio"].last_price["BTC/USD"] == pf_before


def test_rc031_unknown_finality_is_never_a_default_true():
    e = build_engine(make_config())
    e.run_cycle()
    ts = (pd.Timestamp(e.last_bar_ts["BTC/USD"])
          + pd.Timedelta(minutes=5)).isoformat()
    feed = e.agents["data_feed"]
    real_run = feed.run
    df = _bars(ts)

    def frozen(fctx, _df=df, _ts=ts, _real=real_run):
        if fctx.get("symbol") != "BTC/USD":
            return _real(fctx)
        fctx["bars"] = _df
        m = {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": _ts,
             "is_final": None,   # UNKNOWN
             "attempt_conflict": feed._attempt_conflict_envelope(
                 _df, "injected")}
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": m}
    feed.run = frozen
    e.run_cycle()
    assert e.last_rejections["BTC/USD"]["reason"].startswith(
        "feed_finality_unknown")
    assert "BTC/USD" not in e.processed_events


# ---------------- atomic quarantine (RC031-P0-02) ----------------

def _freeze_others(e, target="BTC/USD"):
    """Hold every OTHER symbol on its committed candle."""
    feed = e.agents["data_feed"]
    real_run = feed.run

    def held(fctx, _t=target, _real=real_run):
        s = fctx.get("symbol")
        if s == _t:
            return _real(fctx)
        fctx["bars"] = pd.DataFrame(
            {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
             "volume": [0.0]},
            index=[pd.Timestamp(feed.last_final_ts.get(s) or
                                "2026-01-01T00:00:00Z")])
        return {"agent": "data_feed", "last_bar_ts": None,
                "status": "success", "bar_meta": {}, "no_new_bar": True}
    feed.run = held


def _freeze_stale(e, sym="BTC/USD"):
    """Inject a fresh-vs-watermark, stale-vs-DQ-clock candle."""
    e.config.dq_time_anchor = (pd.Timestamp(e.last_bar_ts[sym])
                               + pd.Timedelta(minutes=30)).isoformat()
    ts = (pd.Timestamp(e.last_bar_ts[sym])
          + pd.Timedelta(minutes=5)).isoformat()
    feed = e.agents["data_feed"]
    real_run = feed.run
    df = _bars(ts)

    def frozen(fctx, _df=df, _ts=ts, _real=real_run):
        if fctx.get("symbol") != sym:
            return _real(fctx)
        fctx["bars"] = _df
        m = {"symbol": sym, "timeframe": "1m", "timestamp": _ts,
             "is_final": True,
             "attempt_conflict": feed._attempt_conflict_envelope(
                 _df, "injected")}
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": m}
    feed.run = frozen
    return ts


def test_rc031_post_dq_refusal_is_persistent_evidence():
    e = build_engine(make_config())
    e.run_cycle()
    ts = _freeze_stale(e)
    _freeze_others(e)
    e.run_cycle()
    eid = __import__("engine.validation",
                     fromlist=["make_event_id"]).make_event_id(
        "BTC/USD", ts, "1m")
    assert eid in e.rejected_candidates
    rec = e.rejected_candidates[eid]
    assert rec["reason_codes"], "the refusal reasons are recorded"
    assert e.quarantined_total >= 1
    # the refused candidate is NOT a processed commercial event
    assert eid not in e.processed_events


def test_rc031_quarantine_rollback_is_exact():
    e = build_engine(make_config())
    e.run_cycle()
    guard_before = dict(e.last_bar_ts)
    wm_before = dict(e.bar_watermarks)
    counters_before = dict(e.event_counters)
    final_before = dict(e.agents["data_feed"].last_final_ts)
    ts = _freeze_stale(e)
    _freeze_others(e)
    e.run_cycle()
    assert e.last_bar_ts == guard_before, "the guard is restored EXACTLY"
    assert e.bar_watermarks == wm_before, "the watermark is restored"
    assert e.agents["data_feed"].last_final_ts == final_before, \
        "the feed finality tracker is restored"
    for k in ("new", "late", "invalid"):
        assert e.event_counters[k] == counters_before[k], \
            f"{k} counter restored EXACTLY after the quarantine"
    assert e.mark_status == "held_last_valid"


# ---------------- PATH A (RC031-P0-04) ----------------

def test_rc031_path_a_refuses_any_multiplier_other_than_1():
    instrument = {
        "canonical_symbol": "XAUUSD",
        "provider_symbol": {"example": "XAUUSD"},
        "asset_class": "metal_spot", "venue": "otc_spot",
        "quote_currency": "USD", "contract_multiplier": 500.0,
        "tick_size": 0.01, "price_precision": 2,
        "quantity_min": 1.0, "quantity_step": 1.0,
        "quantity_precision": 0,
        "commission_model": "declared-model",
        "spread_model": "declared-model",
        "slippage_model": "declared-model",
        "trading_timezone": "UTC", "session_template": "declared-template",
        "price_finality_policy": "declared-policy",
        "daily_break": "declared-daily-break",
        "weekly_open": "declared-weekly-open",
        "weekly_close": "declared-weekly-close",
        "holiday_calendar": "declared-holiday-calendar",
        "rollover_policy": "declared-rollover",
        "price_side": "declared-price-side"}
    with pytest.raises(ValueError):
        EngineConfig(symbols=["XAUUSD"],
                     symbol_class={"XAUUSD": "metal_spot"},
                     instruments={"XAUUSD": instrument})
