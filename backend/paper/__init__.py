"""Paper Trading layer (Developer 3, spec P1-1).

A completely ISOLATED virtual execution layer:
- its own account (cash / positions / ledger), separate from the engine's
  simulator portfolio and from any real account;
- a documented order cycle: intent -> risk decision -> queued -> paper
  fill/reject -> position update -> trade/ledger -> audit event;
- assumed costs (commission / spread / slippage) clearly labelled as
  ASSUMED, never presented as real market execution;
- unique order/fill ids and client-order-id idempotency (retries and
  connection drops can never double-execute);
- durable state with restart restore that NEVER re-executes old orders;
- periodic reconciliation that blocks new entries on any mismatch;
- a kill switch that blocks new exposure but keeps risk-reducing orders;

There is NO broker transport here and none can be registered without the
explicit live-trading review gate in adapter.py (default: refused).
"""
from .broker import PaperBroker, PaperOrderError  # noqa: F401
from .adapter import (ExecutionAdapter, PaperExecutionAdapter,  # noqa: F401
                      register_adapter, registered_adapters,
                      ADAPTER_REGISTRY)
