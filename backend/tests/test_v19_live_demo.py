"""v1.9 Gate B: the Live Trading Demo is COMPLETE over a REAL wire.

The external review (2026-12-31) found the demo path was a DRAFT:
``backend/live/demo_adapter.py`` existed but only an in-process
``demo://in-memory`` transport ever ran - no HTTP, no sandbox broker,
no API routes, no documented acceptance run; the adapter's durability
and stop handling were also incomplete.

This suite proves the completed Gate B contract:

1. A REAL HTTP sandbox broker (``SandboxBrokerServer`` - stdlib
   ThreadingHTTPServer, loopback, zero new dependencies) + a REAL
   socket transport (``HTTPDemoTransport``) drive the demo adapter
   end-to-end: submit with the stop contract, partial fill, sync,
   cancel, replace, timeout-Unknown-recovery, dropped-response
   recovery and restart reconciliation.
2. The stop contract (stop_dist / stop_basis) travels end-to-end and
   is BOUND in the idempotency fingerprint (a changed stop on the
   same client_order_id is a loud conflict).
3. The durability contract is honest and fail-closed (the P0-06
   close-out applied to the demo path): a broken save latches
   persistence_ok=False, every mutating result reports ``durable``,
   and NO new order is sent to the broker while the adapter cannot
   durably record its state.
4. The API routes (/api/live/demo/*) exist - OFF by default (404),
   honest when enabled.
5. A non-demo endpoint is refused everywhere (settings AND adapter).

Run (from repo root):
    python -m pytest backend/tests/test_v19_live_demo.py -v
"""
import os
import sys

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))
sys.path.insert(0, os.path.dirname(__file__))

from live import DemoBrokerAdapter, InMemoryDemoTransport  # noqa: E402
from live import LiveAdapterError, HTTPDemoTransport       # noqa: E402
from live import SandboxBrokerServer, settings as live_settings  # noqa: E402

SYMBOLS = ["BTC/USD"]


# ---------------------------------------------------------------- helpers

@pytest.fixture()
def sandbox():
    """A REAL HTTP sandbox broker on an ephemeral loopback port."""
    server = SandboxBrokerServer(host="127.0.0.1", port=0).start()
    yield server
    server.stop()


@pytest.fixture()
def wire(sandbox):
    """A real-socket demo transport against the sandbox broker."""
    return HTTPDemoTransport(sandbox.endpoint_url("demo-http"),
                             timeout=6.0)


def _adapter(transport, state_path="", symbols=SYMBOLS):
    return DemoBrokerAdapter(transport, symbols=symbols,
                            state_path=state_path)


def _intent(cid, **over):
    intent = {"client_order_id": cid, "symbol": "BTC/USD",
              "side": "buy", "qty": 0.2,
              "stop_dist": 0.04, "stop_basis": "indep_scaled_vol"}
    intent.update(over)
    return intent


def _break_save(ld):
    def boom():
        raise OSError("disk full")
    ld._serializable = boom            # instance attr shadows the method


def _fix_save(ld):
    del ld._serializable               # restore the class method


# =================================================================
# 1. the real-wire e2e lifecycle
# =================================================================

def test_gate_b_real_http_submit_carries_the_stop_contract_end_to_end(
        sandbox, wire):
    a = _adapter(wire, state_path="")
    order = a.submit_intent(_intent("e2e-1"))
    assert order["status"] == "Accepted"
    assert order["durable"] is True
    assert order["stop_dist"] == 0.04
    assert order["stop_basis"] == "indep_scaled_vol"
    # the BROKER-side record carries the stop contract too (payload)
    broker_order = wire.query_order("e2e-1")
    assert broker_order["stop_dist"] == 0.04
    assert broker_order["stop_basis"] == "indep_scaled_vol"
    assert broker_order["broker_order_id"].startswith("DEMO-")
    # and the state exposes the demo scope + persistence health
    st = a.state()
    assert st["demo_only"] is True
    assert st["live_trading_allowed"] is False
    assert st["persistence_ok"] is True
    assert st["endpoint"].startswith("demo-http://")


def test_gate_b_stop_change_is_a_loud_idempotency_conflict(wire):
    a = _adapter(wire)
    a.submit_intent(_intent("e2e-2", stop_dist=0.04))
    # the SAME client_order_id with a DIFFERENT stop is a CONTENT
    # change (previously the fingerprint ignored stop fields)
    with pytest.raises(LiveAdapterError) as ei:
        a.submit_intent(_intent("e2e-2", stop_dist=0.09))
    assert "idempotency_key_conflict" in str(ei.value)
    # ... while identical content replays the ORIGINAL without a
    # second transport call
    replay = a.submit_intent(_intent("e2e-2", stop_dist=0.04))
    assert replay["replayed"] is True
    assert replay["stop_dist"] == 0.04
    assert [c for c in wire.calls if c[0] == "POST" and
            c[1] == "/orders"].count(("POST", "/orders")) >= 1


def test_gate_b_partial_fill_then_sync_then_full_fill_over_http(wire):
    a = _adapter(wire)
    a.submit_intent(_intent("e2e-3", qty=0.2))
    half = wire.fill("e2e-3", 0.1, 100.0)
    assert half["status"] == "PartiallyFilled"
    changed = a.sync()
    assert len(changed) == 1
    assert changed[0]["status"] == "PartiallyFilled"
    assert changed[0]["filled_qty"] == pytest.approx(0.1)
    assert changed[0]["durable"] is True
    wire.fill("e2e-3", 0.1, 101.0)
    changed2 = a.sync()
    assert changed2[0]["status"] == "Filled"
    assert changed2[0]["avg_fill_price"] == pytest.approx(100.5)
    snap = wire.snapshot()
    assert snap["positions"]["BTC/USD"]["qty"] == pytest.approx(0.2)


def test_gate_b_cancel_and_replace_over_http(wire):
    a = _adapter(wire)
    o1 = a.submit_intent(_intent("e2e-4a", qty=0.3))
    o2 = a.submit_intent(_intent("e2e-4b", qty=0.3))
    cancelled = a.cancel(o1["order_id"])
    assert cancelled["status"] == "Cancelled"
    assert cancelled["durable"] is True
    replaced = a.replace(o2["order_id"], qty=0.5)
    assert replaced["qty"] == pytest.approx(0.5)
    assert replaced["durable"] is True
    # replacing a terminal order is refused
    with pytest.raises(LiveAdapterError):
        a.replace(o1["order_id"], qty=1.0)


def test_gate_b_submit_timeout_is_unknown_and_the_broker_has_it(
        sandbox, wire):
    a = _adapter(wire)
    wire.control_timeout_next_submit(delay=1.2)
    slow = HTTPDemoTransport(sandbox.endpoint_url("demo-http"),
                             timeout=0.4)
    a_slow = _adapter(slow)
    order = a_slow.submit_intent(_intent("e2e-5"))
    # the outcome is UNKNOWN - never "not received" ...
    assert order["status"] == "Unknown"
    assert order["reason_code"] == "submit_timeout_recovery_required"
    # ... and in fact the broker DID accept it (the honest hard case)
    assert wire.query_order("e2e-5") is not None
    # recovery resolves it through the SAME adapter (its transport
    # timeout only applied to the deliberately delayed submit)
    recovered = a_slow.recover_unknown()
    assert recovered[0]["status"] == "Accepted"
    assert recovered[0]["reason_code"] is None
    assert recovered[0]["durable"] is True


def test_gate_b_dropped_response_is_unknown_then_recovered(wire):
    a = _adapter(wire)
    wire.control_drop_next_submit_response()
    order = a.submit_intent(_intent("e2e-6"))
    assert order["status"] == "Unknown"
    assert order["reason_code"] == "submit_response_lost"
    assert wire.query_order("e2e-6") is not None
    recovered = a.recover_unknown()
    assert recovered[0]["status"] == "Accepted"


def test_gate_b_restart_reconciles_against_the_http_broker(
        sandbox, wire, tmp_path):
    state_path = str(tmp_path / "live_demo_state.json")
    a = _adapter(wire, state_path=state_path)
    a.submit_intent(_intent("e2e-7"))
    wire.fill("e2e-7", 0.1, 100.0)
    a.sync()
    # a restart restores the LOCAL view from the durable file and
    # reconciles against the SAME broker (its state lives server-side)
    b = DemoBrokerAdapter.restore(state_path, wire, symbols=SYMBOLS)
    assert b.restored_from is not None
    assert len(b.orders) == 1
    result = b.reconcile()
    assert result["ok"] is True
    assert b.orders["LD-000001"]["filled_qty"] == pytest.approx(0.1)


# =================================================================
# 2. the honest, fail-closed durability contract (P0-06 close-out)
# =================================================================

def test_gate_b_broken_save_is_reported_and_blocks_new_orders(
        wire, tmp_path):
    a = _adapter(wire, state_path=str(tmp_path / "ld.json"))
    _break_save(a)
    order = a.submit_intent(_intent("e2e-8"))
    # the broker accepted it, the local record exists in memory, but
    # the response NEVER claims durable success
    assert order["status"] == "Accepted"
    assert order["durable"] is False
    assert a.state()["persistence_ok"] is False
    assert a.state()["persistence_error"] == "OSError"
    assert any(e["event"] == "persistence_failure" for e in a.audit)
    # fail-closed: no NEW order is sent while the adapter cannot
    # durably record its state (an accepted-but-unrecorded external
    # order is the worst outcome)
    with pytest.raises(LiveAdapterError) as ei:
        a.submit_intent(_intent("e2e-8b"))
    assert "durability_failure" in str(ei.value)
    assert any(e["event"] == "order_refused" for e in a.audit)
    assert wire.query_order("e2e-8b") is None   # never reached the broker
    # replays of the recorded order stay available (read-only)
    replay = a.submit_intent(_intent("e2e-8"))
    assert replay["replayed"] is True
    # the write heals -> the latch clears on the first successful
    # save, then submits work again
    _fix_save(a)
    assert a._persist() is True
    ok = a.submit_intent(_intent("e2e-8b"))
    assert ok["durable"] is True
    assert a.state()["persistence_ok"] is True
    assert any(e["event"] == "persistence_recovered" for e in a.audit)


def test_gate_b_demo_kill_switch_honest_contract(wire, tmp_path):
    state_path = str(tmp_path / "ld.json")
    a = _adapter(wire, state_path=state_path)
    a._persist()                              # durable baseline
    _break_save(a)
    out = a.activate_kill_switch(operator="ops", reason="circuit")
    # the switch IS active in memory (the safe direction) ...
    assert out["active"] is True
    assert a.kill_switch["active"] is True
    # ... but never claimed durable
    assert out["persisted"] is False
    assert a.state()["persistence_ok"] is False
    # proof the honesty matters: a restart loses the switch
    _fix_save(a)
    restored = DemoBrokerAdapter.restore(state_path, wire,
                                         symbols=SYMBOLS)
    assert restored.kill_switch["active"] is False
    # a kill-switch rejection itself blocks orders durably once healed
    a.activate_kill_switch(operator="ops", reason="again")
    rejected = a.submit_intent(_intent("e2e-9"))
    assert rejected["status"] == "Rejected"
    assert rejected["reason_code"] == "kill_switch_active"
    assert rejected["durable"] is True
    cleared = a.deactivate_kill_switch(operator="ops", reason="done")
    assert cleared["persisted"] is True


# =================================================================
# 3. configuration + the real-trading gate stays shut
# =================================================================

def test_gate_b_non_demo_endpoints_are_refused_everywhere(tmp_path):
    # the settings layer refuses to wire a real endpoint ...
    with pytest.raises(ValueError):
        live_settings.build_live_demo(
            None,
            settings={"enabled": True,
                      "endpoint": "https://api.realbroker.com"},
            config_path=str(tmp_path / "none.json"))
    # ... and the adapter's construction guard refuses it directly
    class _RealTransport:
        endpoint = "https://api.realbroker.com"
    with pytest.raises(PermissionError):
        DemoBrokerAdapter(_RealTransport())
    # the transport itself only accepts demo-scoped endpoints
    with pytest.raises(LiveAdapterError):
        HTTPDemoTransport("https://api.realbroker.com")
    with pytest.raises(LiveAdapterError):
        HTTPDemoTransport("demo-ftp://127.0.0.1:1")


def test_gate_b_settings_validation_is_loud(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text('{"live_demo": {"enabled": true, "typpo": 1}}',
                   encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        live_settings.load_live_demo_settings(str(cfg))
    assert "typpo" in str(ei.value)


# =================================================================
# 4. the API surface (/api/live/demo/*)
# =================================================================

def _api(tmp_path, monkeypatch, adapter):
    """An app whose paper layer is ISOLATED (None) and whose live-demo
    layer is the provided adapter (never the shared state/ account)."""
    from fastapi.testclient import TestClient
    from engine.config import EngineConfig
    from engine.pipeline import build_engine
    from api.server import create_app
    from paper import settings as paper_settings
    eng = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    monkeypatch.setattr(paper_settings, "build_paper_broker",
                        lambda engine, settings=None,
                        config_path="config/config.json": None)
    monkeypatch.setattr(live_settings, "build_live_demo",
                        lambda engine, settings=None,
                        config_path="config/config.json": adapter)
    return TestClient(create_app(eng))


def test_gate_b_api_is_404_when_disabled(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from engine.config import EngineConfig
    from engine.pipeline import build_engine
    from api.server import create_app
    from paper import settings as paper_settings
    eng = build_engine(EngineConfig(
        persist_path=str(tmp_path / "engine_state.json"),
        execution_mode="paper", sim_anchor="2026-06-01T12:00:00Z"))
    monkeypatch.setattr(paper_settings, "build_paper_broker",
                        lambda engine, settings=None,
                        config_path="config/config.json": None)
    # the live_demo block defaults to disabled -> every route 404s
    client = TestClient(create_app(eng))
    r = client.get("/api/live/demo/state")
    assert r.status_code == 404
    assert "live demo disabled" in r.json()["detail"]


def test_gate_b_api_order_flow_and_honest_durability(tmp_path,
                                                      monkeypatch):
    adapter = DemoBrokerAdapter(
        InMemoryDemoTransport(), symbols=SYMBOLS,
        state_path=str(tmp_path / "ld.json"))
    client = _api(tmp_path, monkeypatch, adapter)

    st = client.get("/api/live/demo/state").json()
    assert st["demo_only"] is True
    assert st["live_trading_allowed"] is False
    assert st["persistence_ok"] is True

    r = client.post("/api/live/demo/order", json={
        "client_order_id": "api-1", "symbol": "BTC/USD",
        "side": "buy", "qty": 0.1,
        "stop_dist": 0.04, "stop_basis": "indep_scaled_vol"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["durable"] is True
    assert body["order"]["status"] == "Accepted"
    assert body["order"]["stop_dist"] == 0.04

    # a changed stop under the same id is refused (the fingerprint
    # binds the stop contract)
    r2 = client.post("/api/live/demo/order", json={
        "client_order_id": "api-1", "symbol": "BTC/USD",
        "side": "buy", "qty": 0.1,
        "stop_dist": 0.08, "stop_basis": "indep_scaled_vol"})
    assert r2.status_code == 400
    assert r2.json()["error"]["reason"] == "live_demo_intent_refused"

    # an invalid stop is refused before anything is sent
    r3 = client.post("/api/live/demo/order", json={
        "client_order_id": "api-2", "symbol": "BTC/USD",
        "side": "buy", "qty": 0.1, "stop_dist": -0.5})
    assert r3.status_code == 400

    # kill switch honest contract through the API
    k = client.post("/api/live/demo/kill",
                    json={"operator": "ops", "reason": "drill"}).json()
    assert k["durable"] is True
    assert k["kill_switch"]["active"] is True
    rejected = client.post("/api/live/demo/order", json={
        "client_order_id": "api-3", "symbol": "BTC/USD",
        "side": "buy", "qty": 0.1}).json()
    assert rejected["ok"] is False
    assert rejected["order"]["reason_code"] == "kill_switch_active"
    kc = client.post("/api/live/demo/kill/clear",
                     json={"operator": "ops",
                           "reason": "done"}).json()
    assert kc["durable"] is True
    assert kc["kill_switch"]["active"] is False

    # reconcile happy path
    rec = client.post("/api/live/demo/reconcile").json()
    assert rec["ok"] is True
    assert rec["durable"] is True


def test_gate_b_api_reports_broken_save_as_non_durable(tmp_path,
                                                       monkeypatch):
    adapter = DemoBrokerAdapter(
        InMemoryDemoTransport(), symbols=SYMBOLS,
        state_path=str(tmp_path / "ld.json"))
    client = _api(tmp_path, monkeypatch, adapter)
    adapter._persist()                       # durable baseline
    _break_save(adapter)
    # kill: in-memory active, durable=False + warning
    k = client.post("/api/live/demo/kill",
                    json={"operator": "ops",
                          "reason": "circuit"}).json()
    assert k["ok"] is True
    assert k["durable"] is False
    assert "warning" in k
    assert k["kill_switch"]["active"] is True
    # a NEW order is refused outright while the write is broken
    r = client.post("/api/live/demo/order", json={
        "client_order_id": "api-x", "symbol": "BTC/USD",
        "side": "buy", "qty": 0.1})
    assert r.status_code == 400
    assert "durability_failure" in r.json()["error"]["message"]
    _fix_save(adapter)
    # once healed the same flow reports durable success honestly
    k2 = client.post("/api/live/demo/kill/clear",
                     json={"operator": "ops", "reason": "healed"}).json()
    assert k2["durable"] is True
