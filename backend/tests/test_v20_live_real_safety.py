"""The Live Trading REAL safety closure (v2.0, Gate F).

The v1.9 post-merge engineering review found four P0 gaps between a
green 811-test tree and a real-money-ready execution path. This suite
pins each close-out:

- RS-D*  (review P0-1) DURABLE STATE IS NOT OPTIONAL: the real
         adapter refuses to CONSTRUCT without a state path, the
         config refuses to load with an empty one, and ARMING proves
         the path with a real write->read-back round trip BEFORE the
         adapter can ever become armed;
- RS-L*  (review P0-3) THE INSECURE HARNESS BOUNDARY IS IN THE CODE:
         a declared plain-http real endpoint must resolve to loopback
         (localhost / 127.x / ::1) at BOTH the transport and the
         config layer - `allow_insecure_http` can never ship the
         credential headers across an unencrypted network hop;
- RS-R*  (review P0-2) NO REAL ORDER BYPASSES THE RISK GATE: every
         config-built real adapter carries a wired
         RealOrderRiskGate - the engine breaker, the session rule,
         the Data Quality entry contract, the account's own exposure
         limits (qty / open orders / net position / notional with a
         price PROOF) apply to EVERY order from EVERY surface, and
         the REST refusal carries the full decision;
- RS-A*  (review P0-5) ARMING VERIFIES THE ACCOUNT: the broker must
         answer a well-formed account block; a declared
         `expect_account_id` must MATCH the broker-reported identity;
         an equity floor is enforced; a dead broker cannot be armed;
- RS-S*  (review P0-4) THE STOP LIFECYCLE IS EXECUTED, NOT JUST
         CARRIED: the sandbox broker ANCHORS the protective stop on
         the position at fill time and the `POST /prices` tick
         evaluates and EXECUTES triggered stops over the real wire -
         conservative fills, at-most-once, auditable order records;
- RS-G*  the governance facts: the new limits are loud-typed config
         keys and the real state() reports the gate honestly.

Run (from repo root):
    python -m pytest backend/tests/test_v20_live_real_safety.py -v
"""
import json
import os
import sys

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

import httpx  # noqa: E402
import paper.adapter  # noqa: E402
from api.server import create_app  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from live import (ARM_PHRASE, LiveAdapterError,  # noqa: E402
                  RealBrokerAdapter, RealHTTPTransport,
                  RealOrderRiskGate, REQUIRED_ACKNOWLEDGEMENT,
                  SandboxBrokerServer)
from live import settings as live_settings  # noqa: E402

ACK = REQUIRED_ACKNOWLEDGEMENT
SYM = "BTC/USD"


@pytest.fixture(autouse=True)
def _clean_real_registry():
    yield
    paper.adapter.ADAPTER_REGISTRY.pop("live_real", None)


@pytest.fixture
def sandbox():
    srv = SandboxBrokerServer()
    srv.start()
    yield srv
    try:
        srv.stop()
    except Exception:  # noqa: BLE001 - a test may already have stopped it
        pass


@pytest.fixture
def flipped(monkeypatch):
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", True)


@pytest.fixture
def engine():
    e = build_engine(EngineConfig(persist_path="", symbols=[SYM],
                                  bar_minutes=1.0))
    # the deterministic, proven-eligible data-quality contract the
    # risk gate requires (crypto = session always open)
    e.agents["data_quality"].last_contracts[SYM] = {
        "mark_eligible": True, "entry_eligible": True}
    return e


def _transport(sandbox, **over):
    kw = dict(api_key="k-test", api_secret="s-test",
              allow_insecure_http=True)
    kw.update(over)
    return RealHTTPTransport(sandbox.endpoint_url("http"), **kw)


def _order(cid="rs-1", **over):
    body = {"client_order_id": cid, "symbol": SYM, "side": "buy",
            "qty": 0.5, "order_type": "limit", "limit_price": 20000.0,
            "stop_dist": 0.02, "stop_basis": "dsl_stop_ratio"}
    body.update(over)
    return body


def _real_settings(sandbox, tmp_path, **over):
    """The full config a real adapter may be built from."""
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": sandbox.endpoint_url("http"),
                "allow_insecure_http": True,
                "state_path": str(tmp_path / "real.json"),
                "symbols": [SYM], "account_id": "live-real",
                "max_open_orders": 10, "max_order_qty": 1.0,
                "max_net_position_qty": 2.0,
                "max_order_notional": 25000.0}
    settings.update(over)
    return settings


@pytest.fixture
def gated(sandbox, engine, flipped, monkeypatch, tmp_path):
    """A REAL adapter built through the OFFICIAL config path - the risk
    gate is wired by build_live_real itself (the review's point: the
    gate is not optional wiring the client could skip)."""
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k-test")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s-test")
    adapter = live_settings.build_live_real(
        engine, settings=_real_settings(sandbox, tmp_path))
    adapter.arm(operator="op", reason="gate F acceptance",
                confirm=ARM_PHRASE)
    return adapter


def _gated_direct(sandbox, engine, armed_adapter, limits=None):
    """Wire the gate onto a directly-constructed adapter (unit-level
    control of the engine facts)."""
    armed_adapter.risk_gate = RealOrderRiskGate(engine, armed_adapter,
                                                limits=limits)
    return armed_adapter


# ======================================================================
# RS-D: durable state is not optional (review P0-1)
# ======================================================================
def test_rs_d01_the_real_adapter_refuses_an_empty_state_path(
        sandbox, flipped, monkeypatch):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    with pytest.raises(LiveAdapterError) as exc:
        RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                          state_path="")
    assert "durable_state_path_required" in str(exc.value)
    with pytest.raises(LiveAdapterError) as exc:
        RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                          state_path="   ")
    assert "durable_state_path_required" in str(exc.value)


def test_rs_d02_build_refuses_an_empty_state_path(sandbox, engine,
                                                  flipped, monkeypatch,
                                                  tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = _real_settings(sandbox, tmp_path, state_path="")
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(engine, settings=settings)
    assert "durable state path" in str(exc.value)


def test_rs_d03_config_refuses_an_empty_state_path(tmp_path,
                                                   monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("config", exist_ok=True)
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump({"live_real": {"enabled": True,
                                 "state_path": ""}}, fh)
    with pytest.raises(ValueError) as exc:
        live_settings.load_live_real_settings()
    assert "durable state path" in str(exc.value)


def test_rs_d04_arming_proves_the_state_path_before_arming(
        sandbox, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"))
    sp = str(tmp_path / "blocked")       # a DIRECTORY - writes fail
    os.makedirs(sp, exist_ok=True)
    adapter.state_path = sp
    with pytest.raises(LiveAdapterError) as exc:
        adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert "durability_probe_failed" in str(exc.value)
    assert adapter.armed is False        # the probe gates the arming
    assert any(e["event"] == "arm_refused_durability_probe"
               for e in adapter.audit)


def test_rs_d05_a_good_arming_writes_a_readable_state_file(
        gated, tmp_path):
    assert gated.armed is True
    sp = gated.state_path
    with open(sp, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["schema_version"] == 1
    assert any(e["event"] == "durability_probe_passed"
               for e in gated.audit)
    # the arming payload carries the verified account (never a secret)
    assert gated.state()["arming"]["verified_account"]["account_id"] \
        == "sandbox-account"


# ======================================================================
# RS-L: the insecure harness boundary is IN THE CODE (review P0-3)
# ======================================================================
def test_rs_l01_declared_loopback_http_is_accepted(sandbox):
    t = _transport(sandbox)
    assert t.allow_insecure_http is True


def test_rs_l02_localhost_by_name_is_loopback(sandbox):
    url = sandbox.endpoint_url("http").replace("127.0.0.1", "localhost")
    t = RealHTTPTransport(url, api_key="k", api_secret="s",
                          allow_insecure_http=True)
    assert t.endpoint.startswith("http://localhost")


def test_rs_l03_a_remote_http_endpoint_is_refused_even_when_declared():
    with pytest.raises(LiveAdapterError) as exc:
        RealHTTPTransport("http://broker.example.com:443",
                          api_key="k", api_secret="s",
                          allow_insecure_http=True)
    assert "LOCAL loopback" in str(exc.value)


def test_rs_l04_a_private_lan_address_is_not_loopback():
    with pytest.raises(LiveAdapterError):
        RealHTTPTransport("http://10.0.0.5:8787",
                          allow_insecure_http=True)


def test_rs_l05_build_refuses_a_remote_declared_http_endpoint(
        sandbox, engine, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = _real_settings(sandbox, tmp_path,
                              endpoint="http://broker.example.com:443")
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(engine, settings=settings)
    assert "loopback" in str(exc.value)


def test_rs_l06_https_never_needs_the_insecure_declaration():
    t = RealHTTPTransport("https://broker.example.com",
                          api_key="k", api_secret="s")
    assert t.endpoint.startswith("https://")
    assert t.allow_insecure_http is False


def test_rs_l07_the_config_layer_and_the_transport_agree(
        sandbox, engine, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = _real_settings(
        sandbox, tmp_path,
        endpoint="http://192.168.1.20:8787")
    with pytest.raises(ValueError):
        live_settings.build_live_real(engine, settings=settings)


# ======================================================================
# RS-R: no real order bypasses the risk gate (review P0-2)
# ======================================================================
def test_rs_r01_build_wires_the_gate_into_every_real_adapter(gated):
    assert gated.risk_gate is not None
    assert gated.state()["risk_gated"] is True
    assert isinstance(gated.risk_gate, RealOrderRiskGate)


def test_rs_r02_the_engine_breaker_refuses_real_orders(
        gated, engine, sandbox):
    engine.agents["portfolio"].breaker_tripped = True
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order())
    assert "risk_refused: engine_breaker_active" in str(exc.value)
    # nothing reached the broker, and the refusal is audited
    assert len(sandbox._engine.orders) == 0
    decisions = [e for e in gated.audit
                 if e["event"] == "real_risk_decision"]
    assert decisions[-1]["approved"] is False
    assert decisions[-1]["reason_code"] == "engine_breaker_active"


def test_rs_r03_an_unknown_session_class_refuses_real_orders(
        sandbox, engine, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    # a symbol the engine has NO class template for - the session is
    # UNKNOWN, never treated as open (the documented rule)
    adapter = live_settings.build_live_real(
        engine, settings=_real_settings(sandbox, tmp_path))
    adapter.arm(operator="op", confirm=ARM_PHRASE)
    engine.config.symbol_class[SYM] = "not-a-known-class"
    with pytest.raises(LiveAdapterError) as exc:
        adapter.submit_intent(_order(symbol=SYM))
    assert "session_unknown" in str(exc.value)


def test_rs_r04_the_data_quality_entry_contract_gates_real_orders(
        gated, engine):
    engine.agents["data_quality"].last_contracts.pop(SYM, None)
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order())
    assert "dq_contract_missing" in str(exc.value)
    engine.agents["data_quality"].last_contracts[SYM] = {
        "mark_eligible": False, "entry_eligible": True}
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order("rs-2"))
    assert "dq_not_eligible" in str(exc.value)
    engine.agents["data_quality"].last_contracts[SYM] = {
        "mark_eligible": True, "entry_eligible": False}
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order("rs-3"))
    assert "dq_entry_not_eligible" in str(exc.value)


def test_rs_r05_the_per_order_qty_cap(gated):
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order(qty=1.5, limit_price=10000.0))
    assert "order_qty_exceeds_limit" in str(exc.value)
    assert len(gated.orders) == 0


def test_rs_r06_the_net_position_cap(gated):
    # the adapter's own durable book already holds a filled +1.5
    gated.orders["LD-000001"] = {
        "order_id": "LD-000001", "client_order_id": "old", "symbol": SYM,
        "side": "buy", "qty": 1.5, "filled_qty": 1.5,
        "avg_fill_price": 20000.0, "status": "Filled",
        "order_type": "limit", "limit_price": None,
        "stop_dist": None, "stop_basis": None, "fills": []}
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order(qty=1.0))
    assert "net_position_exceeds_limit" in str(exc.value)


def test_rs_r07_the_open_orders_cap(gated):
    for i in range(10):
        gated.orders[f"LD-X{i:03d}"] = {
            "order_id": f"LD-X{i:03d}", "client_order_id": f"c{i}",
            "symbol": SYM, "side": "buy", "qty": 0.1, "filled_qty": 0.0,
            "avg_fill_price": 0.0, "status": "Accepted",
            "order_type": "limit", "limit_price": 20000.0,
            "stop_dist": None, "stop_basis": None, "fills": []}
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order(qty=0.1))
    assert "open_orders_limit" in str(exc.value)


def test_rs_r08_a_market_order_with_no_price_proof_is_refused(gated):
    # no limit price, and no broker-reported fill yet -> the notional
    # cannot even be BOUNDED -> fail-closed refusal
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order(order_type="market", limit_price=None))
    assert "no_price_proof" in str(exc.value)


def test_rs_r09_the_notional_cap_uses_the_price_proof(gated):
    with pytest.raises(LiveAdapterError) as exc:
        gated.submit_intent(_order(qty=1.0, limit_price=49000.0))
    assert "notional_exceeds_limit" in str(exc.value)
    # within the cap the SAME order shape passes end to end
    out = gated.submit_intent(_order(qty=1.0, limit_price=20000.0))
    assert out["status"] in ("Accepted", "Created", "Submitted")


def test_rs_r10_a_fill_price_is_an_honest_price_proof(gated, sandbox):
    first = gated.submit_intent(_order(qty=0.5, limit_price=20000.0))
    # the broker fills it over the wire -> the adapter's book now
    # carries a broker-reported execution price
    httpx.post(f"{sandbox.endpoint_url('http')}/orders/"
               f"{first['client_order_id']}/fill",
               json={"qty": 0.5, "price": 20000.0}, timeout=5.0)
    gated.sync()
    # a MARKET order can now be bounded by the reported fill price
    out = gated.submit_intent(_order("rs-m", order_type="market",
                                     limit_price=None, qty=0.5))
    assert out["status"] in ("Accepted", "Created", "Submitted")


def test_rs_r11_reduce_only_is_never_blocked(gated, engine):
    engine.agents["portfolio"].breaker_tripped = True
    engine.agents["data_quality"].last_contracts.pop(SYM, None)
    out = gated.submit_intent(_order("rs-reduce", reduce_only=True,
                                     qty=0.25))
    assert out["status"] in ("Accepted", "Created", "Submitted")


def test_rs_r12_a_replay_is_read_only_and_not_re_gated(gated, engine):
    first = gated.submit_intent(_order())
    engine.agents["portfolio"].breaker_tripped = True   # gates change
    replay = gated.submit_intent(_order())
    assert replay.get("replayed") is True
    assert replay["order_id"] == first["order_id"]


def test_rs_r13_the_rest_refusal_carries_the_decision(
        sandbox, engine, flipped, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    os.makedirs("config", exist_ok=True)
    cfg = {"source": "simulator", "symbols": [SYM], "bar_minutes": 1,
           "symbol_class": {SYM: "crypto"}, "persist_path": "",
           "live_real": _real_settings(sandbox, tmp_path)}
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    app = create_app(engine)
    c = TestClient(app)
    r = c.post("/api/live/real/arm",
               json={"operator": "op", "reason": "t",
                     "confirm": ARM_PHRASE})
    assert r.status_code == 200
    engine.agents["portfolio"].breaker_tripped = True
    r = c.post("/api/live/real/order", json=_order())
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "risk_refused"
    assert err["risk_decision"]["approved"] is False
    assert err["risk_decision"]["reason_code"] == "engine_breaker_active"
    assert "exposure limits" in err["message"]


def test_rs_r14_an_engine_that_cannot_speak_is_a_refusal(
        sandbox, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"))
    adapter.arm(operator="op", confirm=ARM_PHRASE)
    _gated_direct(sandbox, None, adapter)   # engine = None
    with pytest.raises(LiveAdapterError) as exc:
        adapter.submit_intent(_order())
    assert "engine_unavailable" in str(exc.value)


# ======================================================================
# RS-A: arming verifies the account (review P0-5)
# ======================================================================
def test_rs_a01_a_dead_broker_cannot_be_armed(sandbox, flipped,
                                              monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    url = sandbox.endpoint_url("http")
    adapter = RealBrokerAdapter(RealHTTPTransport(url, api_key="k",
                                                  api_secret="s",
                                                  allow_insecure_http=True),
                                symbols=[SYM],
                                state_path=str(tmp_path / "r.json"))
    sandbox.stop()                     # the broker endpoint dies
    with pytest.raises(LiveAdapterError) as exc:
        adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert "account_verification_failed" in str(exc.value)
    assert adapter.armed is False


def test_rs_a02_a_live_account_is_verified_at_arming(sandbox, flipped,
                                                     monkeypatch,
                                                     tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"))
    out = adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert out["armed"] is True
    assert out["verified_account"]["account_id"] == "sandbox-account"
    assert out["verified_account"]["equity"] == 100000.0
    assert any(e["event"] == "account_verified"
               for e in adapter.audit)


def test_rs_a03_an_identity_mismatch_refuses_arming(sandbox, flipped,
                                                   monkeypatch,
                                                   tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"),
                                expect_account_id="my-broker-account")
    with pytest.raises(LiveAdapterError) as exc:
        adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert "account_verification_failed" in str(exc.value)
    assert "my-broker-account" in str(exc.value)
    assert any(e["reason_code"] == "account_identity_mismatch"
               for e in adapter.audit)


def test_rs_a04_a_declared_matching_identity_arms(sandbox, flipped,
                                                  monkeypatch,
                                                  tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"),
                                expect_account_id="sandbox-account")
    out = adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert out["armed"] is True


def test_rs_a05_a_malformed_account_block_refuses_arming(
        flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")

    class _BrokenAccountTransport:
        """A real-shaped endpoint whose broker reports NO usable
        account identity (the malformed-block refusal)."""
        endpoint = "https://broker.example.com"
        allow_insecure_http = False

        def snapshot(self):
            return {"account": {"account_id": "",
                                "currency": "USD",
                                "equity": 100000.0},
                    "orders": {}, "positions": {}, "fills": []}

    adapter = RealBrokerAdapter(_BrokenAccountTransport(), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"))
    with pytest.raises(LiveAdapterError) as exc:
        adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert "account_verification_failed" in str(exc.value)
    assert any(e["reason_code"] == "malformed_account_block"
               for e in adapter.audit)


def test_rs_a06_an_equity_floor_is_enforced(sandbox, flipped,
                                            monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                                state_path=str(tmp_path / "r.json"),
                                min_account_equity=250000.0)
    with pytest.raises(LiveAdapterError) as exc:
        adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert "below the configured minimum" in str(exc.value)
    assert any(e["reason_code"] == "account_equity_below_minimum"
               for e in adapter.audit)


def test_rs_a07_build_wires_the_account_expectations(
        sandbox, engine, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    adapter = live_settings.build_live_real(
        engine, settings=_real_settings(sandbox, tmp_path,
                                        expect_account_id="sandbox-account",
                                        min_account_equity=50000.0))
    assert adapter.expect_account_id == "sandbox-account"
    assert adapter.min_account_equity == 50000.0
    out = adapter.arm(operator="op", confirm=ARM_PHRASE)
    assert out["armed"] is True       # the declared facts all match


# ======================================================================
# RS-S: the stop lifecycle is EXECUTED, not just carried (review P0-4)
# ======================================================================
def _submit_and_fill(sandbox, body=None):
    """Submit a stop-carrying order over the REAL wire and fill it."""
    body = body or _order()
    r = httpx.post(f"{sandbox.endpoint_url('http')}/orders",
                   json=body, timeout=5.0)
    assert r.status_code == 200, r.text
    cid = body["client_order_id"]
    fr = httpx.post(f"{sandbox.endpoint_url('http')}/orders/{cid}/fill",
                    json={"qty": body["qty"], "price": 20000.0},
                    timeout=5.0)
    assert fr.status_code == 200, fr.text
    return body


def test_rs_s01_a_fill_anchors_the_broker_side_stop(sandbox):
    body = _submit_and_fill(sandbox)
    snap = sandbox._engine.snapshot()
    pos = snap["positions"][SYM]
    # long 0.5 @ 20000, stop_dist 0.02 -> stop at 20000 * 0.98
    assert pos["qty"] == pytest.approx(0.5)
    assert pos["stop_price"] == pytest.approx(20000.0 * 0.98)
    assert pos["stop_order"] == body["client_order_id"]
    assert pos["stop_basis"] == "dsl_stop_ratio"


def test_rs_s02_an_adverse_price_tick_executes_the_stop(sandbox):
    body = _submit_and_fill(sandbox)
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: 19000.0}, timeout=5.0)
    assert r.status_code == 200
    out = r.json()
    assert len(out["triggered"]) == 1
    hit = out["triggered"][0]
    assert hit["stop_price"] == pytest.approx(20000.0 * 0.98)
    assert hit["trigger_price"] == pytest.approx(19000.0)
    # conservative execution: the observed price gapped BELOW the
    # level -> the fill is at the WORSE (observed) price
    assert hit["exec_price"] == pytest.approx(19000.0)
    # the position is flat and the protection deleted
    snap = sandbox._engine.snapshot()
    assert snap["positions"][SYM]["qty"] == pytest.approx(0.0)
    assert "stop_price" not in snap["positions"][SYM]
    # the stop fill is recorded with its kind and the full trigger
    stops = [f for f in snap["fills"] if f.get("kind") == "stop_close"]
    assert len(stops) == 1
    assert stops[0]["qty"] == pytest.approx(0.5)
    # the broker-side stop order is QUERYABLE over the wire
    q = httpx.get(f"{sandbox.endpoint_url('http')}/orders/"
                  f"{hit['client_order_id']}", timeout=5.0)
    assert q.status_code == 200
    assert q.json()["kind"] == "stop_close"
    assert q.json()["status"] == "Filled"


def test_rs_s03_a_favorable_price_does_not_trigger(sandbox):
    _submit_and_fill(sandbox)
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: 21000.0}, timeout=5.0)
    assert r.status_code == 200
    assert r.json()["triggered"] == []
    snap = sandbox._engine.snapshot()
    assert snap["positions"][SYM]["qty"] == pytest.approx(0.5)
    assert snap["positions"][SYM]["stop_price"] == pytest.approx(
        19600.0)


def test_rs_s04_an_exact_touch_fills_at_the_stop_level(sandbox):
    _submit_and_fill(sandbox)
    stop = 20000.0 * 0.98
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: stop}, timeout=5.0)
    hit = r.json()["triggered"][0]
    assert hit["trigger_price"] == pytest.approx(stop)
    assert hit["exec_price"] == pytest.approx(stop)   # no gap -> level


def test_rs_s05_a_short_position_stops_above_the_entry(sandbox):
    body = _submit_and_fill(
        sandbox, _order("rs-short", side="sell"))
    snap = sandbox._engine.snapshot()
    pos = snap["positions"][SYM]
    assert pos["qty"] == pytest.approx(-0.5)
    assert pos["stop_price"] == pytest.approx(20000.0 * 1.02)
    # the ADVERSE direction for a short is UP: 21000 > 20400 triggers
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: 21000.0}, timeout=5.0)
    hit = r.json()["triggered"][0]
    assert hit["exec_price"] == pytest.approx(21000.0)  # gap = worse
    snap = sandbox._engine.snapshot()
    assert snap["positions"][SYM]["qty"] == pytest.approx(0.0)


def test_rs_s06_a_triggered_stop_cannot_close_twice(sandbox):
    _submit_and_fill(sandbox)
    url = f"{sandbox.endpoint_url('http')}/prices"
    r1 = httpx.post(url, json={SYM: 19000.0}, timeout=5.0)
    r2 = httpx.post(url, json={SYM: 18000.0}, timeout=5.0)
    assert len(r1.json()["triggered"]) == 1
    assert r2.json()["triggered"] == []    # flat + no stop = at-most-once
    snap = sandbox._engine.snapshot()
    assert len([f for f in snap["fills"]
                if f.get("kind") == "stop_close"]) == 1


def test_rs_s07_an_unprotected_position_is_untouched(sandbox):
    body = _submit_and_fill(sandbox, _order("rs-nostop",
                                            stop_dist=None,
                                            stop_basis=None))
    snap = sandbox._engine.snapshot()
    assert "stop_price" not in snap["positions"][SYM]
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: 100.0}, timeout=5.0)
    assert r.json()["triggered"] == []
    assert sandbox._engine.snapshot()["positions"][SYM]["qty"] \
        == pytest.approx(0.5)      # no protection, no trigger, no lie


def test_rs_s08_a_flat_close_deletes_the_protection(sandbox):
    _submit_and_fill(sandbox)
    # a SECOND order closes the position (the first is already Filled)
    close = httpx.post(f"{sandbox.endpoint_url('http')}/orders",
                       json=_order("rs-close", side="sell"),
                       timeout=5.0)
    assert close.status_code == 200
    fr = httpx.post(f"{sandbox.endpoint_url('http')}/orders/rs-close/fill",
                    json={"qty": 0.5, "price": 20100.0}, timeout=5.0)
    assert fr.status_code == 200, fr.text
    snap = sandbox._engine.snapshot()
    assert snap["positions"][SYM]["qty"] == pytest.approx(0.0)
    assert "stop_price" not in snap["positions"][SYM]
    # a later adverse tick closes NOTHING (the protection is gone)
    r = httpx.post(f"{sandbox.endpoint_url('http')}/prices",
                   json={SYM: 10000.0}, timeout=5.0)
    assert r.json()["triggered"] == []


def test_rs_s09_the_full_adapter_path_sees_the_stop_execution(
        gated, sandbox):
    first = gated.submit_intent(_order(qty=0.5, limit_price=20000.0))
    httpx.post(f"{sandbox.endpoint_url('http')}/orders/"
               f"{first['client_order_id']}/fill",
               json={"qty": 0.5, "price": 20000.0}, timeout=5.0)
    httpx.post(f"{sandbox.endpoint_url('http')}/prices",
               json={SYM: 19000.0}, timeout=5.0)
    # the ADAPTER sees the same broker facts over the wire
    changed = gated.sync()
    assert isinstance(changed, list)
    snap = httpx.get(f"{sandbox.endpoint_url('http')}/snapshot",
                     timeout=5.0).json()
    assert snap["positions"][SYM]["qty"] == pytest.approx(0.0)
    assert any(f.get("kind") == "stop_close" for f in snap["fills"])


# ======================================================================
# RS-G: the loud-typed limits + the honest state
# ======================================================================
def test_rs_g01_the_new_limits_are_loud_typed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("config", exist_ok=True)
    for bad in ({"max_open_orders": 0}, {"max_open_orders": 2.5},
                {"max_order_qty": "big"}, {"max_order_qty": 0},
                {"max_net_position_qty": -1.0},
                {"max_order_notional": 0.0},
                {"min_account_equity": -5.0},
                {"expect_account_id": 7},
                {"allow_insecure_http": "yes"}):
        with open("config/config.json", "w", encoding="utf-8") as fh:
            json.dump({"live_real": dict(
                {"enabled": False}, **bad)}, fh)
        with pytest.raises(ValueError):
            live_settings.load_live_real_settings()


def test_rs_g02_state_reports_the_gate_and_the_durable_path(gated,
                                                            tmp_path):
    st = gated.state()
    assert st["risk_gated"] is True
    assert st["durable_state_path"] == str(tmp_path / "real.json")
    assert st["armed"] is True


def test_rs_g03_the_default_limits_are_conservative():
    from live.risk_gate import DEFAULT_LIMITS
    assert DEFAULT_LIMITS["max_order_qty"] == 1.0
    assert DEFAULT_LIMITS["max_net_position_qty"] == 2.0
    assert DEFAULT_LIMITS["max_open_orders"] == 10
    assert DEFAULT_LIMITS["max_order_notional"] == 25000.0
