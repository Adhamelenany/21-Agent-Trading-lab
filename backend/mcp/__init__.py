"""The MCP package (v1.9, feature 5 of the remaining five).

A Model Context Protocol server exposing the SAME closed tool
registry the AI Assistant uses, over line-delimited JSON-RPC 2.0 on
stdio:

    $ python -m mcp   (from backend/, with config/config.json's
                       "mcp" block enabled + a token)

Contract:
- ``initialize`` -> server info + capabilities;
- ``tools/list`` -> the tool definitions (name, description,
  inputSchema, required scopes);
- ``tools/call``  -> executes one tool under the server's GRANTED
  scopes - a scope the server was not granted is a JSON-RPC error,
  never a silent skip;
- AUTHENTICATION: every request must carry the configured token
  ({"jsonrpc": "2.0", "id": 1, "method": "...", "params":
  {"token": "..."}}) or an ``Authorization: Bearer <token>``-style
  ``auth`` field - an unknown/missing token is error -32001 and is
  ALSO written to the assistant operation log (v1.9: the external
  tool integration is permissioned AND auditable).

Real trading is unaffected: the toolset is the assistant's safe
subset over the same engine contracts.
"""
from .server import MCPServer, MCPError  # noqa: F401
