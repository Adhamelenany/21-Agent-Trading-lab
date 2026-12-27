"""Shared v1.5.2-RC-03 test fixtures (spec TIL-v1.5.2-RC03-EE-01).

Spec RC03-P1-03 5.2: the test helpers generate EXPLICIT metadata - a
test never relies on missing metadata (finality / mode / contract) being
implicitly upgraded. These fixtures are imported by the RC-03 test
modules and by the updated legacy unit tests that drive the execution
phases directly.
"""
import pandas as pd


# An explicitly ELIGIBLE DQ eligibility contract (spec RC03-P0-01 3.3):
# every fact True - used when the behaviour UNDER TEST is something other
# than the eligibility gate itself (stops, session policy, TTL).
RC03_ELIGIBLE_CONTRACT = {
    "event_status": "new", "feed_finality": "final",
    "price_integrity": "valid", "mark_eligible": True,
    # v1.5.2-RC-03.2: the acceptance fact is first-class.
    "event_acceptance_eligible": True,
    "attempt_conflict_state": "clear",
    "analysis_eligible": True, "entry_eligible": True,
    "freshness_eligible": True, "price_execution_eligible": True,
    "stop_evaluation_eligible": True, "calendar_trust": "not_applicable",
    "session_state": "open", "reason_codes": [],
    "execution_reason_codes": [],
    "checked_at": "test", "bar_ts": None, "event_id": None,
    "timeframe": "1m", "execution_mode": "simulator",
    "feed_source": "test", "finality_confidence": 1.0}


def eligible_contract(**over):
    """A copy of the eligible contract with explicit overrides."""
    c = dict(RC03_ELIGIBLE_CONTRACT)
    c.update(over)
    return c


def bars_frame(ts="2026-01-01T10:00:00Z", o=97.5, h=98.0, l=95.8, c=97.5,
               vol=1000.0, n=1):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=n, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o] * n, "high": [h] * n, "low": [l] * n,
                         "close": [c] * n, "volume": [vol] * n}, index=idx)
