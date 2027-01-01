"""The AI Assistant package (v1.9, feature 4 of the remaining five).

A deterministic, permissioned, auditable assistant over the lab's
own contracts - and the SAME closed tool registry the MCP server
(feature 5) exposes over JSON-RPC:

- ``permissions``: the closed scope catalogue, the conservative
  default grants, and the loud check path (an ungranted tool is a
  refusal naming what is missing, never a silent skip);
- ``registry``: the closed toolset - engine.state / engine.health /
  paper.state / paper.audit / live_demo.state / strategy.validate /
  strategy.compile / strategy.research. READ-ONLY by construction:
  no tool moves capital, flips a switch or deploys anything;
- ``core.TradingAssistant``: the deterministic intent router +
  the append-only operation log every assistant AND MCP operation
  is written to;
- ``settings``: the optional ``assistant`` config block (unknown
  keys are loud errors; grants are validated at startup).

What "AI" means here: a rule-based router with a fixed vocabulary -
no model calls, no network, no eval. The same utterance always
routes to the same tool; nothing outside the registry is reachable;
every operation is logged. Auditability over creativity.
"""
from .core import IntentRouter, TradingAssistant, _bounded  # noqa: F401
from .permissions import (DEFAULT_GRANTS, KNOWN_SCOPES,  # noqa: F401
                          PermissionDenied, check_scopes,
                          validate_grants)
from .registry import (Tool, ToolError, ToolRegistry,  # noqa: F401
                       build_default_registry)
from .settings import (build_assistant,  # noqa: F401
                       load_assistant_settings)

__all__ = [
    "TradingAssistant", "IntentRouter",
    "Tool", "ToolError", "ToolRegistry", "build_default_registry",
    "DEFAULT_GRANTS", "KNOWN_SCOPES", "PermissionDenied",
    "check_scopes", "validate_grants",
    "build_assistant", "load_assistant_settings",
]
