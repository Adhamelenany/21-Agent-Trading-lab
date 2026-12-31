"""v1.7 Closure Remediation (Gap Analysis v2) acceptance tests.

The mandatory test matrix of the closure gap analysis v2, section 9 /
9.1, for the remediation batch:

- P0-01  Target->Delta bridge: the FULL direction/size matrix (open
  long/short, increase, partial reduce, full close, reverse both ways,
  a paper position deliberately different from the engine's, an exact
  target = no order, a broker cap rejection, restart re-delivery).
- P0-02  Account of record: paper rejects/fills differently -> the next
  decision reads the committed PAPER state (sync declared).
- P0-03  Paper stops: intrabar, gap-through, short/long, non-final
  candle, repeated ticks, re-anchor on increase, keep on partial
  reduce, restart with an open protected position, stop ledger
  evidence.
- P0-04  Fail-closed stop model: vol 0/NaN/Inf, flat prices, short and
  empty history, all metrics unavailable -> OPEN/INCREASE refused with
  an explicit reason; de-risking stays possible; recovery on valid
  data.
- P0-05  Origin integrity: a manual API order can never be labelled
  'strategy'.
- P0-06  Durability commit contract: a failed save never leaves a
  false acceptance (submit/fill roll back, restart, recovery, retry,
  the bridge never counts a non-committed mirror).
- P0-07  Durable delivery: crash windows between engine commit and
  paper commit resume to EXACTLY one delivered order or a documented
  refusal; the outbox state machine is explicit.
- P0-08  Content-bound idempotency through the broker: same event +
  same content replays; changed qty/side/reduce_only is a loud
  conflict; a rejected event's retry replays the SAME rejection.
- PAPER-01 manual gate: entry_eligible (independent of mark_eligible),
  missing contract, unknown session, breaker; reduce/close always
  possible; a claimed reduce_only that increases is refused by the
  broker itself.
- PAPER-02 per-order delivery detail.
- PAPER-05 canonical bar instants (Z vs +00:00 vs offsets vs naive;
  unparseable refused).
- PAPER-06 full-candle OHLC relational validation.
- R4-01  bars-held counts COMMITTED bars, not wall-clock minutes.
- R4-02  ATR/realized term unavailability is a distinct fact.
- R4-03  stop_facts travel order -> fill -> ledger.
- R4-04  out-of-range stop ratio is a refused decision.

Run (from repo root):  python -m pytest backend/tests/test_v17_closure_remediation.py -v
"""
import json
import os
import sys

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.dirname(__file__))
from rc03_compat import eligible_contract  # noqa: E402

from engine.config import EngineConfig           # noqa: E402
from engine.bus import EventBus                  # noqa: E402
from engine.pipeline import build_engine         # noqa: E402
from engine.agents.agent_17_risk import RiskManagerAgent  # noqa: E402
from engine.agents.agent_18_portfolio import PortfolioAgent  # noqa: E402
from paper import PaperOrderError                # noqa: E402
from paper import settings as paper_settings     # noqa: E402
from paper.broker import PaperBroker             # noqa: E402


# ---------------------------------------------------------------- helpers

def _bar(ts, o=100.0, h=101.0, lo=99.0, c=100.5, vol=1000.0):
    return {"open": o, "high": h, "low": lo, "close": c, "volume": vol}


def _mk(tmp_path, paper_over=None, **cfg):
    """An engine + an ISOLATED paper broker (own state paths under the
    tmp dir) - never the shared state/ account."""
    cfg.setdefault("execution_mode", "paper")
    cfg.setdefault("sim_anchor", "2026-06-01T12:00:00Z")
    eng = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"), **cfg))
    cfg_path = str(tmp_path / "paper_settings.json")
    paper_block = {"enabled": True,
                   "state_path": str(tmp_path / "paper_state.json")}
    paper_block.update(paper_over or {})
    with open(cfg_path, "w") as f:
        json.dump({"paper": paper_block}, f)
    b = paper_settings.build_paper_broker(eng, config_path=cfg_path)
    return eng, b, cfg_path


def _seed_paper_pos(b, sym="BTC/USD", qty=0.0, avg=100.0, stop=None):
    if abs(qty) < 1e-12:
        b.positions.pop(sym, None)
        return
    pos = {"qty": qty, "avg_price": avg, "realized_pnl": 0.0}
    if stop is not None:
        pos["stop_price"] = stop
    b.positions[sym] = pos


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
        q["qty"] = 10.0              # the ENGINE's position size - must
        q["side"] = "sell"           # never be the paper execution size
        q["ref_price"] = 100.0
    return q


def _observe_final(b, ts, price=100.5, o=100.0, h=101.0, lo=99.0,
                   vol=1000.0, sym="BTC/USD"):
    b.observe_price(sym, price, ts=ts, final=True,
                    bar=_bar(ts, o=o, h=h, lo=lo, c=price, vol=vol),
                    source="test")


def _mirror_and_fill(eng, b, queued, fill_bar=("2026-01-01T10:05:00Z",
                                               100.0, 101.0, 99.0, 100.2)):
    """Mirror one queued engine order, deliver the next candle, fill."""
    _observe_final(b, "2026-01-01T10:00:00Z")     # the decision candle
    eng.agents["execution"].pending["BTC/USD"] = dict(queued)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    ts, o, h, lo, c = fill_bar
    _observe_final(b, ts, price=c, o=o, h=h, lo=lo)
    b.tick()
    return out


def _strategy_orders(b):
    return [o for o in b.orders.values()
            if o.get("origin") == "strategy"]


def _kinds(b):
    return [t["kind"] for t in b.trades]


def _qty(b, sym="BTC/USD"):
    return float(b.positions.get(sym, {}).get("qty", 0.0))


# =================================================================
# P0-01: the Target -> Delta bridge (the full mandatory matrix)
# =================================================================

def test_p0_01_open_long_from_zero(tmp_path):
    eng, b, _ = _mk(tmp_path)
    out = _mirror_and_fill(eng, b, _queued(target=4.2))
    assert out["mirrored"] == 1
    order = _strategy_orders(b)[0]
    assert order["side"] == "buy" and order["qty"] == pytest.approx(4.2)
    assert order["reduce_only"] is False
    assert _qty(b) == pytest.approx(4.2)


def test_p0_01_open_short_from_zero(tmp_path):
    """The engine's short target carries a NEGATIVE qty - the old bridge
    copied it blindly and the broker's strict contract refused it."""
    eng, b, _ = _mk(tmp_path)
    out = _mirror_and_fill(eng, b, _queued(target=-4.2))
    assert out["mirrored"] == 1
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(4.2)
    assert _qty(b) == pytest.approx(-4.2)


def test_p0_01_increase_long(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=4.0)
    out = _mirror_and_fill(eng, b, _queued(target=10.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "buy" and order["qty"] == pytest.approx(6.0)
    assert order["reduce_only"] is False
    assert _qty(b) == pytest.approx(10.0)


def test_p0_01_increase_short(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=-4.0)
    out = _mirror_and_fill(eng, b, _queued(target=-10.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(6.0)
    assert _qty(b) == pytest.approx(-10.0)


def test_p0_01_reduce_long_partially(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=10.0)
    out = _mirror_and_fill(eng, b, _queued(target=4.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(6.0)
    # reduce_only is derived from the REAL effect on the paper position
    assert order["reduce_only"] is True
    assert _qty(b) == pytest.approx(4.0)


def test_p0_01_reduce_short_partially(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=-10.0)
    out = _mirror_and_fill(eng, b, _queued(target=-4.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "buy" and order["qty"] == pytest.approx(6.0)
    assert order["reduce_only"] is True
    assert _qty(b) == pytest.approx(-4.0)


def test_p0_01_close_long_uses_the_paper_position(tmp_path):
    """kind=close means TARGET ZERO: the paper closes ITS OWN position,
    never the engine's (the old bridge sent the engine's |qty|)."""
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=7.0)
    out = _mirror_and_fill(eng, b, _queued(kind="close"))
    assert out["mirrored"] == 1
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(7.0)
    assert order["reduce_only"] is True
    assert _qty(b) == pytest.approx(0.0)


def test_p0_01_close_short_uses_the_paper_position(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=-7.0)
    _mirror_and_fill(eng, b, _queued(kind="close"))
    order = _strategy_orders(b)[0]
    assert order["side"] == "buy" and order["qty"] == pytest.approx(7.0)
    assert _qty(b) == pytest.approx(0.0)


def test_p0_01_reverse_long_to_short_splits_the_ledger(tmp_path):
    """+10 -> -4 executes delta -14: close 10 + open 4 (C4 flip split),
    exactly the documented flip accounting."""
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=10.0)
    out = _mirror_and_fill(eng, b, _queued(target=-4.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(14.0)
    assert order["reduce_only"] is False     # a flip OPENS new exposure
    assert _qty(b) == pytest.approx(-4.0)
    assert _kinds(b) == ["flip_close", "flip_open"]
    legs = {t["kind"]: t for t in b.trades}
    assert legs["flip_close"]["qty"] == pytest.approx(10.0)
    assert legs["flip_open"]["qty"] == pytest.approx(4.0)
    # the flip's commission is split pro-rata over the two legs
    total_comm = legs["flip_close"]["commission"] + \
        legs["flip_open"]["commission"]
    assert legs["flip_close"]["commission"] > 0
    assert legs["flip_open"]["commission"] > 0
    assert legs["flip_close"]["commission"] == pytest.approx(
        total_comm * 10.0 / 14.0)


def test_p0_01_reverse_short_to_long(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=-10.0)
    _mirror_and_fill(eng, b, _queued(target=4.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "buy" and order["qty"] == pytest.approx(14.0)
    assert _qty(b) == pytest.approx(4.0)
    assert _kinds(b) == ["flip_close", "flip_open"]


def test_p0_01_delta_comes_from_the_paper_position_not_the_engine(tmp_path):
    """The engine believes +10, the PAPER account is at +5 - the strategy
    target +4 must execute delta -1 against PAPER (P0-01 + P0-02)."""
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=5.0)
    pf = eng.agents["portfolio"]
    pf.positions["BTC/USD"] = {"qty": 10.0, "avg": 100.0}
    out = _mirror_and_fill(eng, b, _queued(target=4.0))
    order = _strategy_orders(b)[0]
    assert order["side"] == "sell" and order["qty"] == pytest.approx(1.0)
    assert order["reduce_only"] is True
    assert _qty(b) == pytest.approx(4.0)


def test_p0_01_exact_target_produces_no_fill_and_no_ledger_event(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _seed_paper_pos(b, qty=4.0)
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=4.0)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out["mirrored"] == 0 and out["no_op"] == 1
    assert out["results"][0]["reason_code"] == "target_at_current_position"
    assert _strategy_orders(b) == []          # NO order was created
    n_trades = len(b.trades)
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.2)
    assert b.tick() == []                     # no fill, no ledger event
    assert len(b.trades) == n_trades
    assert _qty(b) == pytest.approx(4.0)


def test_p0_01_broker_cap_rejection_is_not_an_execution(tmp_path):
    """A cap-refused mirror never looks executed: the bridge reports the
    refusal reason, the paper position stays unchanged."""
    eng, b, _ = _mk(tmp_path, paper_over={"max_position_pct": 0.0001})
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=4.2)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out["mirrored"] == 0 and out["skipped"] == 1
    res = out["results"][0]
    assert res["status"] == "skipped"
    assert res["reason_code"] == "position_cap_exceeded"
    assert _qty(b) == 0.0
    # the outbox records the documented refusal (P0-07)
    box = eng.strategy_delivery_outbox
    assert box["evt:v2|BTC/USD|1m|T1"]["state"] == "rejected"
    assert box["evt:v2|BTC/USD|1m|T1"]["last_reason"] == \
        "position_cap_exceeded"


def test_p0_01_restart_redelivery_never_duplicates_the_fill(tmp_path):
    eng, b, cfg = _mk(tmp_path)
    out = _mirror_and_fill(eng, b, _queued(target=4.2))
    assert _qty(b) == pytest.approx(4.2)
    # a re-mirror of the SAME event after the fill: the paper position
    # is at the target -> no order, never a second execution
    out2 = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out2["no_op"] == 1 and out2["mirrored"] == 0
    assert len(_strategy_orders(b)) == 1
    assert _qty(b) == pytest.approx(4.2)
    assert len([t for t in b.trades]) == 1


# =================================================================
# P0-02: the paper account is the account of record
# =================================================================

def test_p0_02_sync_declares_and_corrects_divergence(tmp_path):
    eng, b, _ = _mk(tmp_path)
    b.cash = 90000.0
    _seed_paper_pos(b, qty=5.0, avg=100.0, stop=96.0)
    rep = paper_settings.sync_engine_portfolio_from_paper(eng, b)
    pf = eng.agents["portfolio"]
    assert pf.cash == pytest.approx(90000.0)
    assert pf.positions["BTC/USD"]["qty"] == pytest.approx(5.0)
    assert pf.positions["BTC/USD"]["stop_price"] == pytest.approx(96.0)
    # the divergence is DECLARED, never silent
    fields = {d["field"] for d in rep["divergences"]}
    assert "cash" in fields and "position:BTC/USD" in fields
    assert "paper account of record" in rep["policy"]


def test_p0_02_next_decision_uses_the_paper_state(tmp_path):
    """A paper REJECTED order (cap) leaves the paper position unchanged -
    the next strategy decision must size from the UNCHANGED paper state,
    not from an engine copy that assumed execution."""
    eng, b, _ = _mk(tmp_path, paper_over={"max_position_pct": 0.0001})
    _observe_final(b, "2026-01-01T10:00:00Z")
    _seed_paper_pos(b, qty=5.0)
    # paper refuses the increase; the engine's own scratch copy would
    # happily go to 9.0 - the sync erases that belief before deciding
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=9.0)
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert _qty(b) == pytest.approx(5.0)      # refused, unchanged
    paper_settings.sync_engine_portfolio_from_paper(eng, b)
    pf = eng.agents["portfolio"]
    assert pf.positions["BTC/USD"]["qty"] == pytest.approx(5.0)


def test_p0_02_paper_fill_prices_drive_the_next_equity(tmp_path):
    """The paper account fills at its OWN prices/costs - the synced
    decision equity must equal the PAPER books."""
    eng, b, _ = _mk(tmp_path)
    b.cash = 88000.0
    _seed_paper_pos(b, qty=5.0, avg=100.0)
    _observe_final(b, "2026-01-01T10:00:00Z", price=102.0, h=103.0)
    paper_settings.sync_engine_portfolio_from_paper(eng, b)
    pf = eng.agents["portfolio"]
    assert pf.last_price["BTC/USD"] == pytest.approx(102.0)
    assert pf.equity_value() == pytest.approx(88000.0 + 5.0 * 102.0)


def test_p0_02_restored_paper_account_removes_stale_engine_state(tmp_path):
    """Restore a paper account, then run a strategy cycle: the decision
    portfolio is rebuilt from the RESTORED paper state - an old engine
    position never survives into the new decision."""
    eng, b, cfg = _mk(tmp_path)
    _seed_paper_pos(b, qty=4.0, avg=100.0)
    b.save_state()
    # a deliberately divergent engine scratch position
    eng.agents["portfolio"].positions["BTC/USD"] = {"qty": 50.0,
                                                   "avg": 100.0}
    restored = paper_settings.build_paper_broker(eng, config_path=cfg)
    paper_settings.sync_engine_portfolio_from_paper(eng, restored)
    assert eng.agents["portfolio"].positions["BTC/USD"]["qty"] == \
        pytest.approx(4.0)


# =================================================================
# P0-03: paper stops
# =================================================================

def _stop_setup(b, stop_dist=0.04, direction="buy", qty=0.5):
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": direction,
                     "qty": qty, "stop_dist": stop_dist,
                     "stop_basis": "indep_scaled_vol",
                     "client_order_id": "strategy|evt:v2|BTC/USD|1m|T1",
                     "origin": "strategy"})
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.0, o=100.0)
    b.tick()
    return float(b.positions["BTC/USD"]["stop_price"])


def test_p0_03_long_stop_intrabar_fills_at_the_stop(tmp_path):
    eng, b, _ = _mk(tmp_path)
    stop = _stop_setup(b)
    # the stop is anchored from the PAPER fill price (never the engine's)
    c = b.costs["BTC/USD"]
    exec_entry = 100.0 * (1 + (c["spread_bps"] / 2 + c["slippage_bps"])
                          / 1e4)
    assert stop == pytest.approx(exec_entry * (1 - 0.04))
    _observe_final(b, "2026-01-01T10:10:00Z", price=95.0, o=99.0, lo=94.0)
    fills = b.tick()
    assert len(fills) == 1 and fills[0]["kind"] == "stop_close"
    assert fills[0]["stop_trigger"] == "stop"
    assert fills[0]["stop_price"] == pytest.approx(stop)
    assert _qty(b) == pytest.approx(0.0)
    assert b.reconciliation["ok"] is True
    assert "stop_price" not in b.positions.get("BTC/USD", {})


def test_p0_03_short_stop_intrabar(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.5,
                     "stop_dist": 0.04, "stop_basis": "indep_scaled_vol",
                     "client_order_id": "strategy|evt:v2|BTC/USD|1m|T2",
                     "origin": "strategy"})
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.0, o=100.0)
    b.tick()
    pos = b.positions["BTC/USD"]
    assert pos["stop_price"] > 100.0          # above, for a short
    _observe_final(b, "2026-01-01T10:10:00Z", price=106.0, o=101.0, h=107.0)
    fills = b.tick()
    assert len(fills) == 1 and fills[0]["kind"] == "stop_close"
    assert fills[0]["stop_trigger"] == "stop"
    assert _qty(b) == pytest.approx(0.0)


def test_p0_03_gap_through_fills_at_the_open(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b)
    # the candle OPENS below the stop - the worst executable price, never
    # the fictive stop level
    _observe_final(b, "2026-01-01T10:10:00Z", price=90.0, o=90.0, lo=89.0)
    fills = b.tick()
    assert len(fills) == 1
    assert fills[0]["stop_trigger"] == "gap_through"
    assert fills[0]["exec_price"] <= 90.0     # at/below the open (costs)


def test_p0_03_gap_through_short(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.5,
                     "stop_dist": 0.04, "stop_basis": "indep_scaled_vol",
                     "client_order_id": "strategy|evt:v2|BTC/USD|1m|T3",
                     "origin": "strategy"})
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.0, o=100.0)
    b.tick()
    _observe_final(b, "2026-01-01T10:10:00Z", price=110.0, o=110.0, h=111.0)
    fills = b.tick()
    assert fills[0]["stop_trigger"] == "gap_through"
    assert fills[0]["exec_price"] >= 110.0    # at/above the open (costs)


def test_p0_03_non_final_candle_never_fills_and_keeps_the_stop(tmp_path):
    eng, b, _ = _mk(tmp_path)
    stop = _stop_setup(b)
    # a NON-final candle gapping through the stop: no fill, no deletion,
    # an honest stop_monitoring_unavailable audit record
    b.observe_price("BTC/USD", 90.0, ts="2026-01-01T10:10:00Z",
                    final=False, bar=_bar("2026-01-01T10:10:00Z", o=90.0,
                                          lo=88.0, c=90.5),
                    source="test")
    assert b.tick() == []
    assert _qty(b) == pytest.approx(0.5)
    assert b.positions["BTC/USD"]["stop_price"] == pytest.approx(stop)
    audits = [a for a in b.audit
              if a["event"] == "stop_monitoring_unavailable"]
    assert audits and audits[-1]["reason"] == "no_final_candle"
    # the final version of the same candle DOES stop out
    _observe_final(b, "2026-01-01T10:10:00Z", price=90.0, o=90.0, lo=88.0)
    fills = b.tick()
    assert len(fills) == 1 and fills[0]["stop_trigger"] == "gap_through"


def test_p0_03_repeated_ticks_never_double_stop(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b)
    _observe_final(b, "2026-01-01T10:10:00Z", price=95.0, o=99.0, lo=94.0)
    assert len(b.tick()) == 1
    for _ in range(4):                        # same candle, repeated ticks
        assert b.tick() == []
    assert len([t for t in b.trades if t["kind"] == "stop_close"]) == 1


def test_p0_03_increase_reanchors_the_stop_at_the_new_fill(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b)
    # a same-direction add re-anchors from ITS fill price
    _observe_final(b, "2026-01-01T10:05:00Z", price=110.0, o=110.0,
                   h=111.0, lo=109.0)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.5,
                     "stop_dist": 0.04, "stop_basis": "indep_scaled_vol",
                     "client_order_id": "strategy|evt:v2|BTC/USD|1m|T4",
                     "origin": "strategy"})
    _observe_final(b, "2026-01-01T10:10:00Z", price=111.0, o=111.0,
                   h=112.0, lo=110.0)
    b.tick()
    pos = b.positions["BTC/USD"]
    assert _qty(b) == pytest.approx(1.0)
    # re-anchored at the ADD's own paper fill price (incl. its costs)
    add_fill = [t for t in b.trades if t["kind"] == "add"][-1]
    assert pos["stop_price"] == pytest.approx(
        add_fill["exec_price"] * (1 - 0.04))


def test_p0_03_partial_reduce_keeps_the_existing_stop(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b, qty=1.0)
    old_stop = b.positions["BTC/USD"]["stop_price"]
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.0, o=100.0)
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.4,
                     "reduce_only": True,
                     "client_order_id": "manual-reduce-1"})
    _observe_final(b, "2026-01-01T10:10:00Z", price=100.5, o=100.5)
    b.tick()
    pos = b.positions["BTC/USD"]
    assert _qty(b) == pytest.approx(0.6)
    # a partial reduce never re-anchors (and never deletes) the stop
    assert pos["stop_price"] == pytest.approx(old_stop)


def test_p0_03_restart_restores_the_open_stop(tmp_path):
    eng, b, cfg = _mk(tmp_path)
    stop = _stop_setup(b)
    assert _qty(b) == pytest.approx(0.5)
    b.save_state()
    restored = paper_settings.build_paper_broker(eng, config_path=cfg)
    assert restored.positions["BTC/USD"]["stop_price"] == \
        pytest.approx(stop)
    # and the protection still fires after the restart
    _observe_final(restored, "2026-01-01T10:10:00Z", price=94.0, o=99.0,
                   lo=93.0)
    fills = restored.tick()
    assert len(fills) == 1 and fills[0]["kind"] == "stop_close"


def test_p0_03_stop_fill_carries_the_full_ledger_evidence(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b, stop_dist=0.04)
    _observe_final(b, "2026-01-01T10:10:00Z", price=95.0, o=99.0, lo=94.0)
    b.tick()
    t = [x for x in b.trades if x["kind"] == "stop_close"][0]
    # every field needed to audit the stop, engine-comparable
    for k in ("stop_price", "stop_dist", "stop_basis", "stop_trigger",
              "bar_ts", "bar_open", "bar_high", "bar_low", "bar_close",
              "exec_price", "commission", "realized_pnl",
              "fill_kind", "fill_evidence"):
        assert k in t, f"stop ledger record missing {k}"
    assert t["fill_kind"] == "intrabar_stop"
    assert t["fill_evidence"] == "OHLC conservative proxy"
    assert t["stop_basis"] == "indep_scaled_vol"


def test_p0_03_stop_monitoring_state_is_visible_in_state(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _stop_setup(b)
    st = b.state()
    assert st["stop_monitoring"]["BTC/USD"] == "monitored"
    assert "stop_price" in st["positions"]["BTC/USD"]


# =================================================================
# P0-04: the stop model fails CLOSED
# =================================================================

def _rm(vol, bars=None, sym="X", **cfg):
    rm = RiskManagerAgent(EventBus(), EngineConfig(persist_path="",
                                                   **cfg))
    pf = PortfolioAgent(EventBus(), EngineConfig(persist_path=""))
    pf.last_price[sym] = 100.0
    pf.peak_equity = pf.equity_value()
    if bars is None:
        bars = pd.DataFrame(
            {"open": [100.0], "high": [100.2], "low": [99.8],
             "close": [100.0], "volume": [10.0]},
            index=pd.DatetimeIndex([pd.Timestamp("2026-01-01T10:00:00Z")]))
    ctx = {"agents": {"portfolio": pf}, "symbol": sym,
           "execution_mode": "simulator",
           "bars": bars, "features": {"vol20": vol},
           "signal": {"direction": "long", "signal_strength": 1.0,
                      "families_agreeing": 2},
           "bar_ts": str(bars.index[-1]) if len(bars) else None}
    return rm, ctx


def test_p0_04_zero_vol_blocks_new_entry_with_explicit_reason():
    rm, ctx = _rm(0.0)
    out = rm.process(ctx)
    assert out["order"] is None
    assert "stop_model_unavailable" in out["block_reasons"]
    assert any("stop_model_unavailable" in t for t in out["trace"])


def test_p0_04_nan_and_inf_vol_block_new_entry():
    for bad in (float("nan"), float("inf"), -1.0):
        rm, ctx = _rm(bad)
        out = rm.process(ctx)
        assert out["order"] is None
        assert "stop_model_unavailable" in out["block_reasons"]


def test_p0_04_flat_prices_and_empty_history_block_new_entry():
    # flat prices: every realized term is zero, sigma is zero
    flat = pd.DataFrame(
        {"open": [100.0] * 30, "high": [100.0] * 30, "low": [100.0] * 30,
         "close": [100.0] * 30, "volume": [1.0] * 30},
        index=pd.date_range("2026-01-01", periods=30, freq="1min",
                            tz="UTC"))
    rm, ctx = _rm(0.0, bars=flat)
    out = rm.process(ctx)
    assert out["order"] is None
    assert "stop_model_unavailable" in out["block_reasons"]
    # empty history
    empty = pd.DataFrame(
        {"open": [], "high": [], "low": [], "close": [], "volume": []},
        index=pd.DatetimeIndex([], tz="UTC"))
    rm2, ctx2 = _rm(0.0, bars=empty)
    out2 = rm2.process(ctx2)
    # an empty history is a LOUD refusal (fail-closed), never a crash
    # and never a silently sized position
    assert out2["decision_refused"] is True
    assert out2["refusal_code"] == "bars_empty"


def test_p0_04_short_history_still_sizes_on_sigma():
    """A short history is NOT a failure when sigma_1 is valid - the
    model falls back honestly and declares what it used."""
    short = pd.DataFrame(
        {"open": [100.0, 100.5], "high": [101.0, 101.5],
         "low": [99.5, 100.0], "close": [100.5, 101.0],
         "volume": [10.0, 10.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-01-01T10:00:00Z"),
                                pd.Timestamp("2026-01-01T10:01:00Z")]))
    rm, ctx = _rm(0.02, bars=short)
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["stop_basis"] == "indep_scaled_vol"


def test_p0_04_derisking_stays_possible_without_a_stop_model():
    """An OPPOSITE consensus under a failed stop model still exits: the
    position is closed, never silently trapped."""
    rm, ctx = _rm(0.0)
    pf = ctx["agents"]["portfolio"]
    pf.positions["X"] = {"qty": 10.0, "avg": 100.0}
    ctx["signal"]["direction"] = "short"
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["kind"] == "close"
    assert out["order"]["qty"] == pytest.approx(10.0)
    assert "stop_model_unavailable" in out["block_reasons"]  # declared


def test_p0_04_recovery_after_valid_data_returns():
    rm, ctx = _rm(0.0)
    assert rm.process(ctx)["order"] is None
    ctx["features"]["vol20"] = 0.02
    out = rm.process(ctx)
    assert out["order"] is not None
    assert out["order"]["stop_dist"] == pytest.approx(0.04, rel=1e-9)


def test_p0_04_out_of_range_ratio_is_refused():
    """R4-04: sigma 100 -> ratio 200 >> stop_ratio_max -> a REFUSED
    decision with the numbers recorded, never a clamped ratio."""
    rm, ctx = _rm(100.0)
    out = rm.process(ctx)
    assert out["order"] is None
    assert "stop_ratio_out_of_range" in out["block_reasons"]
    assert out.get("stop_facts", {}).get("stop_ratio", 0) > 0.5
    # a tighter bound refuses the same way
    rm2, ctx2 = _rm(0.02, stop_ratio_max=0.01)
    out2 = rm2.process(ctx2)
    assert "stop_ratio_out_of_range" in out2["block_reasons"]


def test_p0_04_stop_ratio_max_is_validated_at_load():
    with pytest.raises(ValueError):
        EngineConfig(persist_path="", stop_ratio_max=1.5)
    with pytest.raises(ValueError):
        EngineConfig(persist_path="", stop_ratio_max=0.0)
    assert EngineConfig(persist_path="").stop_ratio_max == 0.5


# =================================================================
# P0-05: origin integrity
# =================================================================

def test_p0_05_manual_api_cannot_claim_strategy_origin(
        tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api.server import create_app
    eng, b, cfg = _mk(tmp_path)
    eng.run_cycle()                       # DQ contracts + a candle
    # an explicitly ELIGIBLE contract (the first simulator cycle is
    # provisional - the gate behaviour under test is the ORIGIN, and
    # the DQ refusal path is covered by the PAPER-01 tests)
    eng.agents["data_quality"].last_contracts["BTC/USD"] = {
        "mark_eligible": True, "entry_eligible": True}
    _observe_final(b, "2026-01-01T10:00:00Z")
    # the app uses THIS isolated broker (tmp state path - never the
    # shared state/ account)
    monkeypatch.setattr(
        paper_settings, "build_paper_broker",
        lambda engine, settings=None, config_path="config/config.json": b)
    client = TestClient(create_app(eng))
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "origin": "strategy"})            # the spoof attempt
    assert r.status_code == 200
    order = r.json()["order"]
    assert order["origin"] == "manual"    # the server fixed it
    assert order["status"] == "queued"
    audits = [a for a in b.audit if a["event"] == "order_queued"]
    assert audits[-1]["origin"] == "manual"


def test_p0_05_broker_refuses_a_forged_strategy_origin(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    with pytest.raises(PaperOrderError) as ei:
        b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                         "origin": "strategy",
                         "client_order_id": "spoof-1"})
    assert "origin_spoof_refused" in str(ei.value)
    # with the deterministic bridge id it IS accepted (the trusted path)
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                     "origin": "strategy",
                     "client_order_id": "strategy|evt:v2|X|1m|T9"})


# =================================================================
# P0-06: the durability commit contract
# =================================================================

def _break_save(b):
    def boom(path=None):
        raise OSError("disk full")
    b.save_state = boom


def _fix_save(b):
    del b.save_state            # restore the class method


def test_p0_06_submit_failure_rolls_back_completely(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    _break_save(b)
    with pytest.raises(PaperOrderError) as ei:
        b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                         "client_order_id": "dur-1"})
    assert "durability_failure" in str(ei.value)
    _fix_save(b)
    # the order NEVER existed: no record, no client-id mapping, no
    # budget consumption
    assert b.orders == {}
    assert b.processed_client_ids == {}
    assert sum(b.session_order_counts.values()) == 0
    # write recovery, THEN the retry: the C6 latch clears on the first
    # successful save and the same client id creates EXACTLY ONE order
    assert b._persist() is True and b.persistence_ok is True
    order = b.submit_intent({"symbol": "BTC/USD", "side": "buy",
                             "qty": 0.1, "client_order_id": "dur-1"})
    assert order["status"] == "queued"
    assert len([o for o in b.orders.values()
                if o.get("client_order_id") == "dur-1"]) == 1


def test_p0_06_fill_failure_rolls_the_books_back(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                     "client_order_id": "fill-1"})
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.2, o=100.0)
    cash_before = b.cash
    n_trades = len(b.trades)
    _break_save(b)
    fills = b.tick()
    assert fills == []                        # no phantom fill
    order = [o for o in b.orders.values()
             if o["client_order_id"] == "fill-1"][0]
    assert order["status"] == "queued"        # re-queued for retry
    assert b.cash == cash_before and len(b.trades) == n_trades
    _fix_save(b)
    fills = b.tick()                          # same candle: retries
    assert len(fills) == 1
    assert order["status"] == "filled"
    assert len([t for t in b.trades]) == n_trades + 1


def test_p0_06_restart_after_a_failed_save_keeps_the_old_state(tmp_path):
    eng, b, cfg = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1,
                     "client_order_id": "rs-1"})
    b.save_state()
    _break_save(b)
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.2, o=100.0)
    b.tick()                                   # fill rolled back
    _fix_save(b)
    restored = paper_settings.build_paper_broker(eng, config_path=cfg)
    # the last DURABLE state is what reloads - one order, no fill
    assert [o["client_order_id"] for o in restored.orders.values()] == \
        ["rs-1"]
    rs = [o for o in restored.orders.values()
          if o["client_order_id"] == "rs-1"][0]
    assert rs["status"] in ("queued", "cancelled")
    assert restored.trades == []
    assert restored.cash == pytest.approx(b.initial_cash)


def test_p0_06_bridge_never_counts_a_non_committed_mirror(tmp_path):
    """The bridge's 'mirrored' counter must not advance when the broker
    could not durably accept the order (P0-06 + PAPER-02)."""
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(target=4.2)
    _break_save(b)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out["mirrored"] == 0 and out["skipped"] == 1
    assert out["results"][0]["reason_code"] == "durability_failure"
    _fix_save(b)
    box = eng.strategy_delivery_outbox
    assert box["evt:v2|BTC/USD|1m|T1"]["state"] == "delivery_pending"


def test_p0_06_persistence_error_is_visible_in_state(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    _break_save(b)
    with pytest.raises(PaperOrderError):
        b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    st = b.state()
    assert st["persistence_ok"] is False
    assert st["persistence_error"] == "OSError"


def test_p0_06_kill_switch_survives_a_failed_save(tmp_path):
    """Safety direction: a failed save NEVER rolls a kill switch back."""
    eng, b, _ = _mk(tmp_path)
    _break_save(b)
    b.activate_kill_switch(operator="op", reason="test")
    assert b.kill_switch["active"] is True
    assert b.state()["persistence_ok"] is False
    # new exposure is blocked while the switch is active (the refusal
    # is a documented rejection, never a silent pass); the degraded
    # write latch clears on the first successful save, the kill switch
    # itself NEVER clears by itself
    _fix_save(b)
    assert b._persist() is True
    order = b.submit_intent({"symbol": "BTC/USD", "side": "buy",
                             "qty": 0.1})
    assert order["status"] == "rejected"
    assert order["reason_code"] == "kill_switch_active"


# =================================================================
# P0-07: durable cross-store delivery (the crash windows)
# =================================================================

def test_p0_07_crash_after_engine_commit_before_mirror(tmp_path):
    """The engine committed an order (its state saved) and the process
    died BEFORE the mirror ran: the resume path delivers it exactly
    once."""
    eng, b, cfg = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|CR1")
    eng.save_state()
    # ---- crash ----
    eng2 = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    assert eng2.agents["execution"].pending["BTC/USD"]["event_id"] == \
        "evt:v2|BTC/USD|1m|CR1"          # the pending order survived
    resumed = paper_settings.resume_strategy_deliveries(eng2, b)
    assert resumed["resumed"] == 1
    assert len(_strategy_orders(b)) == 1
    # a second resume is an idempotent no-op
    resumed2 = paper_settings.resume_strategy_deliveries(eng2, b)
    assert resumed2["resumed"] == 0
    assert len(_strategy_orders(b)) == 1


def test_p0_07_crash_after_submit_before_the_outbox_closes(tmp_path):
    """The broker committed the order but the engine died before the
    outbox recorded 'delivered': the restart replays the SAME
    client_order_id - the broker replays, nothing duplicates."""
    eng, b, cfg = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|CR2")
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    eng.save_state()
    # simulate the crash BEFORE the outbox close: rewind the record
    eng.strategy_delivery_outbox["evt:v2|BTC/USD|1m|CR2"]["state"] = \
        "delivery_pending"
    eng.save_state()
    # ---- restart both stores ----
    eng2 = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    b2 = paper_settings.build_paper_broker(eng2, config_path=cfg)
    resumed = paper_settings.resume_strategy_deliveries(eng2, b2)
    # exactly one order survives - the replay was deduplicated
    assert len([o for o in b2.orders.values()
                if o.get("origin") == "strategy"]) == 1
    assert resumed["resumed"] in (0, 1)      # replayed or already quiet
    assert eng2.strategy_delivery_outbox[
        "evt:v2|BTC/USD|1m|CR2"]["state"] == "delivered"


def test_p0_07_resume_delivers_the_newest_event_per_symbol(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    box = eng.strategy_delivery_outbox
    from datetime import datetime, timezone
    for eid, target, created in (
            ("E-OLD", 4.0, "2026-01-01T09:00:00+00:00"),
            ("E-NEW", 6.0, "2026-01-01T09:30:00+00:00")):
        box[eid] = {"event_id": eid, "symbol": "BTC/USD",
                    "client_order_id": f"strategy|{eid}",
                    "state": "delivery_pending", "created_at": created,
                    "engine_order": {"kind": "target", "side": "buy",
                                     "qty": target, "ref_price": 100.0,
                                     "stop_dist": 0.04,
                                     "stop_basis": "indep_scaled_vol"}}
    # the engine's pending queue is EMPTY (consumed by a later cycle)
    eng.agents["execution"].pending = {}
    out = paper_settings.resume_strategy_deliveries(eng, b)
    # only the NEWEST undelivered event executes; the old one is a
    # documented 'superseded', never a silent drop
    orders = _strategy_orders(b)
    assert len(orders) == 1 and orders[0]["qty"] == pytest.approx(6.0)
    assert box["E-OLD"]["state"] == "superseded"
    assert box["E-NEW"]["state"] == "delivered"


def test_p0_07_strategy_orders_survive_the_broker_restart(tmp_path):
    """A queued strategy order is RESUMED across a paper restart (its
    deterministic id replays), while a queued MANUAL order is still
    cancelled (C6)."""
    eng, b, cfg = _mk(tmp_path)
    _seed_paper_pos(b, qty=0.05)      # a genuine reduce target exists
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|RES1")
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    _observe_final(b, "2026-01-01T10:05:00Z", price=100.2, o=100.0,
                   h=101.0)
    b.submit_intent({"symbol": "BTC/USD", "side": "sell", "qty": 0.01,
                     "reduce_only": True, "client_order_id": "man-1"})
    b.save_state()
    restored = paper_settings.build_paper_broker(eng, config_path=cfg)
    st = restored.restored_from
    assert st["strategy_orders_resumed"] == 1
    assert st["queued_orders_cancelled"] == 1     # the manual order


def test_p0_07_api_strategy_cycle_reports_delivery_state(tmp_path,
                                                         monkeypatch):
    from fastapi.testclient import TestClient
    from api.server import create_app
    eng, b, cfg = _mk(tmp_path)
    monkeypatch.setattr(
        paper_settings, "build_paper_broker",
        lambda engine, settings=None, config_path="config/config.json": b)
    client = TestClient(create_app(eng))
    r = client.post("/api/paper/strategy/cycle")
    assert r.status_code == 200
    body = r.json()
    assert "account_of_record" in body       # the sync is DECLARED
    assert "resumed_deliveries" in body      # the resume is DECLARED
    assert "mirror" in body and "results" in body["mirror"]
    # GET stays read-only through the new fields
    s1 = client.get("/api/paper/state").json()
    s2 = client.get("/api/paper/state").json()
    assert s1 == s2


# =================================================================
# P0-08: content-bound idempotency through the broker
# =================================================================

def test_p0_08_same_event_same_intent_replays_before_and_after_restart(
        tmp_path):
    eng, b, cfg = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|ID1")
    first = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert first["mirrored"] == 1
    second = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert second["mirrored"] == 0 and second["replayed"] == 1
    assert len(_strategy_orders(b)) == 1
    b.save_state()
    b2 = paper_settings.build_paper_broker(eng, config_path=cfg)
    third = paper_settings.mirror_engine_orders_to_paper(eng, b2)
    assert third["mirrored"] == 0 and third["replayed"] == 1
    assert len([o for o in b2.orders.values()
                if o.get("origin") == "strategy"]) == 1


@pytest.mark.parametrize("changed", [
    {"target": 8.0},                    # different qty
    {"target": -4.2},                   # different side/direction
])
def test_p0_08_same_event_changed_content_is_a_loud_conflict(
        tmp_path, changed):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|ID2")
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    # the same event id now carries DIFFERENT content
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        event_id="evt:v2|BTC/USD|1m|ID2", **changed)
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out["conflict"] == 1 and out["mirrored"] == 0
    res = out["results"][0]
    assert res["status"] == "conflict"
    assert res["reason_code"] == "idempotency_key_conflict"
    assert "fingerprint" in res
    # the original order is untouched - exactly one strategy order
    assert len(_strategy_orders(b)) == 1


def test_p0_08_changed_reduce_only_is_a_loud_conflict(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    _seed_paper_pos(b, qty=10.0)
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.0, event_id="evt:v2|BTC/USD|1m|ID3")   # delta -6, reduce
    paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert _strategy_orders(b)[0]["reduce_only"] is True
    # same event, content that would NOT be reduce_only (target -4: a
    # flip crossing zero) - a different fingerprint under the same key
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=-4.0, event_id="evt:v2|BTC/USD|1m|ID3")
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert out["conflict"] == 1
    assert len(_strategy_orders(b)) == 1


def test_p0_08_a_rejected_events_retry_replays_the_same_rejection(
        tmp_path):
    """An old REFUSED intent re-delivered: the broker replays the SAME
    rejection - the retry never creates a different outcome silently."""
    eng, b, _ = _mk(tmp_path, paper_over={"max_position_pct": 0.0001})
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|ID4")
    first = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert first["skipped"] == 1
    rejected = [o for o in b.orders.values()
                if o.get("client_order_id") ==
                "strategy|evt:v2|BTC/USD|1m|ID4"]
    assert rejected and rejected[0]["status"] == "rejected"
    second = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert second["replayed"] == 1 and second["mirrored"] == 0
    still = [o for o in b.orders.values()
             if o.get("client_order_id") ==
             "strategy|evt:v2|BTC/USD|1m|ID4"]
    assert len(still) == 1 and still[0]["status"] == "rejected"


# =================================================================
# PAPER-01: the manual order gate
# =================================================================

def _api(tmp_path, **cfg):
    from fastapi.testclient import TestClient
    from api.server import create_app
    eng, b, _ = _mk(tmp_path, **cfg)
    eng.run_cycle()                       # produces DQ contracts
    return eng, b, TestClient(create_app(eng))


def test_paper_01_mark_eligible_but_entry_not_eligible_refuses(tmp_path):
    eng, b, client = _api(tmp_path)
    eng.agents["data_quality"].last_contracts["BTC/USD"] = {
        "mark_eligible": True, "entry_eligible": False}
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01})
    assert r.status_code == 409
    assert r.json()["error"]["reason"] == "dq_entry_not_eligible"
    # the reduce/close path is NEVER blocked by the DQ gate
    _seed_paper_pos(b, qty=0.05)
    r2 = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "reduce_only": True})
    assert r2.status_code == 200


def test_paper_01_missing_dq_contract_refuses_new_exposure(tmp_path):
    eng, b, client = _api(tmp_path)
    eng.agents["data_quality"].last_contracts = {}
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01})
    assert r.status_code == 409
    assert r.json()["error"]["reason"] == "dq_contract_missing"


def test_paper_01_unknown_session_refuses_new_exposure(tmp_path):
    eng, b, client = _api(tmp_path)
    eng.config.symbol_class["BTC/USD"] = ""       # an unknown class
    eng.agents["data_quality"].last_contracts["BTC/USD"] = {
        "mark_eligible": True, "entry_eligible": True}
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01})
    assert r.status_code == 409
    assert r.json()["error"]["reason"] == "session_unknown"


def test_paper_01_claimed_reduce_only_that_increases_is_refused(tmp_path):
    eng, b, client = _api(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    _seed_paper_pos(b, qty=0.05)
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.5,
        "reduce_only": True})            # would INCREASE the long
    body = r.json()
    # the broker's own contract refuses it (a documented rejection,
    # never a silent pass); ok=False carries the refusal honestly
    assert body["ok"] is False
    assert body["order"]["status"] == "rejected"
    assert body["order"]["reason_code"] == "reduce_only_violation"


# =================================================================
# PAPER-02: per-order delivery detail
# =================================================================

def test_paper_02_mirror_results_carry_full_per_event_detail(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    eng.agents["execution"].pending["BTC/USD"] = _queued(
        target=4.2, event_id="evt:v2|BTC/USD|1m|D1")
    out = paper_settings.mirror_engine_orders_to_paper(eng, b)
    res = out["results"][0]
    for k in ("event_id", "symbol", "order_id", "status",
              "reason_code", "fingerprint", "committed"):
        assert k in res, f"mirror result missing {k}"
    assert res["event_id"] == "evt:v2|BTC/USD|1m|D1"
    assert res["committed"] is True
    # a second symbol's failure never hides the first's outcome (a
    # symbol the paper account does not trade at all)
    eng.agents["execution"].pending["XYZ/USD"] = _queued(
        target=1.0, event_id="evt:v2|XYZ/USD|1m|D2")
    out2 = paper_settings.mirror_engine_orders_to_paper(eng, b)
    assert len(out2["results"]) == 2
    by_sym = {r["symbol"]: r for r in out2["results"]}
    assert by_sym["BTC/USD"]["status"] == "replayed"
    assert by_sym["XYZ/USD"]["status"] == "skipped"
    assert by_sym["XYZ/USD"]["reason_code"] == "unknown_symbol"


# =================================================================
# PAPER-05: canonical bar instants
# =================================================================

def test_paper_05_equivalent_representations_are_the_same_candle():
    b = PaperBroker(symbols=["BTC/USD"])
    b.observe_price("BTC/USD", 100.0, ts="2026-01-01T10:00:00Z",
                    final=True, received_at=1000.0,
                    bar=_bar("2026-01-01T10:00:00Z"), source="t")
    for equiv in ("2026-01-01T10:00:00+00:00",
                  "2026-01-01T11:00:00+01:00",
                  "2026-01-01T05:00:00-05:00",
                  "2026-01-01T10:00:00"):
        b.observe_price("BTC/USD", 101.0, ts=equiv, final=True,
                        received_at=9999.0, source="t")
        # the SAME instant: a re-delivery - freshness is NOT renewed
        assert b.last_final_bar["BTC/USD"]["received_at"] == 1000.0
        assert b.last_final_bar["BTC/USD"]["close"] == 100.0


def test_paper_05_offset_ordering_is_instant_based_not_string_based():
    b = PaperBroker(symbols=["BTC/USD"])
    b.observe_price("BTC/USD", 100.0, ts="2026-01-01T10:00:00Z",
                    final=True, source="t")
    # 09:00-05:00 IS 14:00 UTC - NEWER than 10:00Z despite the
    # lexically SMALLER hour (the old string compare refused it).
    b.observe_price("BTC/USD", 101.0, ts="2026-01-01T09:00:00-05:00",
                    final=True, source="t")
    assert b.last_final_bar["BTC/USD"]["close"] == 101.0
    # and the lexically-larger-but-older instant is still refused
    with pytest.raises(PaperOrderError):
        b.observe_price("BTC/USD", 102.0, ts="2026-01-01T20:00:00+14:00",
                        final=True, source="t")   # = 06:00 UTC: OLDER


def test_paper_05_unparseable_timestamp_is_refused():
    b = PaperBroker(symbols=["BTC/USD"])
    with pytest.raises(PaperOrderError):
        b.observe_price("BTC/USD", 100.0, ts="not-a-timestamp",
                        final=True, source="t")


def test_paper_05_watermark_comparison_uses_instants(tmp_path):
    """An order's watermark written as Z and a fill candidate arriving
    with an explicit offset compare as INSTANTS (a fill is possible,
    never blocked or admitted by a formatting difference)."""
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z")
    b.submit_intent({"symbol": "BTC/USD", "side": "buy", "qty": 0.1})
    assert b.orders[[*b.orders][-1]]["decision_watermark"] == \
        "2026-01-01T10:00:00Z"
    # the newer candle arrives with a +02:00 offset representation
    b.observe_price("BTC/USD", 100.5, ts="2026-01-01T13:05:00+02:00",
                    final=True, bar=_bar("2026-01-01T13:05:00+02:00",
                                        o=100.0, c=100.5), source="t")
    fills = b.tick()
    assert len(fills) == 1


# =================================================================
# PAPER-06: full-candle integrity
# =================================================================

@pytest.mark.parametrize("bar,err", [
    ({"open": 100.0, "high": 99.0, "low": 98.0, "close": 100.5,
      "volume": 10.0}, "high"),
    ({"open": 100.0, "high": 101.0, "low": 100.4, "close": 100.5,
      "volume": 10.0}, "low"),
    ({"open": 100.0, "high": 99.0, "low": 101.0, "close": 100.5,
      "volume": 10.0}, "high"),
    ({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5,
      "volume": -5.0}, "volume"),
    ({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5,
      "volume": float("nan")}, "volume"),
])
def test_paper_06_invalid_candles_are_refused(bar, err):
    b = PaperBroker(symbols=["BTC/USD"])
    with pytest.raises(PaperOrderError) as ei:
        b.observe_price("BTC/USD", 100.5, ts="2026-01-01T10:00:00Z",
                        final=True, bar=bar, source="t")
    assert err in str(ei.value)


def test_paper_06_valid_candles_pass_and_feed_the_engine(tmp_path):
    eng, b, _ = _mk(tmp_path)
    _observe_final(b, "2026-01-01T10:00:00Z", price=100.5, o=100.0,
                   h=101.0, lo=99.5)
    assert b.last_final_bar["BTC/USD"]["high"] == 101.0


# =================================================================
# R4-01: bars-held counts COMMITTED bars
# =================================================================

def _rm_with_position(entry_bar_ts=None, entry_time=None,
                      bars_index=None, cur_bar_ts=None,
                      min_holding=10, bar_minutes=1.0, sym="X"):
    rm = RiskManagerAgent(EventBus(), EngineConfig(
        persist_path="", min_holding_bars=min_holding,
        bar_minutes=bar_minutes))
    pf = PortfolioAgent(EventBus(), EngineConfig(persist_path=""))
    pos = {"qty": 10.0, "avg": 100.0}
    if entry_bar_ts is not None:
        pos["entry_bar_ts"] = entry_bar_ts
    if entry_time is not None:
        pos["entry_time"] = entry_time
    pf.positions[sym] = pos
    pf.last_price[sym] = 100.0
    pf.peak_equity = pf.equity_value()
    import warnings
    try:
        with warnings.catch_warnings():
            # a hostile mixed-offset index raises (or warns) in pandas -
            # the counter must still work over the RAW representations
            warnings.simplefilter("ignore")
            idx = pd.DatetimeIndex(bars_index) if bars_index else \
                pd.DatetimeIndex([pd.Timestamp(cur_bar_ts)])
    except (TypeError, ValueError):
        idx = pd.Index([str(t) for t in bars_index])
    bars = pd.DataFrame({"open": [100.0] * len(idx),
                         "high": [100.2] * len(idx),
                         "low": [99.8] * len(idx),
                         "close": [100.0] * len(idx),
                         "volume": [10.0] * len(idx)}, index=idx)
    ctx = {"agents": {"portfolio": pf}, "symbol": sym,
           "execution_mode": "simulator", "bars": bars,
           "features": {"vol20": 0.02},
           "signal": {"direction": "short", "signal_strength": 1.0,
                      "families_agreeing": 2},
           "bar_ts": cur_bar_ts}
    return rm, ctx, pf


def test_r4_01_weekend_gap_counts_committed_bars_not_clock_minutes():
    """Entry Friday 22:05, current bar Monday 09:00 - 2 committed bars
    apart. The old wall-clock count billed (67h)/1min = ~4020 bars."""
    idx = ["2026-01-01T22:00:00Z", "2026-01-01T22:05:00Z",
           "2026-01-04T09:00:00Z", "2026-01-04T09:05:00Z"]
    rm, ctx, pf = _rm_with_position(
        entry_bar_ts="2026-01-01T22:05:00Z", bars_index=idx,
        cur_bar_ts="2026-01-04T09:05:00Z")
    assert rm._bars_held(ctx, pf, "X") == pytest.approx(2.0)


def test_r4_01_mixed_timezone_offsets_normalize_before_counting():
    """pandas refuses a mixed-tz DatetimeIndex, so this is exactly the
    hostile input the counter must survive: an OBJECT index of ISO
    strings with different explicit offsets - every entry is parsed
    and compared as a UTC instant."""
    idx = ["2026-01-01T10:00:00Z", "2026-01-01T11:01:00+01:00",
           "2026-01-01T12:02:00Z"]
    rm, ctx, pf = _rm_with_position(
        entry_bar_ts="2026-01-01T10:00:00Z", bars_index=idx,
        cur_bar_ts="2026-01-01T12:02:00Z")
    bars = pd.DataFrame(
        {"open": [100.0] * 3, "high": [100.2] * 3, "low": [99.8] * 3,
         "close": [100.0] * 3, "volume": [10.0] * 3},
        index=pd.Index(idx))
    ctx["bars"] = bars
    assert rm._bars_held(ctx, pf, "X") == pytest.approx(2.0)


def test_r4_01_truncated_window_returns_a_lower_bound():
    idx = [f"2026-01-01T{i:02d}:00:00Z" for i in range(10)]
    rm, ctx, pf = _rm_with_position(
        entry_bar_ts="2025-12-01T00:00:00Z",   # before the window
        bars_index=idx, cur_bar_ts="2026-01-01T09:00:00Z")
    assert rm._bars_held(ctx, pf, "X") == pytest.approx(10.0)


def test_r4_01_legacy_states_fall_back_to_the_wall_clock():
    rm, ctx, pf = _rm_with_position(
        entry_time="2026-01-01T10:00:00Z",
        cur_bar_ts="2026-01-01T10:30:00Z", bar_minutes=1.0)
    assert rm._bars_held(ctx, pf, "X") == pytest.approx(30.0)


def test_r4_01_unprovable_age_allows_the_exit():
    """No entry timestamps at all: the age cannot be proven -> the
    discretionary exit is ALLOWED (capital protection wins)."""
    idx = ["2026-01-01T10:00:00Z"]
    rm, ctx, pf = _rm_with_position(bars_index=idx,
                                    cur_bar_ts="2026-01-01T10:00:00Z")
    assert rm._bars_held(ctx, pf, "X") is None
    out = rm.process(ctx)
    assert out["action"] in ("CLOSE", "REVERSE")   # not trapped


def test_r4_01_committed_bars_drive_the_min_holding_gate():
    """2 committed bars < min 10 -> deferred; 10+ committed bars ->
    allowed (same entry, same wall-clock distance)."""
    young_idx = ["2026-01-01T10:00:00Z", "2026-01-01T10:01:00Z",
                 "2026-01-01T10:02:00Z"]
    rm, ctx, pf = _rm_with_position(
        entry_bar_ts="2026-01-01T10:00:00Z", bars_index=young_idx,
        cur_bar_ts="2026-01-01T10:02:00Z")
    out = rm.process(ctx)
    assert out["action"] == "HOLD" and \
        out["block_reasons"] == ["min_holding_bars"]
    old_idx = [f"2026-01-01T{10 + i:02d}:00:00Z" for i in range(12)]
    rm2, ctx2, pf2 = _rm_with_position(
        entry_bar_ts="2026-01-01T10:00:00Z", bars_index=old_idx,
        cur_bar_ts="2026-01-01T15:00:00Z")
    out2 = rm2.process(ctx2)
    assert out2["action"] in ("CLOSE", "REVERSE")


# =================================================================
# R4-02 / R4-03: stop term states + evidence travel
# =================================================================

def test_r4_02_term_states_are_distinct_facts():
    # ATR enabled but the history is too short -> atr_unavailable
    short = pd.DataFrame(
        {"open": [100.0] * 3, "high": [101.0] * 3, "low": [99.0] * 3,
         "close": [100.5] * 3, "volume": [10.0] * 3},
        index=pd.date_range("2026-01-01", periods=3, freq="1min",
                            tz="UTC"))
    rm = RiskManagerAgent(EventBus(), EngineConfig(
        persist_path="", atr_stop_mult=3.0, stop_horizon_bars=4))
    ratio, basis, facts = rm._horizon_stop_ratio(
        None, short, 100.0, 0.02)
    assert basis == "indep_scaled_vol"
    assert facts["atr_state"] == "atr_unavailable"
    # flat prices -> every term invalid -> the model is UNAVAILABLE
    flat = pd.DataFrame(
        {"open": [100.0] * 20, "high": [100.0] * 20, "low": [100.0] * 20,
         "close": [100.0] * 20, "volume": [1.0] * 20},
        index=pd.date_range("2026-01-01", periods=20, freq="1min",
                            tz="UTC"))
    ratio2, basis2, facts2 = rm._horizon_stop_ratio(
        None, flat, 100.0, 0.0)
    assert ratio2 is None and basis2 == "stop_model_unavailable"
    assert facts2["indep_scaled_vol_state"] == "invalid"
    assert facts2["realized_horizon_vol_state"] == "invalid"
    assert facts2["atr_state"] == "atr_invalid"


def test_r4_03_stop_facts_travel_order_fill_ledger():
    rm = RiskManagerAgent(EventBus(), EngineConfig(persist_path=""))
    pf = PortfolioAgent(EventBus(), EngineConfig(persist_path=""))
    pf.last_price["X"] = 100.0
    pf.peak_equity = pf.equity_value()
    bars = pd.DataFrame(
        {"open": [100.0] * 30, "high": [100.4] * 30, "low": [99.6] * 30,
         "close": [100.1] * 30, "volume": [10.0] * 30},
        index=pd.date_range("2026-01-01", periods=30, freq="1min",
                            tz="UTC"))
    ctx = {"agents": {"portfolio": pf}, "symbol": "X",
           "execution_mode": "simulator", "bars": bars,
           "features": {"vol20": 0.02},
           "signal": {"direction": "long", "signal_strength": 1.0,
                      "families_agreeing": 2},
           "bar_ts": str(bars.index[-1])}
    out = rm.process(ctx)
    order = out["order"]
    assert order is not None
    facts = order["stop_facts"]
    # R4-03: the declared inputs, every available term, the winner,
    # the explicit unit and the model version
    assert facts["stop_unit"] == "price_ratio"
    assert facts["model_version"] == RiskManagerAgent.STOP_MODEL_VERSION
    assert facts["stop_horizon_bars"] == 1
    assert facts["stop_vol_mult"] == 2.0
    assert facts["stop_basis"] == "indep_scaled_vol"
    assert facts["terms"]["indep_scaled_vol"] == pytest.approx(0.04)
    # fill + ledger carry the SAME evidence
    from engine.agents.agent_19_execution import ExecutionAgent
    ex = ExecutionAgent(EventBus(), EngineConfig(persist_path=""))
    ex._execute_fill(pf, "X", "buy", 10.0, 100.0, "t",
                     stop_dist=order["stop_dist"], order=order, ctx=ctx)
    fill = pf.trades[-1]
    assert fill["stop_facts"] == facts
    assert fill["stop_dist"] == order["stop_dist"]


# =================================================================
# engine integration: a full paper-mode strategy cycle
# =================================================================

def test_v17_full_paper_strategy_cycle_stays_consistent(tmp_path,
                                                         monkeypatch):
    from fastapi.testclient import TestClient
    from api.server import create_app
    eng, b, cfg = _mk(tmp_path)
    monkeypatch.setattr(
        paper_settings, "build_paper_broker",
        lambda engine, settings=None, config_path="config/config.json": b)
    client = TestClient(create_app(eng))
    ok = 0
    for _ in range(6):
        r = client.post("/api/paper/strategy/cycle")
        assert r.status_code == 200
        body = r.json()
        assert body["account_of_record"]["policy"]
        assert body["state"]["reconciliation"]["ok"] is True
        assert body["state"]["persistence_ok"] is True
        ok += 1
    assert ok == 6
    # the engine decision portfolio equals the paper account of record
    pf = eng.agents["portfolio"]
    for sym in b.symbols:
        if sym in b.positions and abs(b.positions[sym]["qty"]) > 1e-12:
            assert pf.positions.get(sym, {}).get("qty") == \
                pytest.approx(b.positions[sym]["qty"])
