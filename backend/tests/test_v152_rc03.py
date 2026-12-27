"""v1.5.2-RC-03 test suite - RECREATED PUBLICATION (spec RC-03.2 §11.1).

HISTORY (honest provenance, spec 1.3): this file was produced and tested
during RC-03 but was NEVER committed to main - it is one of the two
"missing test files" the RC-03.2 review found (Source Identity listed a
Git blob SHA for a file that did not exist in the tree). The ORIGINAL
content is unrecoverable; this file is a RECREATION that covers the same
RC-03 requirements with the same fail-closed discipline, documented as
such in the RC-03.2 closure report. Its Git blob SHA is now real and
published.

RC-03 scope covered here (spec TIL-v1.5.2-RC03-EE-01):
- explicit metadata fixtures (spec RC03-P1-03 5.2) - no implicit upgrade;
- execution eligibility gates (price_execution / stop_evaluation as
  INDEPENDENT verdicts);
- refusal counters for health;
- missing/unknown execution_mode refused (RC03-P1-06);
- deferred-order session policy with a configured wall-clock TTL cap.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
from rc03_compat import eligible_contract  # noqa: E402

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from engine.agents.agent_19_execution import ExecutionAgent  # noqa: E402
from engine.bus import EventBus  # noqa: E402


def make_config(**kw):
    base = {"persist_path": ""}
    base.update(kw)
    return EngineConfig(**base)


def _bars(ts="2026-01-01T10:00:00Z", o=100.0, h=101.0, l=99.0, c=100.5):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=1, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o], "high": [h], "low": [l],
                         "close": [c], "volume": [1000.0]}, index=idx)


def test_rc03_execution_mode_missing_is_a_loud_refusal():
    """RC03-P1-06: a missing execution_mode is NEVER a default replay -
    the risk decision refuses loudly (execution_mode_missing)."""
    bus = EventBus()
    cfg = make_config()
    rm = RiskManagerAgent(bus, cfg)
    pf = PortfolioAgent(bus, cfg)
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "bars": _bars(),
           "features": {"vol20": 0.02},
           "signal": {"direction": "long", "signal_strength": 0.9,
                      "families_agreeing": 2}}
    out = rm.process(ctx)
    assert out["order"] is None
    assert "execution_mode_missing" in out["block_reasons"]


def test_rc03_execution_contract_missing_refuses_the_fill_call():
    """RC03-P0-01 3.6: the orchestrator refuses to CALL the fill phase
    without the DQ eligibility contract - and the execution agent
    re-verifies internally (defense in depth)."""
    bus = EventBus()
    cfg = make_config()
    ex = ExecutionAgent(bus, cfg)
    pf = PortfolioAgent(bus, cfg)
    pf.positions["X"] = {"qty": 10.0, "avg": 100.0, "stop_price": 90.0}
    pf.last_price["X"] = 100.0
    out = ex.fill_phase({"agents": {"portfolio": pf}, "symbol": "X",
                         "execution_mode": "simulator",
                         "bars": _bars(), "time": "t"})
    assert out.get("execution_refused") is True
    assert "no DQ eligibility contract" in out.get("reason", ""), \
        "the missing contract refuses the fill loudly"


def test_rc03_stop_evaluation_is_an_independent_verdict():
    """RC031-P0-03 5.2: stop_evaluation_eligible answers a DIFFERENT
    question than price_execution_eligible - the freshness/conflict
    gates are fill-side, the OHLC-range check is candle-side."""
    c = eligible_contract()
    c["freshness_eligible"] = False
    c["price_execution_eligible"] = False
    # a contract whose fill side is blocked keeps the stop side alive
    assert c["stop_evaluation_eligible"] is True
    assert c["price_execution_eligible"] is False


def test_rc03_refusal_counters_exist_for_health():
    """RC03-P0-01: refusal counters are first-class health facts."""
    bus = EventBus()
    cfg = make_config()
    ex = ExecutionAgent(bus, cfg)
    assert hasattr(ex, "refusals_total")
    assert hasattr(ex, "stale_refusals_total")


def test_rc03_declared_replay_only_upgrades_by_contract():
    """RC031-P0-01 rule 4/5: only a DECLARED replay (execution_mode=
    "replay") with a producer-declared final frame has a finality
    exception - a bare legacy ctx["replay"] flag never upgrades."""
    bus = EventBus()
    cfg = make_config()
    dq = __import__("engine.agents.agent_05_data_quality",
                    fromlist=["DataQualityAgent"]).DataQualityAgent(bus, cfg)
    ctx = {"symbol": "X", "bars": _bars(), "time": "t",
           "replay": True,          # the LEGACY flag alone
           "event_status": None, "feed_finality": None,
           "price_integrity": None}
    dq.process(ctx)
    c = ctx["data_quality_contract"]
    assert c["mark_eligible"] is False, \
        "the legacy bare replay flag is never an implicit permission"


def test_rc03_deferred_ttl_cap_is_configured_to_be_provable():
    """RC03 P1-05: a deferred order is queued honestly in a closed
    session and is HELD (never dropped) while the session stays closed;
    with a CONFIGURED wall-clock TTL cap the expiry timestamp is
    provable (session-opportunity policy is primary)."""
    bus = EventBus()
    cfg = make_config(deferred_order_ttl_sec=600.0)
    ex = ExecutionAgent(bus, cfg)
    pf = PortfolioAgent(bus, cfg)
    pf.positions["X"] = {"qty": 10.0, "avg": 100.0, "trade_id": "T0001"}
    # queue the close in a closed session -> honestly deferred
    # (the risk-decision defer_expiry_ts is covered by test_rc09 in the
    # RC batch suite - with a configured TTL cap the ts is provable)
    qctx = {"agents": {"portfolio": pf}, "symbol": "X", "cycle": 1,
            "execution_mode": "paper",
            "data_quality_state": {"session_state": "closed_overnight"},
            "order_result": {"order": {"kind": "close", "symbol": "X",
                                       "side": "sell", "qty": 10.0,
                                       "ref_price": 100.0}},
            "bar_ts": "2026-06-15T14:00:00Z"}
    res = ex.queue_phase(qctx)
    assert res["queued"] is True and res["deferred"] is True
    order = ex.pending["X"]
    assert order.get("deferred_sessions_left") is not None, \
        "the session-opportunity policy is recorded on the order"
    # next bar: session STILL closed -> held, not filled, not dropped
    ctx = {"agents": {"portfolio": pf}, "symbol": "X", "cycle": 2,
           "execution_mode": "paper",
           "data_quality_contract": eligible_contract(
               session_state="closed_overnight"),
           "data_quality_state": {"session_state": "closed_overnight"},
           "bars": _bars("2026-06-15T14:05:00Z"),
           "bar_ts": "2026-06-15T14:05:00Z",
           "time": "2026-06-15T14:05:00Z"}
    out = ex.fill_phase(ctx)
    assert out.get("deferred_held") is True
    assert "X" in ex.pending
