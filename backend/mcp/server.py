"""The MCP server (v1.9): JSON-RPC 2.0 over line-delimited stdio.

Implements the minimal, faithful MCP subset this project needs:
``initialize``, ``notifications/initialized`` (a notification - no
response), ``tools/list`` and ``tools/call``. Everything else is
``-32601 method not found``. Authentication: a per-request token
checked against the configured one (constant-time); scopes: the tool's
required scopes checked against the server's grants.
"""
from __future__ import annotations

import hmac
import json

from assistant.permissions import (DEFAULT_GRANTS, PermissionDenied,
                                   check_scopes, validate_grants)
from assistant.registry import ToolError

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "21-agent-trading-lab", "version": "1.9.0"}


class MCPError(Exception):
    """A protocol-level refusal with its JSON-RPC error code."""

    def __init__(self, code, message):
        self.code = int(code)
        super().__init__(message)


class MCPServer:
    """One MCP server over one tool registry, one token, one grant
    set, one operation log."""

    def __init__(self, registry, *, api_token, assistant=None,
                 grants=DEFAULT_GRANTS):
        if not api_token or not isinstance(api_token, str):
            raise MCPError(-32002,
                           "an mcp server requires a configured api_token "
                           "(a tokenless server exposing tools is refused)")
        self.registry = registry
        self.api_token = str(api_token)
        self.assistant = assistant        # may be None (log optional)
        self.grants = validate_grants(grants)

    # ---------------------------------------------------------------- auth
    def _authorized(self, params):
        if not isinstance(params, dict):
            return False
        token = params.get("token")
        if not isinstance(token, str):
            auth = params.get("auth")
            if isinstance(auth, str) and auth.lower().startswith(
                    "bearer "):
                token = auth[7:].strip()
        if not isinstance(token, str) or not token:
            return False
        return hmac.compare_digest(token, self.api_token)

    # ---------------------------------------------------------------- loop
    def run_stdio(self, stdin, stdout):
        """The line-delimited JSON-RPC loop (one request -> one
        response line; notifications produce no output)."""
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                response = self._error_response(None, -32700,
                                                "parse error")
            else:
                response = self.handle(request)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False)
                             + "\n")
                stdout.flush()

    # ------------------------------------------------------------- dispatch
    def handle(self, request):
        """One JSON-RPC request -> the response dict (None for
        notifications)."""
        if not isinstance(request, dict) or \
                request.get("jsonrpc") != "2.0":
            return self._error_response(None, -32600,
                                        "invalid request")
        req_id = request.get("id")
        is_notification = "id" not in request
        method = str(request.get("method", ""))
        params = request.get("params") or {}

        # authentication comes before ANY method (including
        # initialize - the server's identity is not free information)
        if not self._authorized(params):
            self._audit("mcp_auth_refused", method=method)
            return self._error_response(req_id, -32001,
                                        "unauthorized - a valid "
                                        "'token' param is required")

        try:
            result = self._dispatch(method, params)
        except MCPError as exc:
            self._audit("mcp_error", method=method, code=exc.code,
                        message=str(exc))
            return self._error_response(req_id, exc.code, str(exc))
        except PermissionDenied as exc:
            self._audit("mcp_scope_denied", method=method,
                        missing=list(exc.missing))
            return self._error_response(req_id, -32003, str(exc))
        except ToolError as exc:
            return self._error_response(req_id, -32002, str(exc))
        if method == "tools/call":
            # every successful tool execution is auditable too
            self._audit("mcp_tool_call", method=method, outcome="ok")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method, params):
        if method == "initialize":
            return {"protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "grantedScopes": list(self.grants)}
        if method == "notifications/initialized":
            return None                     # a notification: no result
        if method == "tools/list":
            return {"tools": self.registry.list()}
        if method == "tools/call":
            name = (params.get("name") or "")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise MCPError(-32602,
                               "tools/call arguments must be an object")
            tool = self.registry.get(name)
            check_scopes(tool.scopes, self.grants)
            result = tool.handler(arguments)
            return {"content": [{"type": "text",
                                 "text": json.dumps(
                                     result, default=str,
                                     ensure_ascii=False)}],
                    "isError": False}
        raise MCPError(-32601,
                       f"method not found: {method!r} (supported: "
                       "initialize, notifications/initialized, "
                       "tools/list, tools/call)")

    # ---------------------------------------------------------------- util
    def _audit(self, event, **facts):
        if self.assistant is None:
            return
        facts = dict(facts)
        outcome = facts.pop("outcome", None) or str(
            facts.get("code", "refused"))
        try:
            self.assistant._log({"session_id": "mcp",
                                  "input_kind": "mcp_jsonrpc",
                                  "text": event, "intent": event,
                                  "outcome": outcome, **facts})
        except Exception:
            pass                        # auditing must never break serving

    @staticmethod
    def _error_response(req_id, code, message):
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": int(code), "message": message}}
