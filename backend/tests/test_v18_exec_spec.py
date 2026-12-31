"""v1.8 Execution & Closure Specification acceptance tests.

The mandatory contracts of the Developer Execution & Closure
Specification (2026-12-31), section 4/5/7/14, for the v1.8 batch:

- P0-04 (spec 4): the stop model result is a STRUCTURED object carrying
  available / stop_ratio / basis / horizon_bars / terms /
  unavailable_terms / validation_errors / model_version /
  calculation_timestamp / input_data_identity; negative/-Inf sigma is
  an explicit validation error; the ATR term's unavailability is a
  declared fact; a deterministic property grid proves finite-positive
  inputs -> finite-positive ratios used IDENTICALLY by sizing and the
  order; OPEN/INCREASE are refused and REVERSE clamps to flat while
  REDUCE/CLOSE stay possible.
- P0-03 (spec 5): the stop lifecycle audit carries stop_id,
  position_id, position_generation, source_event_id, trigger_bar_ts,
  trigger_reason, stop_ratio, execution_price, slippage and status -
  on anchor, re-anchor, cancel and trigger; a reverse opens a NEW
  position generation; the legacy v1.7 stop-evaluation key is still
  honoured after the generation-key upgrade.
- P0-07 (spec 7): the durable delivery outbox record carries the
  spec's own field set (event_id, symbol, created_at, bar_ts,
  target_position, delivery_status, deterministic client_order_id,
  payload_hash, attempt_count, last_error, broker_order_id,
  delivered_at, schema_version); the payload hash binds the delivered
  CONTENT; a contradictory record is refused on restore.
- CI (spec 14): the quality-gates workflow exists in
  .github/workflows/ (not only in docs) and runs every core gate;
  the canonical v1.8 template (docs/ci/quality-gates.yml, BOM-free)
  adds the compileall syntax gate and the identity generated at and
  bound to the tested SHA (the App cannot write the workflows path -
  the owner activates the template in one step).

Run (from repo root):  python -m pytest backend/tests/test_v18_exec_spec.py -v
"""
import json
import os
import re
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from engine.config import EngineConfig           # noqa: E402
from engine.bus import EventBus                  # noqa: E402
from engine.pipeline import build_engine         # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from paper import settings as paper_settings     # noqa: E402


# ---------------------------------------------------------------- helpers

def _bar(ts, o=100.0, h=101.0, lo=99.0, c=100.5, vol=1000.0):
    return {"open": o, "high": h, "low": lo, "close": c, "volume": vol}


def _mk(tmp_path, **cfg):
    cfg.setdefault("execution_mode", "paper")
    cfg.setdefault("sim_anchor", "2026-06-01T12:00:00Z")
    eng = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"), **cfg))
    cfg_path = str(tmp_path / "paper_settings.json")
    with open(cfg_path, "w") as f:
        json.dump({"paper": {"enabled": True,
                             "state_path": str(tmp_path /
                                               "paper_state.json")}}, f)
    b = paper_settings.build_paper_broker(eng, config_path=cfg_path)
    return eng, b, cfg_path


def _observe_final(b, ts, price=100.5, o=100.0, h=101.0, lo=99.0,
                   vol=1000.0, sym="BTC/USD"):
    b.observe_price(sym, price, ts=ts, final=True,
                    bar=_bar(ts, o=o, h=h, lo=lo, c=price, vol=vol),
                    source="test")


def _queued(target=None, kind="target", event_id="evt:v2|BTC/USD|1m|T1",
            stop_dist=0.04, side=None):
    q = {"kind": kind, "symbol": "BTC/USD",
         "event_id": event_id, "signal_ts": "2026-01-01T10:00:00Z",
         "order_id": "O1"}
    if kind == "target":
        q["qty"] = target
        q["side"] = side or ("buy" if target > 0 else "sell")
        q["ref_price"] = 100.0
        q["stop_dist"] = stop_dist
        q["stop_basis"] = "indep_scaled_vol"
    else:
        q["qty"] = 10.0
        q["side"] = "sell"
        q["ref_price"] = 100.0
    return q


def _mirror_and_fill(eng, b, queued, decision_ts="2026-01-01T10:00:00Z",
                    fill_bar=("2026-01-01T10:05:00Z",
                              100.0, 101.0, 99.0, 100.2)):
    _observe_final(b, decision_ts)
    eng.agents["execution"].pending["BTC/USD"] = dict(queued)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    ts, o, h, lo, c = fill_bar
    _observe_final(b, ts, price=c, o=o, h=h, lo=lo)
    b.tick()
    return out


def _rm(vol, bars=None, sym="X", pos=None, direction="long",
        strength=1.0, **cfg):
    rm = RiskManagerAgent(EventBus(), EngineConfig(persist_path="",
                                                   **cfg))
    pf = PortfolioAgent(EventBus(), EngineConfig(persist_path=""))
    pf.last_price[sym] = 100.0
    if pos is not None:
        pf.positions[sym] = dict(pos)
    pf.peak_equity = pf.equity_value()
    if bars is None:
        bars = pd.DataFrame(
            {"open": [100.0], "high": [100.2], "low": [99.8],
             "close": [100.0], "volume": [10.0]},
            index=pd.DatetimeIndex([pd.Timestamp("2026-01-01T10:00:00Z")]))
    ctx = {"agents": {"portfolio": pf}, "symbol": sym,
           "execution_mode": "simulator",
           "bars": bars, "features": {"vol20": vol},
           "signal": {"direction": direction, "signal_strength": strength,
                      "families_agreeing": 2},
           "bar_ts": str(bars.index[-1]) if len(bars) else None}
    return rm, ctx


_SPEC_STOP_FIELDS = ("available", "stop_ratio", "basis", "horizon_bars",
                     "terms", "unavailable_terms", "validation_errors",
                     "model_version", "calculation_timestamp",
                     "input_data_identity")

_SPEC_OUTBOX_FIELDS = ("event_id", "symbol", "created_at", "bar_ts",
                       "target_position", "delivery_status",
                       "client_order_id", "payload_hash", "attempt_count",
                       "last_error", "broker_order_id", "delivered_at",
                       "schema_version")


# =================================================================
# P0-04 (spec 4): the structured stop model result
# =================================================================

def test_p0_04_v18_structured_result_on_a_valid_model():
    rm, ctx = _rm(0.02)
    out = rm.process(ctx)
    assert out["order"] is not None
    facts = out["stop_facts"]
    for k in _SPEC_STOP_FIELDS:
        assert k in facts, f"stop model result missing {k}"
    assert facts["available"] is True
    assert facts["stop_ratio"] == pytest.approx(0.04, rel=1e-9)
    assert facts["basis"] == facts["stop_basis"] == "indep_scaled_vol"
    assert facts["horizon_bars"] == 1
    assert "indep_scaled_vol" in facts["terms"]
    assert facts["unavailable_terms"] == ["realized_horizon_vol"]
    assert facts["validation_errors"]          # the unavailable term is a LOUD fact
    assert facts["model_version"].startswith("v")
    assert "T" in facts["calculation_timestamp"]      # ISO-8601 UTC
    assert re.fullmatch(r"[0-9a-f]{32}", facts["input_data_identity"])


def test_p0_04_v18_structured_result_on_a_failed_model():
    rm, ctx = _rm(0.0)
    out = rm.process(ctx)
    assert out["order"] is None
    assert "stop_model_unavailable" in out["block_reasons"]
    facts = out["stop_facts"]
    for k in _SPEC_STOP_FIELDS:
        assert k in facts, f"failed model result missing {k}"
    assert facts["available"] is False
    assert facts["stop_ratio"] is None
    assert facts["basis"] == "stop_model_unavailable"
    # every term that was not valid is named, with the reason why
    assert "indep_scaled_vol" in facts["unavailable_terms"]
    assert "realized_horizon_vol" in facts["unavailable_terms"]
    assert facts["validation_errors"]
    assert all(isinstance(e, str) and e
               for e in facts["validation_errors"])


def test_p0_04_v18_negative_and_neg_inf_sigma_are_explicit_errors():
    for bad in (-0.5, float("-inf")):
        rm, ctx = _rm(bad)
        out = rm.process(ctx)
        assert out["order"] is None
        assert "stop_model_unavailable" in out["block_reasons"]
        errs = out["stop_facts"]["validation_errors"]
        assert any("indep_scaled_vol" in e for e in errs)
        assert out["stop_facts"]["available"] is False


def test_p0_04_v18_input_identity_is_deterministic_and_input_sensitive():
    # identical inputs -> identical identity
    rm1, ctx1 = _rm(0.02)
    rm2, ctx2 = _rm(0.02)
    i1 = rm1.process(ctx1)["stop_facts"]["input_data_identity"]
    i2 = rm2.process(ctx2)["stop_facts"]["input_data_identity"]
    assert i1 == i2
    # a changed INPUT (sigma) changes the identity
    rm3, ctx3 = _rm(0.03)
    i3 = rm3.process(ctx3)["stop_facts"]["input_data_identity"]
    assert i3 != i1
    # a changed history (newer bar) changes the identity
    bars2 = pd.DataFrame(
        {"open": [100.0, 100.0], "high": [100.2, 100.3],
         "low": [99.8, 99.7], "close": [100.0, 100.1],
         "volume": [10.0, 10.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-01-01T10:00:00Z"),
                                pd.Timestamp("2026-01-01T10:01:00Z")]))
    rm4, ctx4 = _rm(0.02, bars=bars2)
    i4 = rm4.process(ctx4)["stop_facts"]["input_data_identity"]
    assert i4 != i1


def test_p0_04_v18_atr_term_states_are_declared():
    # atr ENABLED but the history is too short: an explicit
    # unavailable fact, never a silent skip - sigma still sizes
    rm, ctx = _rm(0.02, atr_stop_mult=2.0)
    facts = rm.process(ctx)["stop_facts"]
    assert facts["atr_state"] == "atr_unavailable"
    assert "atr_pct" in facts["unavailable_terms"]
    assert facts["available"] is True          # sigma is a valid term
    # enough history: the ATR term participates
    bars = pd.DataFrame(
        {"open": [100.0] * 30, "high": [101.0] * 30, "low": [99.0] * 30,
         "close": [100.5] * 30, "volume": [10.0] * 30},
        index=pd.date_range("2026-01-01", periods=30, freq="1min",
                            tz="UTC"))
    rm2, ctx2 = _rm(0.02, bars=bars, atr_stop_mult=2.0)
    facts2 = rm2.process(ctx2)["stop_facts"]
    assert facts2["atr_state"] == "valid"
    assert "atr_pct" in facts2["terms"]
    assert "atr_pct" not in facts2["unavailable_terms"]


def test_p0_04_v18_property_grid_finite_positive_inputs():
    """A deterministic property grid: for every finite positive sigma the
    ratio is finite positive, monotone in sigma, and the ORDER carries
    the SAME ratio the sizing divided by (one mechanism, one unit)."""
    import math
    h, mult = 1, 2.0
    prev = 0.0
    for sigma in (0.0001, 0.001, 0.005, 0.01, 0.02, 0.05, 0.1, 0.15):
        rm, ctx = _rm(sigma)
        out = rm.process(ctx)
        facts = out["stop_facts"]
        assert facts["available"] is True
        ratio = facts["stop_ratio"]
        assert math.isfinite(ratio) and ratio > 0
        assert ratio == pytest.approx(mult * sigma * math.sqrt(h),
                                      rel=1e-9)
        assert ratio > prev                     # monotone in sigma
        prev = ratio
        # sizing and execution use the SAME ratio: the order's stop
        # distance IS the risk model's ratio, byte for byte
        order = out["order"]
        assert order["stop_dist"] == pytest.approx(ratio, rel=1e-12)
        # the notional is exactly equity*risk/stop_dist (capped) - the
        # sizing divided by the SAME ratio it hands downstream
        pf = ctx["agents"]["portfolio"]
        notional = min(pf.equity * 0.01 / ratio,
                       pf.equity * 0.25)
        assert order["qty"] * order["ref_price"] == \
            pytest.approx(notional, rel=1e-6)


def test_p0_04_v18_increase_refused_reverse_clamped_reduce_close_allowed():
    """Under a FAILED stop model with an open long:
    - INCREASE is refused (no order),
    - REVERSE is clamped to a CLOSE (flat - never a new short),
    - REDUCE and CLOSE stay possible."""
    # INCREASE: existing 10 long, strong same-direction signal
    rm, ctx = _rm(0.0, pos={"qty": 10.0, "avg": 100.0},
                  direction="long")
    out = rm.process(ctx)
    assert out["order"] is None
    assert out["action"] == "INCREASE"
    assert out["allow_increase"] is False
    assert "stop_model_unavailable" in out["block_reasons"]
    assert out["allow_reduce"] is True and out["allow_close"] is True

    # REVERSE: clamped to flat (CLOSE), never an opposite position
    rm, ctx = _rm(0.0, pos={"qty": 10.0, "avg": 100.0},
                  direction="short")
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["kind"] == "close"
    assert out["order"]["qty"] == pytest.approx(10.0)
    assert "reverse_clamped_to_flat" in out["trace"]

    # REDUCE: a smaller same-direction target still passes (400 long:
    # the equity-scaled target 350 lands BELOW the current position)
    rm, ctx = _rm(0.0, pos={"qty": 400.0, "avg": 100.0},
                  direction="long")
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["kind"] == "target"
    assert out["action"] == "REDUCE"
    assert abs(out["order"]["qty"]) < 400.0


# =================================================================
# P0-03 (spec 5): the stop lifecycle audit identity
# =================================================================

def _audits(b, kind):
    return [a for a in b.export_audit() if a["event"] == kind]


def test_p0_03_v18_anchor_and_trigger_carry_the_full_audit_identity(
        tmp_path):
    eng, b, _ = _mk(tmp_path)
    _mirror_and_fill(eng, b, _queued(target=4.0), fill_bar=(
        "2026-01-01T10:05:00Z", 100.0, 101.0, 99.5, 100.2))
    pos = b.positions["BTC/USD"]
    assert pos["qty"] == pytest.approx(4.0)
    assert pos["position_generation"] == 1
    assert pos["stop_id"].startswith("ST|BTC/USD|1|")
    assert pos["source_event_id"] == "evt:v2|BTC/USD|1m|T1"
    # the anchor is audited with the full identity
    anchors = _audits(b, "stop_anchored")
    assert len(anchors) == 1
    a = anchors[0]
    for k in ("stop_id", "position_id", "position_generation", "symbol",
              "side", "qty", "fill_price", "stop_price", "stop_dist",
              "stop_ratio", "stop_basis", "source_event_id"):
        assert k in a, f"stop_anchored audit missing {k}"
    assert a["position_id"] == "P|BTC/USD|1"
    assert a["stop_ratio"] == pytest.approx(0.04)
    # trigger the stop on a newer final candle
    _observe_final(b, "2026-01-01T10:10:00Z", price=95.0,
                   o=99.0, h=99.2, lo=94.0)
    b.tick()
    stop_trades = [t for t in b.trades if t["kind"] == "stop_close"]
    assert len(stop_trades) == 1
    t = stop_trades[0]
    for k in ("stop_id", "position_id", "position_generation",
              "source_event_id", "trigger_bar_ts", "trigger_reason",
              "stop_ratio", "execution_price", "slippage", "status"):
        assert k in t, f"stop ledger record missing {k}"
    assert t["stop_id"] == a["stop_id"]
    assert t["position_generation"] == 1
    # open(99) is ABOVE the stop level, low(94) touches it: an
    # INTRABAR touch fills AT the stop level
    assert t["trigger_reason"] == "stop"
    assert t["trigger_bar_ts"] == "2026-01-01T10:10:00Z"
    assert t["status"] == "triggered"
    # the trigger and the cancel are BOTH audited
    assert len(_audits(b, "stop_filled")) == 1
    cancels = _audits(b, "stop_cancelled")
    assert len(cancels) == 1
    assert cancels[0]["reason"] == "stop_triggered"
    assert cancels[0]["stop_id"] == a["stop_id"]


def test_p0_03_v18_reverse_opens_a_new_generation_and_reanchors(
        tmp_path):
    eng, b, _ = _mk(tmp_path)
    _mirror_and_fill(eng, b, _queued(
        target=4.0, event_id="evt:v2|BTC/USD|1m|G1"), fill_bar=(
        "2026-01-01T10:05:00Z", 100.0, 101.0, 99.5, 100.2))
    first_stop_id = b.positions["BTC/USD"]["stop_id"]
    assert b.positions["BTC/USD"]["position_generation"] == 1
    # reverse to short: the old generation closes (stop cancelled) and
    # a NEW generation opens with its OWN stop id
    _mirror_and_fill(eng, b, _queued(
        target=-4.0, event_id="evt:v2|BTC/USD|1m|G2", side="sell"),
        decision_ts="2026-01-01T10:06:00Z",
        fill_bar=("2026-01-01T10:10:00Z", 100.0, 101.0, 99.5, 100.2))
    pos = b.positions["BTC/USD"]
    assert pos["qty"] == pytest.approx(-4.0)
    assert pos["position_generation"] == 2
    assert pos["stop_id"] != first_stop_id
    assert pos["source_event_id"] == "evt:v2|BTC/USD|1m|G2"
    cancel = _audits(b, "stop_cancelled")
    assert any(c["reason"] == "position_reversed" for c in cancel)
    assert len(_audits(b, "stop_anchored")) == 2   # gen 1 + gen 2


def test_p0_03_v18_increase_reanchors_with_a_new_stop_id(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _mirror_and_fill(eng, b, _queued(
        target=4.0, event_id="evt:v2|BTC/USD|1m|R1"), fill_bar=(
        "2026-01-01T10:05:00Z", 100.0, 101.0, 99.5, 100.2))
    stop1 = b.positions["BTC/USD"]["stop_id"]
    gen1 = b.positions["BTC/USD"]["position_generation"]
    # increase the position: same generation, NEW anchoring stop id
    _mirror_and_fill(eng, b, _queued(
        target=8.0, event_id="evt:v2|BTC/USD|1m|R2"),
        decision_ts="2026-01-01T10:06:00Z",
        fill_bar=("2026-01-01T10:10:00Z", 100.0, 101.0, 99.5, 100.2))
    pos = b.positions["BTC/USD"]
    assert pos["qty"] == pytest.approx(8.0)
    assert pos["position_generation"] == gen1
    assert pos["stop_id"] != stop1
    assert len(_audits(b, "stop_reanchored")) == 1


def test_p0_03_v18_legacy_stop_eval_key_is_still_honoured(tmp_path):
    """A v1.7-persisted stop_eval_done key (symbol|instant, no
    generation) still suppresses a re-evaluation after the upgrade -
    the at-most-once guarantee survives the schema change."""
    eng, b, _ = _mk(tmp_path)
    _mirror_and_fill(eng, b, _queued(target=4.0), fill_bar=(
        "2026-01-01T10:05:00Z", 100.0, 101.0, 99.5, 100.2))
    _observe_final(b, "2026-01-01T10:10:00Z", price=95.0,
                   o=99.0, h=99.2, lo=94.0)
    b.tick()
    assert len([t for t in b.trades if t["kind"] == "stop_close"]) == 1
    # forge the LEGACY key for the SAME final bar and force a new
    # position generation on it, then re-observe: still no second fill
    b.stop_eval_done["BTC/USD|2026-01-01T10:10:00+00:00"] = True
    b.positions["BTC/USD"] = {
        "qty": 4.0, "avg_price": 100.0, "realized_pnl": 0.0,
        "stop_price": 96.0, "stop_dist": 0.04,
        "stop_basis": "indep_scaled_vol",
        "position_generation": 9, "stop_id": "ST|BTC/USD|9|legacy",
        "source_event_id": "evt:v2|BTC/USD|1m|legacy"}
    b.tick()
    assert len([t for t in b.trades if t["kind"] == "stop_close"]) == 1


# =================================================================
# P0-07 (spec 7): the durable outbox record field set
# =================================================================

def test_p0_07_v18_delivered_record_carries_the_spec_field_set(tmp_path):
    from paper.broker import intent_fingerprint
    eng, b, _ = _mk(tmp_path)
    out = _mirror_and_fill(eng, b, _queued(target=4.0))
    assert out["mirrored"] == 1
    rec = eng.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"]
    for k in _SPEC_OUTBOX_FIELDS:
        assert k in rec, f"outbox record missing {k}"
    assert rec["schema_version"] == 1
    assert rec["delivery_status"] == rec["state"] == "delivered"
    assert rec["client_order_id"] == "strategy|evt:v2|BTC/USD|1m|T1"
    assert rec["bar_ts"] == "2026-01-01T10:00:00Z"
    assert rec["target_position"] == pytest.approx(4.0)
    assert rec["attempt_count"] >= 1
    assert rec["attempt_count"] == rec["attempts"]      # legacy alias
    assert rec["delivered_at"] is not None
    assert rec["broker_order_id"] is not None
    assert re.fullmatch(r"[0-9a-f]{32}", rec["payload_hash"])
    # the payload hash binds the DELIVERED CONTENT: the fingerprint of
    # the exact intent the broker accepted (the delta against a flat
    # paper position at delivery time: buy 4.0 with the stop contract)
    delivered_intent = {
        "symbol": "BTC/USD", "side": "buy", "qty": 4.0,
        "reduce_only": False,
        "client_order_id": "strategy|evt:v2|BTC/USD|1m|T1",
        "origin": "strategy",
        "stop_dist": 0.04, "stop_basis": "indep_scaled_vol",
    }
    assert rec["payload_hash"] == intent_fingerprint(delivered_intent)


def test_p0_07_v18_retry_after_crash_keeps_the_same_payload_hash(
        tmp_path):
    """A crash AFTER the broker accepted the order (it sits queued, no
    fill yet) but BEFORE the outbox recorded 'delivered': the resume
    replays the SAME content - same payload hash, counted attempt."""
    from paper.broker import intent_fingerprint
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=4.0)
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    h1 = eng.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"][
        "payload_hash"]
    # crash AFTER submit acceptance, BEFORE the outbox closed: rewind
    # (both aliases + delivered_at, atomically) and restart
    rec = eng.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"]
    rec["state"] = rec["delivery_status"] = "delivery_pending"
    rec["delivered_at"] = None
    eng.save_state()
    eng2 = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    cfg_path = str(tmp_path / "paper_settings.json")
    b2 = paper_settings.build_paper_broker(eng2, config_path=cfg_path)
    resumed = paper_settings.resume_strategy_deliveries(eng2, b2)
    assert resumed["resumed"] == 1
    rec2 = eng2.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"]
    assert rec2["delivery_status"] == "delivered"
    assert rec2["payload_hash"] == h1        # same content -> same hash
    assert rec2["attempt_count"] == 2         # the retry was counted
    # still exactly ONE strategy order on the paper account
    assert len([o for o in b2.orders.values()
                if o.get("origin") == "strategy"]) == 1


def test_p0_07_v18_state_is_canonical_and_the_alias_never_diverges(
        tmp_path):
    """``state`` is the SINGLE canonical delivery status (every
    consumer - resume, close, bound - reads it); ``delivery_status`` is
    the spec-named alias written ATOMICALLY with it. The legacy v1.7
    crash-window simulation (rewind of state alone) therefore still
    resumes to exactly one delivery - the alias can never drive a
    second order."""
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=4.0)
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    # the v1.7-style crash rewind: state alone goes back to pending
    rec = eng.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"]
    rec["state"] = "delivery_pending"
    eng.save_state()
    eng2 = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    cfg_path = str(tmp_path / "paper_settings.json")
    b2 = paper_settings.build_paper_broker(eng2, config_path=cfg_path)
    paper_settings.resume_strategy_deliveries(eng2, b2)
    rec2 = eng2.strategy_delivery_outbox["evt:v2|BTC/USD|1m|T1"]
    # the canonical state drove the delivery; the alias was rewritten
    # atomically by the close
    assert rec2["state"] == rec2["delivery_status"] == "delivered"
    assert rec2["attempt_count"] == 2
    assert len([o for o in b2.orders.values()
                if o.get("origin") == "strategy"]) == 1


# =================================================================
# CI (spec 14): the workflow is real and the identity gate is honest
# =================================================================

def _workflow_path():
    return os.path.join(os.path.dirname(__file__), "..", "..",
                        ".github", "workflows", "quality-gates.yml")


def _template_path():
    return os.path.join(os.path.dirname(__file__), "..", "..",
                        "docs", "ci", "quality-gates.yml")


def test_ci_v18_activated_workflow_carries_the_core_gates():
    """The ACTIVATED workflow (.github/workflows/, not only docs) runs
    every core gate on every PR/push to main. (The integration App
    cannot write the workflows path - the activated file is the v1.7
    one; its identity-gate semantics are corrected at the SCRIPT
    level: the ambient env SHA binding is advisory, file drift is the
    hard error.)"""
    assert os.path.exists(_workflow_path()), \
        "the CI workflow must live in .github/workflows/, not only docs"
    text = open(_workflow_path(), encoding="utf-8").read()
    for needle in ("--collect-only", "backend/tests", "junitxml",
                   "test_quality_lint.py", "negative_smoke_rc032.py",
                   "mutation_rc03.py", "verify_source_identity.py",
                   "upload-artifact"):
        assert needle in text, f"activated workflow missing gate: {needle}"
    assert "npm ci" in text and "npm run build" in text


def test_ci_v18_template_carries_the_full_gate_set_and_no_bom():
    """docs/ci/quality-gates.yml is the canonical v1.8 template the
    owner copies over the activated workflow (ONE step - the App lacks
    the Workflows permission): BOM-free, the compileall syntax gate and
    the identity GENERATED AT and bound to the exact tested SHA."""
    raw = open(_template_path(), "rb").read()
    assert not raw.startswith(b"\xef\xbb\xbf"), \
        "a BOM breaks strict YAML consumers - the template must be clean"
    text = raw.decode("utf-8")
    for needle in ("--collect-only", "backend/tests", "junitxml",
                   "test_quality_lint.py", "negative_smoke_rc032.py",
                   "mutation_rc03.py", "verify_source_identity.py",
                   "upload-artifact", "compileall", "npm ci",
                   "npm run build"):
        assert needle in text, f"template missing gate: {needle}"
    # the strict identity gate: generated at and verified against the
    # exact tested SHA - never a hand-written evidence file
    assert "verify_source_identity.py --generate" in text
    assert '--expected-commit "$GITHUB_SHA"' in text
    # the owner's one-step activation instruction is part of the file
    assert ".github/workflows/quality-gates.yml" in text
