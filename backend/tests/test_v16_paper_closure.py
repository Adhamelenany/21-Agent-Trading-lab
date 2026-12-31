"""v1.6 Handoff P1-05: Paper trading behavior, docs and test closure.

The C1-C10 + D contract claims, proven against the CURRENT main
architecture (the traceability matrix is docs/PAPER-TRACEABILITY.md):

- C1  GET /api/paper/state is READ-ONLY (no tick, no fill, no mutation)
- C2  event clock: an order NEVER fills on its decision candle - only
      on a FINAL candle strictly newer, at that candle's OPEN
- C3  POST /api/paper/tick is THE explicit processing path; repeated
      ticks never duplicate fills or ledger events
- D3  the strategy bridge mirrors engine orders with a DETERMINISTIC
      idempotency identity (strategy|<event_id>): re-mirroring or
      restoring never duplicates the order
- D5  a manual order may not bypass the strategy's Risk/DQ gates;
      reduce/close always stays possible

Run (from repo root):  python -m pytest backend/tests/test_v16_paper_closure.py -v
"""
import copy
import json
import os
import sys

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

from api.server import create_app  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from paper import settings as paper_settings  # noqa: E402


@pytest.fixture(scope="module")
def paper_env():
    eng = build_engine(EngineConfig(persist_path="",
                                     execution_mode="paper"))
    eng.run_cycle()
    return eng, TestClient(create_app(eng))


# ---------------------------------------------------------------- helpers

def _bar(ts, o=100.0, h=101.0, lo=99.0, c=100.5, vol=1000.0):
    return {"open": o, "high": h, "low": lo, "close": c, "volume": vol}


def _broker_with_observed_bar(symbol="BTC/USD", ts="2026-01-01T10:00:00Z",
                              with_settings=False):
    """An ISOLATED paper broker: a tmp settings file (state_path under
    tmp) so the test never touches - or restores - the shared
    state/paper_state.json account."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="paper-closure-")
    cfg_path = os.path.join(tmp, "paper.json")
    with open(cfg_path, "w") as f:
        json.dump({"paper": {"enabled": True,
                             "state_path": os.path.join(
                                 tmp, "paper_state.json")}}, f)
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    broker = paper_settings.build_paper_broker(eng, config_path=cfg_path)
    broker.observe_price(symbol, 100.5, ts=ts, final=True, bar=_bar(ts),
                         source="simulator")
    return (eng, broker, cfg_path) if with_settings else (eng, broker)


# =================================================================
# C1: GET is read-only
# =================================================================

def test_c1_get_state_never_runs_the_paper_cycle(paper_env):
    """A queued order + a committed candle: repeated GETs must not fill
    anything (the v1.5 report claimed tick() ran on every state read -
    the current code must prove it does not)."""
    eng, client = paper_env
    import uuid
    coid = f"c1-read-only-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "client_order_id": coid})
    assert r.status_code == 200
    s1 = client.get("/api/paper/state").json()
    mine = [o for o in s1["orders"]
            if o.get("client_order_id") == coid]
    assert mine, "the submitted order is missing from the state"
    before = mine[-1]["status"]
    for _ in range(5):
        client.get("/api/paper/state")
    s2 = client.get("/api/paper/state").json()
    # nothing moved: same cash, same positions, same order count
    assert s2["cash"] == s1["cash"]
    assert s2["positions"] == s1["positions"]
    assert len(s2["orders"]) == len(s1["orders"])
    # the submitted order's status was NOT advanced by the GETs
    mine2 = [o for o in s2["orders"] if o.get("client_order_id") == coid]
    assert mine2[-1]["status"] == before


def test_c1_get_returns_identical_snapshots(paper_env):
    _, client = paper_env
    a = client.get("/api/paper/state").json()
    b = client.get("/api/paper/state").json()
    assert a == b


# =================================================================
# C2: the event clock - never a fill on the decision candle
# =================================================================

def test_c2_order_waits_for_a_strictly_newer_final_candle():
    eng, broker = _broker_with_observed_bar(ts="2026-01-01T10:00:00Z")
    broker.submit_intent({"symbol": "BTC/USD", "side": "buy",
                          "qty": 0.05, "origin": "manual"})
    # the SAME candle arrives again (re-delivery): never a fill
    broker.observe_price("BTC/USD", 100.5, ts="2026-01-01T10:00:00Z",
                         final=True, bar=_bar("2026-01-01T10:00:00Z"),
                         source="simulator")
    fills = broker.tick()
    assert fills == []
    assert broker.orders[[*broker.orders][-1]]["status"] == "queued"
    # a NEWER final candle fills at ITS open (next-open semantics)
    broker.observe_price("BTC/USD", 101.0, ts="2026-01-01T10:05:00Z",
                         final=True,
                         bar=_bar("2026-01-01T10:05:00Z", o=101.0,
                                  c=101.2),
                         source="simulator")
    fills = broker.tick()
    assert len(fills) == 1
    fill = fills[0]
    assert fill["bar_ts"] == "2026-01-01T10:05:00Z"
    c = broker.costs["BTC/USD"]
    ref = 101.0
    expected = ref * (1 + (c["spread_bps"] / 2.0 + c["slippage_bps"]) / 1e4)
    assert fill["exec_price"] == pytest.approx(expected)


def test_c2_a_non_final_newer_candle_never_fills():
    eng, broker = _broker_with_observed_bar(ts="2026-01-01T10:00:00Z")
    broker.submit_intent({"symbol": "BTC/USD", "side": "buy",
                          "qty": 0.05, "origin": "manual"})
    broker.observe_price("BTC/USD", 101.0, ts="2026-01-01T10:05:00Z",
                         final=False,           # provisional candle
                         bar=_bar("2026-01-01T10:05:00Z", o=101.0),
                         source="simulator")
    assert broker.tick() == []
    assert broker.orders[[*broker.orders][-1]]["status"] == "queued"


# =================================================================
# C3: POST /api/paper/tick is the explicit, non-duplicating path
# =================================================================

def test_c3_repeated_ticks_never_duplicate_fills_or_ledger():
    eng, broker = _broker_with_observed_bar(ts="2026-01-01T10:00:00Z")
    broker.submit_intent({"symbol": "BTC/USD", "side": "buy",
                          "qty": 0.05, "origin": "manual"})
    broker.observe_price("BTC/USD", 101.0, ts="2026-01-01T10:05:00Z",
                         final=True, bar=_bar("2026-01-01T10:05:00Z",
                                              o=101.0, c=101.2),
                         source="simulator")
    broker.tick()
    n_trades = len(broker.trades)
    n_audit = len(broker.audit)
    for _ in range(4):                       # same candle, repeated ticks
        broker.tick()
    assert len(broker.trades) == n_trades    # no duplicate ledger event
    assert len(broker.audit) == n_audit      # no duplicate audit noise
    assert broker.orders[[*broker.orders][-1]]["status"] == "filled"


# =================================================================
# D3: the strategy bridge is deterministic + idempotent
# =================================================================

def test_d3_remirror_and_restore_never_duplicate_the_order():
    eng, broker, cfg_path = _broker_with_observed_bar(
        ts="2026-01-01T10:00:00Z", with_settings=True)
    ex = eng.agents["execution"]
    ex.pending = {"BTC/USD": {"side": "buy", "qty": 0.04,
                             "event_id": "evt:v2|BTC/USD|1m|T1"}}
    first = paper_settings.mirror_engine_orders_to_paper(eng, broker)
    assert first["mirrored"] == 1
    strategy_orders = [o for o in broker.orders.values()
                       if o.get("origin") == "strategy"]
    assert len(strategy_orders) == 1
    # a REPLAY of the same event (restart / re-request): idempotent
    second = paper_settings.mirror_engine_orders_to_paper(eng, broker)
    assert second["mirrored"] == 0
    assert second.get("replayed", 0) == 1
    assert len([o for o in broker.orders.values()
                if o.get("origin") == "strategy"]) == 1
    # the idempotency ledger is DURABLE: restore keeps the guarantee
    # (save to the broker's own isolated state_path, then rebuild from
    # the SAME settings - build_paper_broker restores automatically)
    broker.save_state(broker.state_path)
    restored = paper_settings.build_paper_broker(eng, config_path=cfg_path)
    third = paper_settings.mirror_engine_orders_to_paper(eng, restored)
    assert third["mirrored"] == 0
    assert third.get("replayed", 0) == 1
    assert len([o for o in restored.orders.values()
                if o.get("origin") == "strategy"]) == 1


def test_d5_manual_order_respects_the_strategy_gates():
    """A manual order that would grow exposure under a TRIPPED circuit
    breaker is refused (409); the risk-reducing order still passes."""
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    eng.run_cycle()
    pf = eng.agents["portfolio"]
    pf.breaker_tripped = True          # simulate the engine breaker state
    client = TestClient(create_app(eng))
    r = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01})
    assert r.status_code == 409
    assert r.json()["error"]["reason"] == "engine_breaker_active"
    # reduce/close is NEVER blocked by the manual gate
    r2 = client.post("/api/paper/order", json={
        "symbol": "BTC/USD", "side": "buy", "qty": 0.01,
        "reduce_only": True})
    assert r2.status_code == 200
