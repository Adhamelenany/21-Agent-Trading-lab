"""``python -m mcp`` (from backend/): run the MCP server on stdio.

Reads the ``mcp`` block from config/config.json (the SAME file the
engine reads):

    {
      "mcp": {
        "enabled": true,
        "api_token": "a-long-random-secret",
        "grants": ["read:state", "read:paper", "read:strategy"],
        "log_path": "state/assistant_operations.jsonl"
      }
    }

Refuses to start when the block is disabled or the token is missing/
empty - a tokenless tool server is not an option. Every request then
carries {"token": "..."} in params (or an ``auth: Bearer ...`` field).
"""
from __future__ import annotations

import json
import os
import sys

DEFAULT_CONFIG = "config/config.json"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = argv[0] if argv else DEFAULT_CONFIG
    with open(config_path, "r", encoding="utf-8") as fh:
        block = (json.load(fh) or {}).get("mcp") or {}
    if not block.get("enabled", False):
        print("mcp disabled in config (mcp.enabled) - refusing to "
              "start", file=sys.stderr)
        return 2
    token = str(block.get("api_token") or "")
    if not token:
        print("mcp.api_token is missing - a tokenless tool server is "
              "refused", file=sys.stderr)
        return 2

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from engine.config import EngineConfig
    from engine.pipeline import build_engine
    from paper import settings as paper_settings
    from live import settings as live_settings
    from assistant import TradingAssistant
    from assistant.permissions import DEFAULT_GRANTS
    from assistant.registry import build_default_registry
    from strategy import compile_strategy
    from mcp.server import MCPServer

    engine = build_engine(EngineConfig(
        persist_path="state/engine_state.json",
        execution_mode="paper"))
    paper = paper_settings.build_paper_broker(engine)
    live_demo = live_settings.build_live_demo(engine)
    assistant = TradingAssistant(
        engine, paper, live_demo,
        grants=block.get("grants", DEFAULT_GRANTS),
        log_path=block.get("log_path",
                           "state/assistant_operations.jsonl"))
    server = MCPServer(assistant.registry, api_token=token,
                       assistant=assistant,
                       grants=assistant.grants)
    server.run_stdio(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
