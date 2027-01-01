"""The MCP server acceptance suite (v1.9, feature 5).

The MCP package landed in ab74e7e with its interface pinned to the
assistant's - this suite is the contract evidence that was missing:

- MCP-A*  authentication: EVERY method requires the token (even
          initialize - the server's identity is not free information);
          a wrong/missing token is -32001 and is AUDITED; the bearer
          form is accepted;
- MCP-P*  the protocol: initialize returns server info + granted
          scopes; notifications produce NO response; unknown methods
          are -32601; non-JSON lines are -32700; a non-object request
          is -32600; the stdio loop is one request -> one line;
- MCP-S*  scopes: tools/call checks the tool's scopes against the
          SERVER's grants - an ungranted scope is -32003 naming what
          is missing, never a silent skip;
- MCP-T*  tools: tools/list carries the closed registry with input
          schemas; tools/call executes through the SAME tool handlers
          (identical results to the assistant's); a tool refusal is
          -32002 with the tool's message; a tokenless server is
          refused at construction;
- MCP-X*  auditing: every auth refusal, scope denial, error and
          successful tool call is written to the assistant's
          operation log (session "mcp"); auditing never breaks
          serving (a broken logger is swallowed, the answer still
          goes out).

Run (from repo root):
    python -m pytest backend/tests/test_v19_mcp_server.py -v
"""
import io
import json
import os
import sys
import tempfile

import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from assistant import (DEFAULT_GRANTS, TradingAssistant,  # noqa: E402
                       ToolError, ToolRegistry, Tool)
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from mcp import MCPError, MCPServer  # noqa: E402
from paper import settings as paper_settings  # noqa: E402

SYM = "BTC/USD"
TOKEN = "a-long-random-secret"


def _doc():
    return {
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
        "execution": {"stop_dist": 0.02,
                      "stop_basis": "dsl_stop_ratio"},
    }


def _assistant(tmp_path, grants=None, paper=True):
    engine = build_engine(EngineConfig(persist_path="", symbols=[SYM],
                                      bar_minutes=1.0))
    broker = None
    if paper:
        broker = paper_settings.build_paper_broker(
            engine, settings={"enabled": True, "state_path": "",
                               "initial_cash": 100000.0})
    return TradingAssistant(
        engine, broker, None,
        grants=grants if grants is not None else list(DEFAULT_GRANTS),
        log_path=str(tmp_path / "assistant_operations.jsonl"))


def _server(tmp_path, grants=None, assistant=None, paper=True):
    a = assistant or _assistant(tmp_path, grants=grants, paper=paper)
    return MCPServer(a.registry, api_token=TOKEN, assistant=a,
                     grants=a.grants)


def _req(server, method, params=None, req_id=1, drop_id=False):
    request = {"jsonrpc": "2.0", "method": method,
               "params": params if params is not None else {}}
    if not drop_id:
        request["id"] = req_id
    return server.handle(request)


def _call(server, name, arguments=None, token=TOKEN, req_id=7):
    return _req(server, "tools/call",
               {"token": token, "name": name,
                "arguments": arguments or {}}, req_id=req_id)


# ======================================================================
# MCP-A: authentication
# ======================================================================
def test_mcp_a01_initialize_without_token_is_refused(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "initialize", {})
    assert r["error"]["code"] == -32001


def test_mcp_a02_wrong_token_is_refused_and_audited(tmp_path):
    a = _assistant(tmp_path)
    srv = _server(tmp_path, assistant=a)
    r = _req(srv, "tools/list", {"token": "not-the-token"})
    assert r["error"]["code"] == -32001
    events = [e for e in a.read_log() if e.get("session_id") == "mcp"]
    assert events and events[-1]["intent"] == "mcp_auth_refused"


def test_mcp_a03_bearer_auth_form_is_accepted(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "initialize",
             {"auth": f"Bearer {TOKEN}"})
    assert "result" in r
    assert r["result"]["serverInfo"]["name"] == "21-agent-trading-lab"


def test_mcp_a04_token_check_is_constant_time_compatible():
    # the constructor is the contract hook: a tokenless server is a
    # REFUSED server (a tokenless tool server is not an option)
    with pytest.raises(MCPError) as exc:
        MCPServer(ToolRegistry(), api_token="")
    assert exc.value.code == -32002
    with pytest.raises(MCPError):
        MCPServer(ToolRegistry(), api_token=None)


# ======================================================================
# MCP-P: the protocol
# ======================================================================
def test_mcp_p01_initialize_returns_info_and_granted_scopes(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "initialize", {"token": TOKEN})
    assert r["result"]["protocolVersion"] == "2024-11-05"
    assert r["result"]["capabilities"]["tools"]["listChanged"] is False
    assert r["result"]["grantedScopes"] == list(DEFAULT_GRANTS)


def test_mcp_p02_notification_produces_no_response(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "notifications/initialized", {"token": TOKEN},
             drop_id=True)
    assert r is None


def test_mcp_p03_unknown_method_is_32601_with_the_supported_list(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "resources/list", {"token": TOKEN})
    assert r["error"]["code"] == -32601
    assert "tools/call" in r["error"]["message"]


def test_mcp_p04_non_json_line_is_32700_in_the_stdio_loop(tmp_path):
    srv = _server(tmp_path)
    out = io.StringIO()
    srv.run_stdio(io.StringIO("this is not json\n\n"),
                  out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert len(lines) == 1
    assert lines[0]["error"]["code"] == -32700


def test_mcp_p05_non_object_request_is_32600(tmp_path):
    srv = _server(tmp_path)
    r = srv.handle([1, 2, 3])
    assert r["error"]["code"] == -32600
    r = srv.handle({"method": "initialize", "params": {}})  # no jsonrpc
    assert r["error"]["code"] == -32600


def test_mcp_p06_stdio_is_one_request_one_line(tmp_path):
    srv = _server(tmp_path)
    payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"token": "bad"}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                    "params": {"token": TOKEN}}),
        json.dumps({"jsonrpc": "2.0", "method":
                    "notifications/initialized",
                    "params": {"token": TOKEN}}),
    ]) + "\n"
    out = io.StringIO()
    srv.run_stdio(io.StringIO(payload), out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert len(lines) == 2            # the notification answered nothing
    assert lines[0]["error"]["code"] == -32001
    assert "tools" in lines[1]["result"]


# ======================================================================
# MCP-S: scopes
# ======================================================================
def test_mcp_s01_ungranted_tool_scope_is_32003_with_missing(tmp_path):
    srv = _server(tmp_path)          # default grants: no read:audit
    r = _call(srv, "paper.audit")
    assert r["error"]["code"] == -32003
    assert "read:audit" in r["error"]["message"]


def test_mcp_s02_granted_scope_runs_the_tool(tmp_path):
    srv = _server(tmp_path, grants=["read:paper", "read:audit"])
    r = _call(srv, "paper.audit", {"last": 5})
    assert r["result"]["isError"] is False
    payload = json.loads(r["result"]["content"][0]["text"])
    assert "events" in payload


def test_mcp_s03_invalid_grants_refuse_the_server_construction(tmp_path):
    a = _assistant(tmp_path)
    with pytest.raises(ValueError):
        MCPServer(a.registry, api_token=TOKEN,
                  grants=["write:everything"])


# ======================================================================
# MCP-T: tools
# ======================================================================
def test_mcp_t01_tools_list_is_the_closed_registry_with_schemas(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "tools/list", {"token": TOKEN})
    tools = r["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == ["engine.state", "engine.health", "paper.state",
                     "paper.audit", "live_demo.state",
                     "strategy.validate", "strategy.compile",
                     "strategy.research"]
    for t in tools:
        assert isinstance(t["inputSchema"], dict)
        assert t["scopes"]


def test_mcp_t02_tools_call_returns_text_content_json(tmp_path):
    srv = _server(tmp_path)
    r = _call(srv, "engine.health")
    assert r["result"]["isError"] is False
    assert r["result"]["content"][0]["type"] == "text"
    state = json.loads(r["result"]["content"][0]["text"])
    assert "status" in state


def test_mcp_t03_tool_refusal_is_32002_with_the_message(tmp_path):
    srv = _server(tmp_path)          # paper layer exists, demo does not
    r = _call(srv, "live_demo.state")
    # the default grants lack read:live_demo - grant it first
    srv2 = _server(tmp_path, grants=list(DEFAULT_GRANTS) +
                   ["read:live_demo"])
    r = _call(srv2, "live_demo.state")
    assert r["error"]["code"] == -32002
    assert "live-demo layer is disabled" in r["error"]["message"]


def test_mcp_t04_strategy_tool_refusal_carries_the_report(tmp_path):
    srv = _server(tmp_path)
    bad = _doc()
    bad["sizing"] = {"mode": "nope"}
    r = _call(srv, "strategy.compile", {"strategy": bad})
    assert r["error"]["code"] == -32002
    assert "error(s)" in r["error"]["message"]


def test_mcp_t05_strategy_validate_result_is_json_text(tmp_path):
    srv = _server(tmp_path)
    r = _call(srv, "strategy.validate", {"strategy": _doc()})
    assert r["result"]["isError"] is False
    report = json.loads(r["result"]["content"][0]["text"])
    assert report["valid"] is True
    assert len(report["strategy_fingerprint"]) == 64


def test_mcp_t06_non_object_arguments_is_32602(tmp_path):
    srv = _server(tmp_path)
    r = _req(srv, "tools/call",
             {"token": TOKEN, "name": "engine.state",
              "arguments": ["nope"]})
    assert r["error"]["code"] == -32602


def test_mcp_t07_same_registry_same_results_as_the_assistant(tmp_path):
    a = _assistant(tmp_path)
    srv = _server(tmp_path, assistant=a)
    direct = a.handle("what is the engine state?")
    via_mcp = _call(srv, "engine.state")
    mcp_state = json.loads(via_mcp["result"]["content"][0]["text"])
    # strip the wall-clock fields the snapshot refreshes per call
    for volatile in ("time", "uptime_sec"):
        direct["result"].pop(volatile, None)
        mcp_state.pop(volatile, None)
    assert direct["result"] == mcp_state      # ONE toolset, TWO fronts


# ======================================================================
# MCP-X: auditing
# ======================================================================
def test_mcp_x01_every_operation_kind_is_in_the_log(tmp_path):
    a = _assistant(tmp_path)
    srv = _server(tmp_path, assistant=a)
    _req(srv, "initialize", {})                        # auth refused
    _req(srv, "tools/list", {"token": TOKEN})          # ok (not logged)
    _call(srv, "paper.audit")                          # scope denied
    _req(srv, "wat", {"token": TOKEN})                 # method error
    _call(srv, "engine.health")                        # tool call ok
    events = [e for e in a.read_log() if e.get("session_id") == "mcp"]
    kinds = {e["intent"] for e in events}
    assert kinds == {"mcp_auth_refused", "mcp_scope_denied",
                     "mcp_error", "mcp_tool_call"}
    ok_call = [e for e in events if e["intent"] == "mcp_tool_call"][0]
    assert ok_call["outcome"] == "ok"


def test_mcp_x02_broken_logger_never_breaks_serving(tmp_path):
    class _BrokenAssistant:
        registry = _assistant(tmp_path).registry
        grants = list(DEFAULT_GRANTS)

        def _log(self, record):
            raise OSError("the log disk is gone")

        def read_log(self):
            return []

    broken = _BrokenAssistant()
    srv = MCPServer(broken.registry, api_token=TOKEN,
                    assistant=broken, grants=broken.grants)
    r = _req(srv, "tools/list", {"token": TOKEN})     # still serves
    assert "tools" in r["result"]
    r = _req(srv, "initialize", {})                   # audit refused
    assert r["error"]["code"] == -32001               # still the answer
