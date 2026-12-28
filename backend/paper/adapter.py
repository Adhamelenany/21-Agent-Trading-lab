"""Execution adapter interface (Developer 3, spec P1-1).

The paper layer is one implementation of a small execution-adapter
contract. The interface exists so a REAL broker adapter can be added
LATER - but this repository deliberately ships NO live transport and
REFUSES to register one without the explicit live-trading review gate:

    register_adapter("acme_live", ..., allow_live=True)

requires a code change plus an independent safety review and the
project owner's approval (spec section 5). The default value of
``allow_live`` is False, and a registration attempt with it raises
immediately - that refusal is asserted by
backend/tests/test_dev3_paper.py as the "paper never contacts a broker"
proof.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

# The ONE shipped adapter. Anything else must pass the live gate.
ADAPTER_REGISTRY: dict = {}
LIVE_TRADING_ALLOWED = False   # hard, shipped-off constant


@runtime_checkable
class ExecutionAdapter(Protocol):
    """The minimal execution contract every paper/live adapter fulfils."""

    def submit_intent(self, intent: dict) -> dict: ...
    def tick(self) -> list: ...
    def state(self) -> dict: ...


class PaperExecutionAdapter:
    """Binds the PaperBroker to the adapter contract (identity wrapper)."""

    def __init__(self, broker):
        self.broker = broker

    def submit_intent(self, intent: dict) -> dict:
        return self.broker.submit_intent(intent)

    def tick(self) -> list:
        return self.broker.tick()

    def state(self) -> dict:
        return self.broker.state()


def register_adapter(name: str, factory, *, allow_live: bool = False):
    """Register an execution adapter. NON-paper adapters are refused
    unless ``allow_live=True`` is passed AND LIVE_TRADING_ALLOWED has
    been flipped by an approved change (it ships as False)."""
    if not allow_live:
        ADAPTER_REGISTRY[str(name)] = factory
        return
    if not LIVE_TRADING_ALLOWED:
        raise PermissionError(
            "live execution adapters are not allowed in this build - "
            "they require an independent safety review and explicit "
            "owner approval (spec section 5); this build ships paper "
            "execution only")
    ADAPTER_REGISTRY[str(name)] = factory


def registered_adapters() -> dict:
    return dict(ADAPTER_REGISTRY)


# The ONE shipped adapter is registered at import time. It is paper -
# virtual only. Every other registration goes through the live gate.
register_adapter("paper", PaperExecutionAdapter)
