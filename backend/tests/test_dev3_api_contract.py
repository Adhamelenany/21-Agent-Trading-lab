"""Developer 3 test suite (spec P0-2 / P1-2): the hardened API contract.

Integration tests with a REAL engine (TestClient + create_app) proving
that what the frontend sends matches the actual FastAPI contract:

- the unified error envelope {detail, error:{code, reason, message}}
  on every refused request;
- STRICT validation: out-of-range values rejected with the allowed
  range (never silently clamped), unknown sources/modes refused;
- run identity: backtest/research runs carry run_id + state machine
  (running/busy/completed/failed) + config identity, and a status read
  can never present an old result as the current run's;
- paper endpoints: state/order/kill/reconcile/audit + idempotency;
- security: api_key enforcement on POST, 401 with the envelope; the
  network-exposure guard refuses non-loopback hosts without a key.

Run (from repo root):  python -m pytest backend/tests/test_dev3_api_contract.py -v
"""
import json
import os
import sys
import time

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

from api.server import create_app, validate_network_exposure  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402


@pytest.fixture(scope="module")
def client():
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    return TestClient(create_app(eng))


# ----------------------------------------------------------------------
# unified error envelope
# ----------------------------------------------------------------------
def test_error_envelope_on_invalid_cycles(client):
    r = client.post("/api/cycles/0")
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["code"] == "invalid_value"
    assert body["error"]["reason"] == "cycles_out_of_range"
    assert "between 1 and 500" in body["error"]["message"]


def test_error_envelope_on_out_of_range_bars(client):
    r = client.post("/api/backtest", json={"bars": 10})
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "bars_out_of_range"


def test_error_envelope_on_unknown_source(client):
    r = client.post("/api/config", json={"source": "oracle"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "http_400"


def test_error_envelope_on_unknown_research_mode(client):
    r = client.post("/api/research/not_a_mode")
    assert r.status_code == 400
    # legacy detail kept for existing consumers (mode contract 5.8)
    d = r.json()["detail"]
    assert "not_a_mode" in d["error"] and "research_suite" in d["known_modes"]
    assert r.json()["error"]["code"] == "http_400"


def test_valid_in_range_values_still_work(client):
    r = client.post("/api/cycles/2")
    assert r.status_code == 200 and r.json()["ok"] is True


# ----------------------------------------------------------------------
# run identity (spec P0-2)
# ----------------------------------------------------------------------
def test_backtest_run_id_and_state_machine(client):
    r = client.post("/api/backtest", json={"bars": 150, "modes": ["replay"]})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["run_id"]
    assert body["state"] == "running"
    # a second start while running is refused and labelled busy
    r2 = client.post("/api/backtest", json={"bars": 150})
    assert r2.json()["ok"] is False
    assert r2.json()["state"] == "busy"
    # wait for completion, then the status carries run identity
    for _ in range(120):
        st = client.get("/api/backtest/status").json()
        if not st["running"]:
            break
        time.sleep(1)
    assert st["state"] in ("completed", "failed")
    run = st["run"]
    assert run["run_id"] == body["run_id"]
    assert run["started_at"] and run["finished_at"]
    ident = run["config_identity"]
    assert ident["bars"] == 150
    assert ident["semantics_version"]
    assert ident["execution_mode"] == "paper"
    # the result block carries its own sample identity (never unlabeled)
    assert st["result"]["semantics_version"] == ident["semantics_version"]
    assert st["result"]["sample_bars"] == 150


def test_research_run_id(client):
    r = client.post("/api/research/monte_carlo")
    assert r.status_code == 200
    assert r.json()["run_id"] and r.json()["state"] == "running"
    for _ in range(120):
        st = client.get("/api/research/status").json()
        if not st["running"]:
            break
        time.sleep(1)
    assert st["state"] in ("completed", "failed", "busy")
    if st.get("run"):
        assert st["run"]["kind"] == "research"


# ----------------------------------------------------------------------
# paper endpoints (spec P1-1) through the real API
# ----------------------------------------------------------------------
def test_paper_state_contract(client):
    p = client.get("/api/paper/state").json()
    assert p["paper_only"] is True
    assert p["mode"] == "paper"
    for key in ("cash", "equity", "positions", "orders", "kill_switch",
                "reconciliation", "open_orders", "last_price"):
        assert key in p


def test_paper_order_reject_then_fill_via_api(tmp_path, monkeypatch):
    # v1.6-closure: an ISOLATED paper account (tmp state file) - the
    # shared module client persists to the repo state dir and a replayed
    # client id from an earlier run would shadow this test's outcome.
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text(json.dumps(
        {"paper": {"state_path": str(tmp_path / "paper_state.json"),
                   "enabled": True, "order_ttl_sec": 600.0,
                   "max_price_age_sec": 600.0}}))
    monkeypatch.chdir(tmp_path)
    client = TestClient(create_app(eng))
    client.post("/api/cycles/1")
    client.post("/api/paper/tick")            # feed committed candles
    sym = "BTC/USD"
    # an oversized entry is refused with a reason code, not a 500
    r = client.post("/api/paper/order",
                    json={"symbol": sym, "side": "buy", "qty": 999})
    assert r.status_code == 200
    assert r.json()["order"]["reason_code"] in (
        "position_cap_exceeded", "no_valid_price_data",
        "gross_exposure_cap_exceeded", "session_order_budget_exhausted")
    # a valid order queues; the fill happens on a NEWER candle via the
    # explicit processing path (C2 event clock - C1 read-only GET)
    r2 = client.post("/api/paper/order",
                     json={"symbol": sym, "side": "buy", "qty": 0.001,
                           "client_order_id": "api-1"})
    assert r2.json()["order"]["status"] == "queued"
    client.post("/api/cycles/1")             # a newer candle is committed
    client.post("/api/paper/tick")            # the explicit fill path
    p = client.get("/api/paper/state").json()
    assert "BTC/USD" in p["positions"]
    # replaying the same client_order_id returns the ORIGINAL outcome
    r3 = client.post("/api/paper/order",
                     json={"symbol": sym, "side": "buy", "qty": 0.001,
                           "client_order_id": "api-1"})
    assert r3.json()["order"]["status"] == "filled"
    assert len([t for t in r3.json()["state"]["orders"]
                if t["client_order_id"] == "api-1"]) == 1


def test_paper_invalid_intent_is_400_with_envelope(client):
    r = client.post("/api/paper/order",
                    json={"symbol": "NOPE", "side": "buy", "qty": 1})
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "paper_intent_refused"


def test_paper_kill_and_reconcile_and_audit(client):
    k = client.post("/api/paper/kill",
                    json={"operator": "t", "reason": "test"})
    assert k.json()["kill_switch"]["active"] is True
    rec = client.post("/api/paper/reconcile").json()
    assert rec["ok"] is True
    a = client.get("/api/paper/audit").json()
    assert a["count"] > 0
    assert any(e["event"] == "kill_switch_activated" for e in a["audit"])
    kc = client.post("/api/paper/kill/clear",
                     json={"operator": "t", "reason": "done"})
    assert kc.json()["kill_switch"]["active"] is False


# ----------------------------------------------------------------------
# security (spec P1-2)
# ----------------------------------------------------------------------
def test_api_key_enforcement_with_envelope():
    eng = build_engine(EngineConfig(persist_path="", api_key="secret123"))
    c = TestClient(create_app(eng))
    # SEC-01: GET /api/health is public (returns minimal info when auth enabled)
    assert c.get("/api/health").status_code == 200   # GET stays open
    h = c.get("/api/health").json()
    assert h["status"] in ("healthy", "degraded", "critical")
    assert "public" in h  # marked public when auth enabled
    # SEC-01: other GET endpoints require auth when key is set
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/paper/state").status_code == 401
    # POST requires auth
    assert c.post("/api/cycles/1").status_code == 401
    assert c.post("/api/cycles/1").json()["error"]["code"] == "unauthorized"
    wrong = c.post("/api/cycles/1", headers={"X-API-Key": "nope"})
    assert wrong.status_code == 401
    ok = c.post("/api/cycles/1", headers={"X-API-Key": "secret123"})
    assert ok.status_code == 200
    # Authenticated GET works with correct key
    s = c.get("/api/state", headers={"X-API-Key": "secret123"})
    assert s.status_code == 200
    p = c.get("/api/paper/state", headers={"X-API-Key": "secret123"})
    assert p.status_code == 200


def test_network_exposure_guard():
    # loopback + no key: fine (trusted local process by default)
    assert validate_network_exposure(EngineConfig(api_host="127.0.0.1")) is None
    # non-loopback without a key: REFUSED startup
    problem = validate_network_exposure(EngineConfig(api_host="0.0.0.0"))
    assert problem and "api_key" in problem
    # non-loopback WITH a key: allowed
    assert validate_network_exposure(
        EngineConfig(api_host="0.0.0.0", api_key="k")) is None
    # and the app factory enforces it
    with pytest.raises(RuntimeError):
        create_app(build_engine(EngineConfig(persist_path="",
                                             api_host="0.0.0.0")))


def test_health_derived_contract(client):
    h = client.get("/api/health").json()
    assert h["status"] in ("healthy", "degraded", "critical")
    assert "reason_codes" in h and "entries_allowed" in h
    # no secrets in the health payload
    assert "api_key" not in str(h)


def test_state_snapshot_has_operational_truth_fields(client):
    s = client.get("/api/state").json()
    for key in ("source", "execution_mode", "semantics_version", "mode",
                "health", "data_quality_states", "pending_orders"):
        assert key in s
    # every agent carries telemetry_kind so the UI cannot present an
    # aborted attempt as a committed decision
    for a in s["agents"]:
        assert a["telemetry_kind"] == "attempt"
