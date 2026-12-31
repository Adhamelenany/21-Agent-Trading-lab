"""Live-trading boundary package.

Phase E: a DEMO-ONLY broker adapter with an explicit order state
machine, idempotent submit, Unknown-state recovery, partial fills,
cancel/replace and reconciliation. Real trading remains gated off by
``paper.adapter.LIVE_TRADING_ALLOWED = False`` and is NOT registered.
"""
from .demo_adapter import (  # noqa: F401
    ORDER_STATES, TERMINAL_STATES, DemoBrokerAdapter,
    InMemoryDemoTransport, LiveAdapterError, DemoTimeout,
)
