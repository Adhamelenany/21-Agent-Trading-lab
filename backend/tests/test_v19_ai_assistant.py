"""The AI Assistant acceptance suite (v1.9, feature 4).

Covers the assistant's contract with the lab's adversarial
discipline:

- AS-P*  the permission model: the scope catalogue is CLOSED (an
         unknown scope is a startup refusal, never a permission),
         the default is the conservative read-only set, a denied
         tool names EXACTLY what is missing;
- AS-R*  the registry: tools are a closed set (duplicate registration
         refused, unknown tool is a loud ToolError), every tool has
         real scopes/schema/description, and the disabled-layer
         tools (paper/live_demo) answer with a loud refusal that
         points at the config - never an empty success;
- AS-T*  the strategy tools: validate refusal is a RESULT, compile
         refusal carries the FULL report, research enforces the SAME
         strict bars bounds as the API route;
- AS-A*  the assistant core: the deterministic router (same text ->
         same tool, first-rule-wins, unmatched -> helpful refusal),
         structured arguments for payloads, every operation in the
         append-only operation log (successes AND refusals);
- AS-X*  the API contract: /api/assistant/tools + /api/assistant/ask
         with the unified error envelope, the 404 when the assistant
         is disabled, and refusals as 200 results.

Run (from repo root):
    python -m pytest backend/tests/test_v19_ai_assistant.py -v
"""
import json
import os
import sys
import tempfile

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

from api.server import create_app  # noqa: E402
from assistant import (DEFAULT_GRANTS, KNOWN_SCOPES,  # noqa: E402
                       IntentRouter, PermissionDenied, TradingAssistant,
                       ToolError, ToolRegistry, Tool,
                       build_default_registry, validate_grants)
from assistant.core import MAX_TEXT_CHARS  # noqa: E402
from assistant.settings import load_assistant_settings  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from paper import settings as paper_settings  # noqa: E402

SYM = "BTC/USD"


def _doc(**over):
    base = {
        "schema": "sb/1",
        "name": "ema-cross",
        "symbol": SYM,
        "indicators": [
            {"id": "fast", "kind": "ema", "period": 8, "input": "close"},
            {"id": "slow", "kind": "ema", "period": 40, "input": "close"},
        ],
        "entry_long": "fast > slow",
        "exit_long": "fast < slow",
        "sizing": {"mode": "risk_pct", "risk_pct": 1.0},
        "execution": {"stop_dist": 0.02, "stop_basis": "dsl_stop_ratio"},
    }
    base.update(over)
    return base


def _engine():
    cfg = EngineConfig(persist_path="", symbols=[SYM], bar_minutes=1.0)
    return build_engine(cfg)


def _assistant(tmp_path=None, grants=None, paper=True):
    engine = _engine()
    broker = None
    if paper:
        broker = paper_settings.build_paper_broker(
            engine,
            settings={"enabled": True, "state_path": "",
                      "initial_cash": 100000.0})
    log_path = str(tmp_path / "assistant_operations.jsonl") \
        if tmp_path is not None \
        else os.path.join(tempfile.mkdtemp(prefix="asst-"),
                          "assistant_operations.jsonl")
    return TradingAssistant(
        engine, broker, None,
        grants=grants if grants is not None else DEFAULT_GRANTS,
        log_path=log_path)


# ======================================================================
# AS-P: the permission model
# ======================================================================
def test_as_p01_default_grants_are_the_conservative_read_only_set():
    assert DEFAULT_GRANTS == ("read:state", "read:paper", "read:strategy")
    assert all(g.startswith("read:") for g in KNOWN_SCOPES), \
        "this build has NO write scopes - a write scope in the " \
        "catalogue is a design violation"


def test_as_p02_validate_grants_none_is_the_default():
    assert validate_grants(None) == DEFAULT_GRANTS


def test_as_p03_unknown_scope_is_a_loud_startup_refusal():
    with pytest.raises(ValueError) as exc:
        validate_grants(["read:state", "write:paper"])
    assert "write:paper" in str(exc.value)
    assert "known scopes" in str(exc.value)


def test_as_p04_non_string_and_empty_grants_refused():
    with pytest.raises(ValueError):
        validate_grants(["read:state", 42])
    with pytest.raises(ValueError):
        validate_grants(["read:state", "  "])


def test_as_p05_empty_grant_set_refused_not_silently_everything():
    with pytest.raises(ValueError) as exc:
        validate_grants([])
    assert "at least one scope" in str(exc.value)


def test_as_p06_grants_deduplicated_in_order():
    assert validate_grants(["read:paper", "read:state", "read:paper"]) \
        == ("read:paper", "read:state")


def test_as_p07_permission_denied_names_exactly_what_is_missing():
    with pytest.raises(PermissionDenied) as exc:
        from assistant.permissions import check_scopes
        check_scopes(("read:audit", "read:paper", "read:live_demo"),
                     ("read:paper",))
    assert exc.value.missing == ("read:audit", "read:live_demo")
    assert "read:audit" in str(exc.value)


# ======================================================================
# AS-R: the registry
# ======================================================================
def test_as_r01_default_registry_is_the_closed_eight_tool_set():
    a = _assistant()
    names = a.registry.names()
    assert names == ("engine.state", "engine.health", "paper.state",
                     "paper.audit", "live_demo.state",
                     "strategy.validate", "strategy.compile",
                     "strategy.research")


def test_as_r02_every_tool_has_real_contract_parts():
    engine = _engine()
    reg = build_default_registry(engine)
    for t in reg.list():
        assert t["name"] and len(t["description"]) >= 10
        assert isinstance(t["inputSchema"], dict)
        assert t["scopes"] and all(s in KNOWN_SCOPES
                                   for s in t["scopes"])
        assert t["examples"], t["name"]


def test_as_r03_duplicate_registration_refused():
    reg = ToolRegistry()
    tool = Tool("x.state", "a real description here", {},
                ("read:state",), lambda a: {})
    reg.register(tool)
    with pytest.raises(ValueError) as exc:
        reg.register(Tool("x.state", "another description here", {},
                          ("read:state",), lambda a: {}))
    assert "already registered" in str(exc.value)


def test_as_r04_unknown_tool_is_a_tool_error_with_the_list():
    engine = _engine()
    reg = build_default_registry(engine)
    with pytest.raises(ToolError) as exc:
        reg.get("no.such.tool")
    assert "engine.state" in str(exc.value)   # the available list rides


def test_as_r05_disabled_paper_layer_is_a_loud_refusal():
    a = _assistant(paper=False)
    out = a.handle("how is the paper account doing?")
    assert out["ok"] is False
    assert out["refusal"]["code"] == "tool_refused"
    assert "paper" in out["refusal"]["message"]


def test_as_r06_disabled_live_demo_layer_is_a_loud_refusal():
    # WITH the read:live_demo scope granted, the tool itself is
    # reached - and a DISABLED layer answers with the config-pointing
    # refusal, never an empty success.
    a = _assistant(grants=list(DEFAULT_GRANTS) + ["read:live_demo"])
    out = a.handle("demo adapter state")
    assert out["ok"] is False
    assert "live-demo layer is disabled" in out["refusal"]["message"]


def test_as_r06b_ungranted_live_demo_scope_is_denied_first():
    # WITHOUT the scope the refusal is the permission one - even a
    # DISABLED layer does not leak its existence through a scope the
    # assistant was never granted.
    a = _assistant()
    out = a.handle("demo adapter state")
    assert out["ok"] is False
    assert out["refusal"]["code"] == "scope_denied"
    assert out["refusal"]["missing"] == ["read:live_demo"]


def test_as_r07_tool_argument_guard_refuses_non_dict_arguments():
    engine = _engine()
    reg = build_default_registry(engine)
    with pytest.raises(ToolError):
        reg.call("engine.state", ["not", "a", "dict"], DEFAULT_GRANTS)


# ======================================================================
# AS-T: the strategy tools
# ======================================================================
def test_as_t01_validate_refusal_is_a_result_not_an_error():
    a = _assistant()
    out = a.handle("validate this strategy",
                   arguments={"strategy": _doc(sizing={"mode": "nope"})})
    assert out["ok"] is True
    assert out["result"]["valid"] is False
    assert out["result"]["errors"]


def test_as_t02_compile_refusal_carries_the_full_report():
    a = _assistant()
    out = a.handle("compile this strategy",
                   arguments={"strategy": _doc(typo_key=1)})
    assert out["ok"] is False
    assert out["refusal"]["code"] == "tool_refused"
    err_codes = [e["code"] for e in out["refusal"]["details"]["errors"]]
    assert "unknown_key" in err_codes


def test_as_t03_compile_success_returns_the_described_strategy():
    a = _assistant()
    out = a.handle("compile this strategy",
                   arguments={"strategy": _doc()})
    assert out["ok"] is True
    assert len(out["result"]["strategy_fingerprint"]) == 64
    assert out["result"]["warmup_bars"] == 41


def test_as_t04_research_enforces_the_same_strict_bars_bounds():
    a = _assistant()
    for bad in (99, 5001, True, "500"):
        out = a.handle("research this strategy",
                       arguments={"strategy": _doc(), "bars": bad})
        assert out["ok"] is False, bad
        assert "bars must be" in out["refusal"]["message"]


def test_as_t05_research_success_is_the_run_record():
    engine = _engine()
    for _ in range(80):
        engine.run_cycle()
    a = TradingAssistant(engine, None, None, grants=DEFAULT_GRANTS,
                         log_path=os.path.join(
                             tempfile.mkdtemp(prefix="asst-"),
                             "ops.jsonl"))
    out = a.handle("research this strategy",
                   arguments={"strategy": _doc(), "bars": 200})
    assert out["ok"] is True
    assert out["result"]["verdict"]["label"] in ("traded", "no_trades")


# ======================================================================
# AS-A: the assistant core (router + audit log)
# ======================================================================
def test_as_a01_router_is_deterministic_first_rule_wins():
    a = _assistant()
    for _ in range(3):
        out = a.handle("what is the paper account state?")
        assert out["tool"] == "paper.state"
    # audit is a MORE specific rule than state - it must win
    out = a.handle("show me the paper audit trail and state")
    assert out["tool"] == "paper.audit"


def test_as_a02_unmatched_utterance_is_a_helpful_refusal():
    a = _assistant()
    out = a.handle("tell me a joke")
    assert out["ok"] is False
    assert out["refusal"]["code"] == "unknown_intent"
    listed = {t["name"] for t in out["refusal"]["help"]["tools"]}
    assert "engine.state" in listed


def test_as_a03_same_text_same_tool_no_creativity():
    engine = _engine()
    reg = build_default_registry(engine)
    texts = ["engine state", "IS THE ENGINE HEALTHY?", "  paper  ",
             "validate this strategy", "compile it",
             "research this strategy over 900 bars",
             "show the audit trail", "live demo status"]
    for text in texts:                     # every text, every time
        for _ in range(2):
            name, _ = IntentRouter.match(text, reg)
            assert name is not None, text


def test_as_a04_input_guards_raise_value_errors():
    a = _assistant()
    with pytest.raises(ValueError):
        a.handle("   ")
    with pytest.raises(ValueError):
        a.handle(123)
    with pytest.raises(ValueError):
        a.handle("x" * (MAX_TEXT_CHARS + 1))
    with pytest.raises(ValueError):
        a.handle("state", arguments=["not", "a", "dict"])


def test_as_a05_every_operation_is_logged(tmp_path):
    a = _assistant(tmp_path)
    a.handle("engine state")                       # ok
    a.handle("show the audit trail")               # scope denied
    a.handle("tell me a joke")                     # unknown intent
    a.handle("compile this strategy",
             arguments={"strategy": _doc(typo=1)})  # tool refused
    log = a.read_log()
    assert len(log) == 4
    outcomes = [r["outcome"] for r in log]
    assert outcomes == ["ok", "scope_denied", "unknown_intent",
                        "tool_refused"]
    for rec in log:
        assert rec["ts"] and rec["session_id"] and rec["intent"] != ""


def test_as_a06_log_records_survive_readback_as_json(tmp_path):
    a = _assistant(tmp_path)
    a.handle("is the engine healthy?")
    a.handle("engine state")
    records = a.read_log()
    assert all(json.dumps(r) for r in records)     # JSON-safe
    assert [r["intent"] for r in records] == \
        ["engine.health", "engine.state"]


def test_as_a07_result_digest_is_bounded_in_the_log(tmp_path):
    a = _assistant(tmp_path)
    out = a.handle("engine state")
    assert len(json.dumps(out["result"])) > 100
    rec = a.read_log()[-1]
    assert len(json.dumps(rec.get("result_digest", {}))) <= 2100


def test_as_a08_broken_log_path_never_breaks_answering(tmp_path):
    a = TradingAssistant(_engine(), None, None,
                         grants=DEFAULT_GRANTS,
                         log_path="/proc/definitely/not/writable/x.jsonl")
    out = a.handle("engine state")
    assert out["ok"] is True
    assert a.log_errors >= 1


# ======================================================================
# AS-X: the API contract
# ======================================================================
def _client(tmp_path, assistant_block=None, config_extra=None):
    os.chdir(tmp_path)
    cfg = {
        "source": "simulator", "symbols": [SYM], "bar_minutes": 1,
        "symbol_class": {SYM: "crypto"},
        "class_costs": {"crypto": {"commission_bps": 1.0,
                                    "slippage_bps": 1.0,
                                    "spread_bps": 1.0}},
        "persist_path": "",
        "paper": {"enabled": False},
    }
    if assistant_block is not None:
        cfg["assistant"] = assistant_block
    if config_extra:
        cfg.update(config_extra)
    os.makedirs("config", exist_ok=True)
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    engine = build_engine(EngineConfig(persist_path=""))
    app = create_app(engine)
    return TestClient(app)


def test_as_x01_tools_endpoint_lists_the_closed_registry(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/assistant/tools")
    assert r.status_code == 200
    body = r.json()
    names = {t["name"] for t in body["tools"]}
    assert "strategy.validate" in names and "paper.state" in names
    assert body["granted"] == list(DEFAULT_GRANTS)


def test_as_x02_ask_routes_and_answers(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/assistant/ask",
               json={"text": "what is the engine state?"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["tool"] == "engine.state"


def test_as_x03_refusals_are_200_results_with_the_envelope(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/assistant/ask",
               json={"text": "show the audit trail"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["refusal"]["code"] == "scope_denied"
    assert body["refusal"]["missing"] == ["read:audit"]


def test_as_x04_malformed_envelopes_are_400_with_reasons(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/assistant/ask", json={"nope": True})
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "text_missing"
    r = c.post("/api/assistant/ask",
               json={"text": "state", "arguments": "nope"})
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "arguments_not_object"


def test_as_x05_404_when_the_assistant_is_disabled(tmp_path):
    c = _client(tmp_path, assistant_block={"enabled": False})
    assert c.get("/api/assistant/tools").status_code == 404
    r = c.post("/api/assistant/ask", json={"text": "engine state"})
    assert r.status_code == 404
    assert "assistant disabled" in r.json()["detail"]["error"]


def test_as_x06_unknown_assistant_config_key_is_loud(tmp_path):
    # the loader refuses the block (the documented gate) ...
    os.chdir(tmp_path)
    os.makedirs("config", exist_ok=True)
    with open("config/config.json", "w", encoding="utf-8") as fh:
        json.dump({"assistant": {"enabled": True, "nope": 1}}, fh)
    with pytest.raises(ValueError) as exc:
        load_assistant_settings(str(tmp_path / "config/config.json"))
    assert "unknown assistant settings" in str(exc.value)
    # ... and create_app turns that refusal into a startup failure
    with pytest.raises(RuntimeError) as exc:
        _client(tmp_path, assistant_block={"enabled": True, "nope": 1})
    assert "assistant config refused" in str(exc.value)


def test_as_x07_grants_from_config_shape_the_assistant(tmp_path):
    c = _client(tmp_path, assistant_block={
        "enabled": True, "grants": ["read:audit"]})
    r = c.get("/api/assistant/tools")
    assert r.json()["granted"] == ["read:audit"]
    # an engine-state question is now a SCOPE refusal
    r = c.post("/api/assistant/ask", json={"text": "engine state"})
    body = r.json()
    assert body["ok"] is False
    assert body["refusal"]["code"] == "scope_denied"
    assert body["refusal"]["missing"] == ["read:state"]


def test_as_x08_strategy_payloads_travel_in_arguments(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/assistant/ask", json={
        "text": "validate this strategy",
        "arguments": {"strategy": _doc()}})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["result"]["valid"] is True
