"""Live-demo settings + wiring (Gate B, v1.9).

Reads the optional ``live_demo`` block from the SAME user config file
the engine reads (config/config.json) - without touching engine
files. Unknown keys are a loud error (the same contract the paper
layer uses) so a typo never silently runs with defaults:

    {
      "live_demo": {
        "enabled": true,
        "endpoint": "demo://in-memory",      # or "demo-http://127.0.0.1:8787"
        "state_path": "state/live_demo_state.json",
        "symbols": ["BTC/USD", "XAU/USD"],
        "account_id": "live-demo",
        "timeout_sec": 5.0
      }
    }

The block is OFF by default: the demo adapter exists only when the
operator explicitly enables it. Real trading remains gated off by
``paper.adapter.LIVE_TRADING_ALLOWED = False`` - every endpoint here
must stay demo-scoped (``demo://``, ``demo-http://``, ``demo-https://``).
"""
from __future__ import annotations

import json
import os

try:                            # package-style vs sys.path-style import
    from .demo_adapter import DemoBrokerAdapter, InMemoryDemoTransport
    from .http_transport import HTTPDemoTransport
    from .sandbox_server import SandboxBrokerServer   # noqa: F401
except ImportError:             # 'backend' as the sys.path root
    from live.demo_adapter import DemoBrokerAdapter, InMemoryDemoTransport
    from live.http_transport import HTTPDemoTransport
    from live.sandbox_server import SandboxBrokerServer   # noqa: F401

DEFAULT_CONFIG_PATH = "config/config.json"

DEFAULTS = {
    "enabled": False,
    "endpoint": "demo://in-memory",
    "state_path": "state/live_demo_state.json",
    "symbols": [],
    "account_id": "live-demo",
    "timeout_sec": 5.0,
}

_ALLOWED_KEYS = set(DEFAULTS)

# endpoints the wiring accepts - all demo-scoped, enforced AGAIN by the
# adapter's construction guard
_DEMO_ENDPOINTS = ("demo://", "demo-http://", "demo-https://")


def load_live_demo_settings(config_path=DEFAULT_CONFIG_PATH) -> dict:
    """The validated ``live_demo`` block (defaults when absent)."""
    block = {}
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            full = json.load(fh)
        if isinstance(full, dict) and isinstance(full.get("live_demo"),
                                                dict):
            block = full["live_demo"]
    unknown = sorted(set(block) - _ALLOWED_KEYS)
    if unknown:
        raise ValueError(
            f"unknown live_demo key(s) {unknown} - allowed: "
            f"{sorted(_ALLOWED_KEYS)}")
    out = dict(DEFAULTS)
    out.update(block)
    return out


def build_live_demo(engine, settings=None,
                    config_path=DEFAULT_CONFIG_PATH):
    """Create (or restore) the demo broker adapter. Returns None when
    the operator disabled the live-demo layer in config (the default).

    A ``demo://in-memory`` endpoint wires the in-process transport; a
    ``demo-http://host:port`` endpoint wires the REAL-socket sandbox
    transport (Gate B). A non-demo endpoint is refused loudly - both
    here and again inside the adapter's construction guard."""
    settings = settings or load_live_demo_settings(config_path)
    if not settings.get("enabled", False):
        return None
    endpoint = str(settings.get("endpoint", DEFAULTS["endpoint"]))
    if not endpoint.startswith(_DEMO_ENDPOINTS):
        raise ValueError(
            "live_demo.endpoint must stay demo-scoped (demo://, "
            f"demo-http:// or demo-https://) - got {endpoint!r}; real "
            "broker endpoints are refused in this build")
    if endpoint == "demo://in-memory":
        transport = InMemoryDemoTransport()
    else:
        transport = HTTPDemoTransport(
            endpoint, timeout=float(settings.get("timeout_sec", 5.0)))
    symbols = list(settings.get("symbols") or [])
    if not symbols:
        symbols = list(getattr(engine.config, "symbols", []) or [])
    state_path = str(settings.get("state_path",
                                 DEFAULTS["state_path"]))
    if state_path and os.path.exists(state_path):
        return DemoBrokerAdapter.restore(state_path, transport,
                                         symbols=symbols)
    return DemoBrokerAdapter(
        transport, symbols=symbols, state_path=state_path,
        account_id=str(settings.get("account_id", "live-demo")))
