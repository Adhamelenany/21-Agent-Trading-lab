"""Live-trading boundary package.

Phase E: a DEMO-ONLY broker adapter with an explicit order state
machine, idempotent submit, Unknown-state recovery, partial fills,
cancel/replace and reconciliation. Real trading remains gated off by
``paper.adapter.LIVE_TRADING_ALLOWED = False`` and is NOT registered.

v1.9 (Gate B): the demo path is COMPLETE over a REAL wire -
``SandboxBrokerServer`` is a stdlib HTTP broker and
``HTTPDemoTransport`` speaks to it (real sockets, real JSON, still
demo-scoped: only ``demo://`` / ``demo-http://`` / ``demo-https://``
endpoints are accepted anywhere). The stop contract travels
end-to-end and every mutating call reports its durability honestly.
"""
from .demo_adapter import (  # noqa: F401
    ORDER_STATES, TERMINAL_STATES, DemoBrokerAdapter,
    InMemoryDemoTransport, LiveAdapterError, DemoTimeout,
)
from .http_transport import HTTPDemoTransport  # noqa: F401
from .real_adapter import (  # noqa: F401
    ARM_PHRASE, REQUIRED_ACKNOWLEDGEMENT, RealBrokerAdapter,
    RealHTTPTransport,
)
from .risk_gate import RealOrderRiskGate  # noqa: F401
from .sandbox_server import SandboxBrokerServer  # noqa: F401
