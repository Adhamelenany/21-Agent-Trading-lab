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


# ======================================================================
# Gate E (v1.9): the LIVE REAL execution path - live_real settings.
#
# The block is OFF by default and ships in NO config file. Enabling it
# is a five-gate sequence (see live/real_adapter.py): the config block
# below (enabled + the exact typed acknowledgement), credentials from
# the ENVIRONMENT (never the repo, never a config file), the shipped-
# off code constant LIVE_TRADING_ALLOWED flipped by an approved
# change, a real https:// endpoint, and the runtime arming action.
#
#     {
#       "live_real": {
#         "enabled": true,
#         "endpoint": "https://broker.example.com",
#         "acknowledgement": "I ACCEPT REAL-MONEY RISK AND THE LOSS OF MY DEPOSIT",
#         "state_path": "state/live_real_state.json",
#         "symbols": [],
#         "account_id": "live-real",
#         "timeout_sec": 5.0,
#         "allow_insecure_http": false,
#         "max_open_orders": 10,
#         "max_order_qty": 1.0,
#         "max_net_position_qty": 2.0,
#         "max_order_notional": 25000.0,
#         "expect_account_id": "",
#         "min_account_equity": 0.0
#       }
#     }
#
# Unknown keys are a loud error - the same contract as every other
# block. A wrong acknowledgement is refused loudly, never downgraded.
# ======================================================================
try:                            # package-style vs sys.path-style import
    from .real_adapter import (ARM_PHRASE, ENV_API_KEY, ENV_API_SECRET,
                               REQUIRED_ACKNOWLEDGEMENT,
                               RealBrokerAdapter, RealHTTPTransport,
                               _is_loopback)
except ImportError:             # 'backend' as the sys.path root
    from live.real_adapter import (ARM_PHRASE, ENV_API_KEY,  # type: ignore
                                   ENV_API_SECRET,
                                   REQUIRED_ACKNOWLEDGEMENT,
                                   RealBrokerAdapter, RealHTTPTransport,
                                   _is_loopback)


def _host_of(endpoint):
    import urllib.parse
    try:
        return urllib.parse.urlparse(str(endpoint)).hostname or ""
    except ValueError:
        return ""

REAL_DEFAULTS = {
    "enabled": False,
    "endpoint": "",              # a real https:// broker endpoint
    "acknowledgement": "",       # must equal REQUIRED_ACKNOWLEDGEMENT
    "state_path": "state/live_real_state.json",
    "symbols": [],
    "account_id": "live-real",
    "timeout_sec": 5.0,
    "allow_insecure_http": False,   # local test harness ONLY, declared
    # v2.0 (Gate F, review P0-2): the real account's own exposure
    # limits - enforced by the risk gate wired into EVERY
    # config-built real adapter (live/risk_gate.py).
    "max_open_orders": 10,          # non-terminal orders, hard cap
    "max_order_qty": 1.0,           # per-order quantity cap
    "max_net_position_qty": 2.0,    # |net position| per symbol
    "max_order_notional": 25000.0,  # qty * price proof, hard cap
    # v2.0 (Gate F, review P0-5): the account expectations verified
    # at arming - identity (the broker-reported account must MATCH
    # when declared) and the equity floor.
    "expect_account_id": "",        # "" = no identity pin configured
    "min_account_equity": 0.0,      # 0.0 = no equity floor configured
}

_ALLOWED_REAL_KEYS = set(REAL_DEFAULTS)


def _validate_real_settings(out):
    """Loud validation of the live_real block (v2.0 Gate F): the
    typed limits are checked at CONFIG-READ time, so a bad value is
    a startup refusal - never a silently-clamped or ignored limit."""
    if not str(out.get("state_path", "")).strip():
        raise ValueError(
            "live_real.state_path must name a writable file - the REAL "
            "adapter refuses to run without a durable state path (an "
            "adapter that cannot durably record its state must never "
            "send real orders)")
    if not isinstance(out.get("allow_insecure_http", False), bool):
        raise ValueError("live_real.allow_insecure_http must be a "
                         "boolean")
    for key in ("max_open_orders",):
        val = out.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise ValueError(
                f"live_real.{key} must be a positive integer (got "
                f"{val!r})")
    for key in ("max_order_qty", "max_net_position_qty",
                "max_order_notional", "min_account_equity"):
        val = out.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) \
                or not _finite(val) or float(val) < 0:
            raise ValueError(
                f"live_real.{key} must be a finite non-negative number "
                f"(got {val!r})")
    for key in ("max_order_qty", "max_net_position_qty",
                "max_order_notional"):
        if float(out.get(key, 0.0)) <= 0:
            raise ValueError(
                f"live_real.{key} must be a positive limit (got "
                f"{out.get(key)!r})")
    if not isinstance(out.get("expect_account_id", ""), str):
        raise ValueError("live_real.expect_account_id must be a string")
    return out


def _finite(val):
    try:
        import math as _math
        return _math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def load_live_real_settings(config_path=DEFAULT_CONFIG_PATH):
    """Read the optional ``live_real`` block with loud validation."""
    out = dict(REAL_DEFAULTS)
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        block = raw.get("live_real", {}) \
            if isinstance(raw, dict) else {}
        if not isinstance(block, dict):
            raise ValueError("config 'live_real' block must be an object")
        unknown = sorted(set(block) - _ALLOWED_REAL_KEYS)
        if unknown:
            raise ValueError(
                f"unknown live_real key(s) {unknown} - allowed: "
                f"{sorted(_ALLOWED_REAL_KEYS)}")
        out.update(block)
    return _validate_real_settings(out)


def build_live_real(engine, settings=None,
                    config_path=DEFAULT_CONFIG_PATH):
    """Gate E: build the REAL adapter. Returns None when the layer is
    disabled in config (the default). A partially-armed config is a
    LOUD startup refusal, never a silent downgrade:

    - enabled without the flipped code constant -> RuntimeError;
    - a wrong/missing acknowledgement -> ValueError;
    - missing environment credentials -> ValueError;
    - a non-real endpoint (or undeclared plain http) -> ValueError.

    On success the adapter is registered through the official
    ``register_adapter(..., allow_live=True)`` gate and still starts
    DISARMED - the runtime arming action is a further, explicit step
    that never survives a restart."""
    settings = settings or load_live_real_settings(config_path)
    if not settings.get("enabled", False):
        return None
    # Gate 2: the typed acknowledgement - exact match, no default.
    ack = str(settings.get("acknowledgement", ""))
    if ack != REQUIRED_ACKNOWLEDGEMENT:
        raise ValueError(
            "live_real.acknowledgement must be the exact typed "
            f"statement {REQUIRED_ACKNOWLEDGEMENT!r} - enabling real "
            "trading is a deliberate operator decision, never a "
            "default")
    # Gate 5: the endpoint - a real https:// broker (plain http only
    # for a declared LOCAL test harness - v2.0 Gate F enforces the
    # loopback boundary IN THE CODE: a declared insecure endpoint
    # that points anywhere but localhost is a loud refusal).
    endpoint = str(settings.get("endpoint", ""))
    insecure = bool(settings.get("allow_insecure_http", False))
    if not endpoint.startswith(("https://", "http://")):
        raise ValueError(
            "live_real.endpoint must be a real broker endpoint "
            "(https://host:port) - got "
            f"{endpoint!r}; demo-scoped endpoints belong to the "
            "live_demo block")
    if endpoint.startswith("http://") and not insecure:
        raise ValueError(
            "live_real.endpoint uses plain http - that is only "
            "accepted for a declared local test harness "
            "(allow_insecure_http=true); a real broker endpoint must "
            "be https://")
    if endpoint.startswith("http://") and insecure \
            and not _is_loopback(endpoint):
        raise ValueError(
            "allow_insecure_http is for a LOCAL loopback test harness "
            "only - the plain-http live_real endpoint resolves to "
            f"{_host_of(endpoint)!r}, not loopback (use https:// for "
            "any real broker host; the credential headers must never "
            "cross an unencrypted network hop)")
    # Gate 3: credentials from the environment ONLY.
    api_key = os.environ.get(ENV_API_KEY, "")
    api_secret = os.environ.get(ENV_API_SECRET, "")
    if not api_key or not api_secret:
        raise ValueError(
            f"live_real requires the credentials {ENV_API_KEY} and "
            f"{ENV_API_SECRET} in the ENVIRONMENT - credentials are "
            "never stored in the repo or the config file")
    # Gate 1 runs inside RealBrokerAdapter's construction (via the
    # _validate_endpoint hook): LIVE_TRADING_ALLOWED ships False and
    # the adapter refuses to construct until it is flipped by an
    # approved change.
    transport = RealHTTPTransport(
        endpoint, api_key=api_key, api_secret=api_secret,
        timeout=float(settings.get("timeout_sec", 5.0)),
        allow_insecure_http=insecure)
    symbols = list(settings.get("symbols") or [])
    if not symbols:
        symbols = list(getattr(engine.config, "symbols", []) or [])
    state_path = str(settings.get("state_path",
                                  REAL_DEFAULTS["state_path"]))
    if not state_path.strip():
        # v2.0 (Gate F, review P0-1): also refused at BUILD time (the
        # load-time validation catches the config file; this catches
        # direct programmatic calls) - never a silent no-op persist.
        raise ValueError(
            "live_real.state_path must name a writable file - the REAL "
            "adapter refuses to run without a durable state path")
    if state_path and os.path.exists(state_path):
        adapter = RealBrokerAdapter.restore(state_path, transport,
                                            symbols=symbols)
    else:
        adapter = RealBrokerAdapter(
            transport, symbols=symbols, state_path=state_path,
            account_id=str(settings.get("account_id", "live-real")),
            expect_account_id=str(settings.get("expect_account_id",
                                               "")),
            min_account_equity=float(
                settings.get("min_account_equity", 0.0)))
    # v2.0 (Gate F, review P0-2): the ORDER RISK GATE - wired into
    # EVERY config-built real adapter, both fresh and restored. The
    # client cannot bypass the engine's risk limits by calling the
    # REST route: the gate lives INSIDE the adapter, so /api/live/
    # real/order, a direct adapter call - every path a real order
    # can take - runs the same decision first.
    try:
        from .risk_gate import RealOrderRiskGate
    except ImportError:
        from risk_gate import RealOrderRiskGate  # type: ignore
    adapter.risk_gate = RealOrderRiskGate(
        engine, adapter,
        limits={"max_open_orders": settings.get("max_open_orders", 10),
                "max_order_qty": settings.get("max_order_qty", 1.0),
                "max_net_position_qty": settings.get(
                    "max_net_position_qty", 2.0),
                "max_order_notional": settings.get(
                    "max_order_notional", 25000.0)})
    # restore() drops the arming (fail-safe) and the account/equity
    # expectations are runtime wiring too - re-applied here so a
    # restored adapter keeps the SAME verified-arm contract.
    adapter.expect_account_id = str(settings.get("expect_account_id",
                                                 ""))
    adapter.min_account_equity = float(
        settings.get("min_account_equity", 0.0))
    # The official registration gate: allow_live=True is refused by
    # paper.adapter.register_adapter unless the shipped-off constant
    # has been flipped - the registry never contains a real adapter by
    # accident.
    try:
        from ..paper.adapter import register_adapter
    except ImportError:
        from paper.adapter import register_adapter  # type: ignore
    register_adapter("live_real", RealBrokerAdapter, allow_live=True)
    return adapter


__all__ = [  # re-exported for the API layer + tests
    "ARM_PHRASE", "REQUIRED_ACKNOWLEDGEMENT",
    "load_live_real_settings", "build_live_real",
]
