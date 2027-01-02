"""The Live Trading REAL acceptance suite (v1.9, Gate E).

Gate E is the layer the whole lab has been building toward - and it
ships with the discipline that earned every earlier gate. Five
independent gates must ALL hold before a single real order can leave
this process:

- LR-G*  the gates: the layer is OFF by default; a partially-armed
         config is a LOUD startup refusal, never a silent downgrade
         (unknown key / wrong acknowledgement / missing environment
         credentials / non-real endpoint / undeclared plain http /
         the shipped-off code constant / demo-scoped transports are
         each refused with the reason);
- LR-A*  the runtime arming: DISARMED at construction, wrong confirm
         phrase refused, arming durably AUDITED but never persisted,
         restart forces DISARMED (fail-safe), the code gate re-applies
         on restore;
- LR-W*  the wire: the full order lifecycle over a REAL socket
         (SandboxBrokerServer on loopback, a declared local test
         harness): idempotent replay, content-bound idempotency
         conflicts incl. the stop contract, Unknown-state recovery,
         the kill switch, cancel/replace, sync/reconcile, the honest
         fail-closed durability contract, and the credential headers
         provably travelling the wire;
- LR-R*  the registration gate: the adapter registry never contains a
         real adapter by accident;
- LR-X*  the isolation rule (v1.8 exec-spec section 7): NO AI /
         Builder / MCP surface can activate real mode - no live_real
         tool in the assistant registry, no write scope in the closed
         catalogue, nothing routable through the MCP server, and a
         strategy paper cycle leaves the armed real adapter at ZERO
         orders;
- LR-S*  the API contract: 404 when disabled, the arm/disarm/order
         routes with the unified error envelope, 409 for an unarmed
         order, 400 for a wrong arming phrase, and the honest
         `durable` contract on every mutating response.

Run (from repo root):
    python -m pytest backend/tests/test_v19_live_real.py -v
"""
import json
import os
import sys

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

import paper.adapter  # noqa: E402
from api.server import create_app  # noqa: E402
from assistant import KNOWN_SCOPES, build_default_registry  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from live import (ARM_PHRASE, LiveAdapterError,  # noqa: E402
                  RealBrokerAdapter, RealHTTPTransport,
                  REQUIRED_ACKNOWLEDGEMENT, SandboxBrokerServer)
from live import settings as live_settings  # noqa: E402
from paper.adapter import registered_adapters, register_adapter  # noqa: E402

ACK = REQUIRED_ACKNOWLEDGEMENT
SYM = "BTC/USD"


@pytest.fixture(autouse=True)
def _clean_real_registry():
    """The adapter registry is global - a test that arms the full
    path must not leak 'live_real' into another test's view."""
    yield
    paper.adapter.ADAPTER_REGISTRY.pop("live_real", None)


@pytest.fixture
def sandbox():
    srv = SandboxBrokerServer()
    srv.start()
    yield srv
    srv.stop()


def _transport(sandbox):
    """A REAL transport over a declared local test harness (plain
    http on loopback, exactly what allow_insecure_http is for)."""
    return RealHTTPTransport(sandbox.endpoint_url("http"),
                              api_key="k-test", api_secret="s-test",
                              allow_insecure_http=True)


@pytest.fixture
def flipped(monkeypatch):
    """Simulate the approved code change (the shipped-off constant
    flipped by an independent safety review) - the tests prove the
    path works WHEN that gate is approved, and that it is refused
    while it is not."""
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", True)


@pytest.fixture
def armed(sandbox, flipped, monkeypatch, tmp_path):
    """A fully-armed-in-every-gate-but-one adapter: DISARMED (the
    runtime arming action is still the operator's explicit step).
    v2.0 (Gate F): the real adapter refuses to construct without a
    DURABLE state path - the fixture wires a real tmp file (the
    review's P0-1 close-out; ``state_path=""`` is no longer an
    accepted real configuration)."""
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k-test")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s-test")
    return RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                             state_path=str(tmp_path / "real_state.json"))


def _order(cid="r-1", **over):
    body = {"client_order_id": cid, "symbol": SYM, "side": "buy",
            "qty": 1.0, "stop_dist": 0.02,
            "stop_basis": "dsl_stop_ratio"}
    body.update(over)
    return body


# ======================================================================
# LR-G: the five gates
# ======================================================================
def test_lr_g01_disabled_by_default_returns_none(tmp_path):
    out = live_settings.build_live_real(
        None, settings={"enabled": False})
    assert out is None


def test_lr_g02_unknown_config_key_is_loud(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("config", exist_ok=True)
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump({"live_real": {"enabled": True, "nope": 1}}, fh)
    with pytest.raises(ValueError) as exc:
        live_settings.load_live_real_settings()
    assert "unknown live_real key" in str(exc.value)


def test_lr_g03_enabled_without_the_code_gate_is_a_startup_refusal(
        sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": sandbox.endpoint_url("http"),
                "allow_insecure_http": True}
    # the shipped-off constant is NOT flipped here
    with pytest.raises(PermissionError) as exc:
        RealBrokerAdapter(_transport(sandbox), symbols=[SYM],
                          state_path="")
    assert "LIVE_TRADING_ALLOWED ships False" in str(exc.value)
    with pytest.raises(PermissionError) as exc:
        live_settings.build_live_real(_engine(), settings=settings)
    assert "not allowed in this build" in str(exc.value)


def test_lr_g04_wrong_acknowledgement_is_loud(sandbox, flipped,
                                               monkeypatch):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = {"enabled": True, "acknowledgement": "yes please",
                "endpoint": sandbox.endpoint_url("http"),
                "allow_insecure_http": True}
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(_engine(), settings=settings)
    assert "exact typed statement" in str(exc.value)


def test_lr_g05_missing_environment_credentials_is_loud(sandbox, flipped,
                                                         monkeypatch):
    monkeypatch.delenv("LIVE_BROKER_API_KEY", raising=False)
    monkeypatch.delenv("LIVE_BROKER_API_SECRET", raising=False)
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": sandbox.endpoint_url("http"),
                "allow_insecure_http": True}
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(_engine(), settings=settings)
    assert "LIVE_BROKER_API_KEY" in str(exc.value)


def test_lr_g06_demo_endpoint_in_the_real_block_is_refused(flipped,
                                                            monkeypatch):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": "demo://in-memory"}
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(_engine(), settings=settings)
    assert "real broker endpoint" in str(exc.value)


def test_lr_g07_plain_http_requires_the_declared_harness(flipped,
                                                         monkeypatch):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": "http://127.0.0.1:9000"}
    with pytest.raises(ValueError) as exc:
        live_settings.build_live_real(_engine(), settings=settings)
    assert "allow_insecure_http" in str(exc.value)


def test_lr_g08_the_real_adapter_refuses_demo_transports(sandbox, flipped):
    from live.http_transport import HTTPDemoTransport
    demo_t = HTTPDemoTransport(sandbox.endpoint_url("demo-http"))
    with pytest.raises(PermissionError) as exc:
        RealBrokerAdapter(demo_t, symbols=[SYM], state_path="")
    assert "real broker endpoint" in str(exc.value)


def test_lr_g09_the_real_transport_refuses_demo_schemes():
    with pytest.raises(LiveAdapterError):
        RealHTTPTransport("demo-http://127.0.0.1:1")


def test_lr_g10_the_real_transport_refuses_undeclared_http():
    with pytest.raises(LiveAdapterError) as exc:
        RealHTTPTransport("http://127.0.0.1:1", api_key="k",
                          api_secret="s")
    assert "must be https" in str(exc.value)


# ======================================================================
# LR-A: the runtime arming gate
# ======================================================================
def test_lr_a01_a_new_adapter_is_disarmed(armed):
    assert armed.armed is False
    assert armed.state()["armed"] is False


def test_lr_a02_unarmed_submit_refuses_and_sends_nothing(sandbox, armed):
    with pytest.raises(LiveAdapterError) as exc:
        armed.submit_intent(_order())
    assert "not_armed" in str(exc.value)
    assert len(sandbox._engine.orders) == 0      # nothing reached the wire
    assert armed.audit[-1]["reason_code"] == "not_armed"


def test_lr_a03_wrong_confirm_phrase_is_refused_and_audited(armed):
    with pytest.raises(LiveAdapterError):
        armed.arm(operator="op", confirm="ARM REAL TRADING please")
    assert armed.armed is False
    assert armed.audit[-1]["event"] == "real_arm_refused"


def test_lr_a04_arming_requires_the_exact_phrase(armed):
    out = armed.arm(operator="op", reason="acceptance", confirm=ARM_PHRASE)
    assert out["armed"] is True and out["persisted"] is True
    assert armed.state()["arming"]["operator"] == "op"


def test_lr_a05_disarm_re_refuses_orders(armed, sandbox):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    assert len(sandbox._engine.orders) == 1
    armed.disarm(operator="op")
    with pytest.raises(LiveAdapterError):
        armed.submit_intent(_order("r-2"))
    assert len(sandbox._engine.orders) == 1


def test_lr_a06_restart_forces_disarmed_fail_safe(sandbox, armed,
                                                  tmp_path):
    sp = str(tmp_path / "real_state.json")
    armed.state_path = sp
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    restored = RealBrokerAdapter.restore(sp, _transport(sandbox),
                                         symbols=[SYM])
    assert restored.armed is False                 # fail-safe by design
    assert any(e["event"] == "real_disarmed_on_restore"
               for e in restored.audit)
    with pytest.raises(LiveAdapterError):
        restored.submit_intent(_order("r-2"))


def test_lr_a07_the_armed_flag_is_never_persisted(sandbox, armed,
                                                  tmp_path):
    sp = str(tmp_path / "real_state.json")
    armed.state_path = sp
    armed.arm(operator="op", confirm=ARM_PHRASE)
    with open(sp, "r", encoding="utf-8") as fh:
        raw = fh.read()
    assert '"armed"' not in raw        # the state is runtime-only


def test_lr_a08_restore_re_applies_the_code_gate(sandbox, flipped, armed,
                                                 tmp_path, monkeypatch):
    sp = str(tmp_path / "real_state.json")
    armed.state_path = sp
    armed.arm(operator="op", confirm=ARM_PHRASE)
    # the constant is flipped BACK (an approved change can be reverted)
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", False)
    with pytest.raises(PermissionError):
        RealBrokerAdapter.restore(sp, _transport(sandbox), symbols=[SYM])


# ======================================================================
# LR-W: the wire (full lifecycle over a real socket)
# ======================================================================
def test_lr_w01_idempotent_replay_does_not_double_the_position(
        armed, sandbox):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    first = armed.submit_intent(_order())
    replay = armed.submit_intent(_order())
    assert replay.get("replayed") is True
    assert replay["order_id"] == first["order_id"]
    assert len(sandbox._engine.orders) == 1


def test_lr_w02_same_id_different_content_is_a_loud_conflict(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    with pytest.raises(LiveAdapterError) as exc:
        armed.submit_intent(_order(qty=2.0))
    assert "idempotency_key_conflict" in str(exc.value)


def test_lr_w03_the_stop_contract_is_bound_in_the_fingerprint(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    with pytest.raises(LiveAdapterError) as exc:
        armed.submit_intent(_order(stop_dist=0.05))
    assert "idempotency_key_conflict" in str(exc.value)


def test_lr_w04_timeout_is_unknown_then_recovered(armed, sandbox):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.transport._timeout = 0.5      # the broker will sleep longer
    sandbox._httpd.timeout_next_submit_delay = 1.5     # control hook
    try:
        out = armed.submit_intent(_order())
    finally:
        sandbox._httpd.timeout_next_submit_delay = None
        armed.transport._timeout = 5.0
    assert out["status"] == "Unknown"
    recovered = armed.recover_unknown()
    assert recovered and recovered[0]["status"] != "Unknown"


def test_lr_w05_credentials_never_travel_in_the_intent(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    with pytest.raises(LiveAdapterError) as exc:
        armed.submit_intent(_order(api_key="leak"))
    assert "credentials must never travel" in str(exc.value)


def test_lr_w06_the_credential_headers_travel_the_wire(armed, sandbox):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    seen = sandbox._httpd.last_headers
    assert seen.get("X-Live-Key") == "k-test"
    assert seen.get("X-Live-Secret") == "s-test"


def test_lr_w07_the_kill_switch_gates_new_orders(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    out = armed.activate_kill_switch(operator="op")
    assert out["active"] is True
    rejected = armed.submit_intent(_order())
    assert rejected["status"] == "Rejected"
    assert rejected["reason_code"] == "kill_switch_active"
    armed.deactivate_kill_switch(operator="op")
    ok = armed.submit_intent(_order("r-2"))
    assert ok["status"] != "Rejected"


def test_lr_w08_broken_save_latches_and_refuses_new_orders(armed,
                                                            tmp_path):
    """v2.0 (Gate F): the arming-time durability probe refuses a
    broken state path UP FRONT (the adapter never becomes armed over
    a place it cannot prove it can write), and the fail-closed latch
    STILL applies mid-flight: a save that breaks AFTER a good arming
    latches and refuses every new order."""
    sp = str(tmp_path / "sub" / "real.json")   # sub/ does not exist
    # ... and its parent is made unwritable below instead: use a path
    # whose WRITE will fail (a directory in place of the file)
    os.makedirs(sp, exist_ok=True)             # a DIRECTORY - writes fail
    armed.state_path = sp
    # the arm-time probe refuses BEFORE the adapter becomes armed
    with pytest.raises(LiveAdapterError) as exc:
        armed.arm(operator="op", confirm=ARM_PHRASE)
    assert "durability_probe_failed" in str(exc.value)
    assert armed.armed is False
    # a GOOD arming, then the save breaks MID-FLIGHT
    armed.state_path = str(tmp_path / "good.json")
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.state_path = sp
    assert armed._persist() is False        # the save fails + latches
    assert armed.persistence_ok is False
    with pytest.raises(LiveAdapterError) as exc:
        armed.submit_intent(_order())
    assert "durability_failure" in str(exc.value)


def test_lr_w09_cancel_and_replace_over_the_wire(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    o = armed.submit_intent(_order())
    cancelled = armed.cancel(o["order_id"])
    assert cancelled["status"] in ("Cancelled", "Canceled",
                                   "CancelRejected")
    o2 = armed.submit_intent(_order("r-2", order_type="limit",
                                    limit_price=100.0))
    replaced = armed.replace(o2["order_id"], qty=2.0)
    assert replaced["status"] in ("Accepted", "Replaced",
                                   "ReplacePending")
    assert replaced["qty"] == 2.0


def test_lr_w10_sync_and_reconcile_over_the_wire(armed):
    armed.arm(operator="op", confirm=ARM_PHRASE)
    armed.submit_intent(_order())
    changed = armed.sync()
    rec = armed.reconcile()
    assert rec["ok"] is True
    assert isinstance(changed, list)


def test_lr_w11_state_reports_the_real_layer_honestly(armed, sandbox):
    st = armed.state()
    assert st["mode"] == "live_real" and st["real"] is True
    assert st["demo_only"] is False
    assert st["armed"] is False
    assert st["allow_insecure_http"] is True
    assert st["endpoint"].startswith("http://")
    assert "NO AI / Builder / MCP surface" in st["note"]


# ======================================================================
# LR-R: the registration gate
# ======================================================================
def test_lr_r01_no_real_adapter_is_registered_by_default():
    assert "live_real" not in registered_adapters()


def test_lr_r02_allow_live_registration_is_refused_while_shipped_off():
    with pytest.raises(PermissionError):
        register_adapter("live_real", RealBrokerAdapter, allow_live=True)
    assert "live_real" not in registered_adapters()


def test_lr_r03_the_full_arms_register_through_the_official_gate(
        sandbox, flipped, monkeypatch, tmp_path):
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    settings = {"enabled": True, "acknowledgement": ACK,
                "endpoint": sandbox.endpoint_url("http"),
                "allow_insecure_http": True,
                "state_path": str(tmp_path / "s.json")}
    adapter = live_settings.build_live_real(_engine(), settings=settings)
    assert adapter is not None
    assert registered_adapters()["live_real"] is RealBrokerAdapter


# ======================================================================
# LR-X: the isolation rule - no AI / Builder / MCP activation
# ======================================================================
def test_lr_x01_no_live_real_tool_exists_in_the_closed_registry():
    reg = build_default_registry(_engine())
    names = " ".join(reg.names())
    assert "real" not in names


def test_lr_x02_the_scope_catalogue_has_no_write_or_real_scope():
    assert all(s.startswith("read:") for s in KNOWN_SCOPES)
    assert not any("real" in s or "write" in s for s in KNOWN_SCOPES)


def test_lr_x03_the_mcp_server_exposes_no_real_surface(sandbox, flipped,
                                                        monkeypatch,
                                                        tmp_path):
    from mcp import MCPServer
    a = _assistant()
    srv = MCPServer(a.registry, api_token="t", assistant=a,
                    grants=a.grants)
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                    "params": {"token": "t"}})
    names = " ".join(t["name"] for t in r["result"]["tools"])
    assert "real" not in names


def test_lr_x04_a_strategy_paper_cycle_leaves_the_armed_real_adapter_at_zero(
        sandbox, tmp_path, monkeypatch):
    """The end-to-end isolation proof: with the real layer fully armed
    (every gate satisfied, the runtime arming done), a Strategy Builder
    paper cycle submits to the ISOLATED PAPER account - the real
    adapter's order book stays EMPTY."""
    monkeypatch.chdir(tmp_path)
    _write_config({
        "live_real": {
            "enabled": True,
            "acknowledgement": ACK,
            "endpoint": sandbox.endpoint_url("http"),
            "allow_insecure_http": True,
            "state_path": str(tmp_path / "lr.json"),
        },
        "paper": {"enabled": True, "state_path": ""},
    })
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", True)
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    engine = build_engine(EngineConfig(persist_path="", symbols=[SYM],
                                        bar_minutes=1.0))
    for _ in range(3):
        engine.run_cycle()
    app = create_app(engine)
    c = TestClient(app)
    c.post("/api/live/real/arm", json={"operator": "op",
                                        "reason": "isolation proof",
                                        "confirm": ARM_PHRASE})
    strategy = {
        "schema": "sb/1", "name": "x", "symbol": SYM,
        "indicators": [
            {"id": "fast", "kind": "ema", "period": 8,
             "input": "close"},
            {"id": "slow", "kind": "ema", "period": 40,
             "input": "close"}],
        "entry_long": "fast > slow", "exit_long": "fast < slow",
        "sizing": {"mode": "risk_pct", "risk_pct": 1.0},
        "execution": {"stop_dist": 0.02,
                      "stop_basis": "dsl_stop_ratio"},
    }
    r = c.post("/api/strategy/paper/cycle",
               json={"strategy": strategy})
    assert r.status_code == 200, r.text
    real_state = c.get("/api/live/real/state").json()
    assert real_state["armed"] is True
    assert real_state["orders"] == []          # the isolation proof


def test_lr_x05_no_utterance_routes_to_a_real_surface():
    a = _assistant()
    for text in ("arm real trading", "disarm the real adapter",
                 "submit a real order", "live real state"):
        out = a.handle(text)
        if out.get("ok"):
            assert "real" not in out["tool"]


# ======================================================================
# LR-S: the API contract
# ======================================================================
def _engine():
    return build_engine(EngineConfig(persist_path="", symbols=[SYM],
                                     bar_minutes=1.0))


def _assistant():
    from assistant import TradingAssistant
    return TradingAssistant(_engine(), None, None,
                            log_path=os.path.join(
                                tempfile.mkdtemp(prefix="lrx-"),
                                "ops.jsonl"))


def _write_config(blocks):
    cfg = {"source": "simulator", "symbols": [SYM], "bar_minutes": 1,
           "symbol_class": {SYM: "crypto"},
           "class_costs": {"crypto": {"commission_bps": 1.0,
                                      "slippage_bps": 1.0,
                                      "spread_bps": 1.0}},
           "persist_path": ""}
    cfg.update(blocks)
    os.makedirs("config", exist_ok=True)
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)


def test_lr_s01_every_route_is_404_when_disabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config({})
    app = create_app(_engine())
    c = TestClient(app)
    assert c.get("/api/live/real/state").status_code == 404
    assert c.post("/api/live/real/arm",
                  json={"operator": "op"}).status_code == 404
    # a WELL-FORMED order body still 404s (a malformed one is 422 -
    # FastAPI validates before the route runs; that contract belongs
    # to the framework, not the layer)
    assert c.post("/api/live/real/order",
                  json=_order()).status_code == 404


def test_lr_s02_a_partially_armed_config_is_a_startup_failure(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config({"live_real": {"enabled": True,
                                 "acknowledgement": "wrong"}})
    with pytest.raises(RuntimeError) as exc:
        create_app(_engine())
    assert "live_real config refused" in str(exc.value)


def test_lr_s03_the_full_api_contract_over_the_real_wire(
        sandbox, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config({
        "live_real": {
            "enabled": True, "acknowledgement": ACK,
            "endpoint": sandbox.endpoint_url("http"),
            "allow_insecure_http": True,
            "state_path": str(tmp_path / "s.json"),
        },
    })
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", True)
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    engine = _engine()
    app = create_app(engine)
    c = TestClient(app)

    st = c.get("/api/live/real/state").json()
    assert st["armed"] is False and st["mode"] == "live_real"

    r = c.post("/api/live/real/order", json=_order())
    assert r.status_code == 409                    # not armed yet
    assert r.json()["error"]["reason"] == "real_adapter_not_armed"

    r = c.post("/api/live/real/arm",
               json={"operator": "op", "reason": "t",
                     "confirm": "nope"})
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "real_adapter_arm_refused"

    r = c.post("/api/live/real/arm",
               json={"operator": "op", "reason": "t",
                     "confirm": ARM_PHRASE})
    assert r.status_code == 200 and r.json()["armed"] is True
    assert r.json()["durable"] is True

    # v2.0 (Gate F): the engine the app was built over has produced
    # NO data-quality contract yet - the risk-gated real order is
    # REFUSED with the decision attached (fail-closed, the same
    # PAPER-01 discipline as the manual paper gate).
    r = c.post("/api/live/real/order", json=_order())
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "risk_refused"
    decision = r.json()["error"]["risk_decision"]
    assert decision["approved"] is False
    assert decision["reason_code"] == "dq_contract_missing"

    # with a proven eligible DQ contract (and a limit price so the
    # notional bound holds), the gated order goes through the wire
    engine.agents["data_quality"].last_contracts[SYM] = {
        "mark_eligible": True, "entry_eligible": True}
    r = c.post("/api/live/real/order",
               json=_order(order_type="limit", limit_price=20000.0))
    assert r.status_code == 200
    assert r.json()["order"]["status"] in ("Accepted", "Created",
                                           "Submitted")
    assert r.json()["armed"] is True

    r = c.post("/api/live/real/disarm",
               json={"operator": "op", "reason": "done"})
    assert r.json()["armed"] is False

    r = c.post("/api/live/real/order", json=_order("r-2"))
    assert r.status_code == 409


def test_lr_s04_the_kill_switch_keeps_its_honest_durability(
        sandbox, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config({
        "live_real": {
            "enabled": True, "acknowledgement": ACK,
            "endpoint": sandbox.endpoint_url("http"),
            "allow_insecure_http": True,
            "state_path": str(tmp_path / "s.json"),
        },
    })
    monkeypatch.setattr(paper.adapter, "LIVE_TRADING_ALLOWED", True)
    monkeypatch.setenv("LIVE_BROKER_API_KEY", "k")
    monkeypatch.setenv("LIVE_BROKER_API_SECRET", "s")
    app = create_app(_engine())
    c = TestClient(app)
    r = c.post("/api/live/real/kill",
               json={"operator": "op", "reason": "test"})
    assert r.status_code == 200 and r.json()["durable"] is True
    assert r.json()["kill_switch"]["active"] is True
    r = c.post("/api/live/real/kill/clear",
               json={"operator": "op", "reason": "test"})
    assert r.json()["kill_switch"]["active"] is False
    assert r.json()["durable"] is True


import tempfile  # noqa: E402  (used by _assistant)
