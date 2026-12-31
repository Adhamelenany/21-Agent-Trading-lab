# API Contract — v1.6 (Developer 3 delivery)

This document describes the REST contract the dashboard consumes. The
machine-readable snapshot used by the integration tests is
[`openapi-v1.6.json`](openapi-v1.6.json); the tests that pin the contract
live in `backend/tests/test_dev3_api_contract.py`.

Base URL (default): `http://127.0.0.1:8000` — the server binds loopback
only. Interactive docs at `/docs`.

---

## Error envelope (all refusals)

Every error response carries BOTH the legacy `detail` (backward
compatibility) and a unified machine-readable block:

```json
{
  "detail": "human-readable detail (legacy field)",
  "error": {
    "code": "invalid_value",
    "reason": "cycles_out_of_range",
    "message": "cycles must be between 1 and 500"
  }
}
```

`message` is always safe to show in the UI (no paths, no stack traces,
no secrets).

## Authentication

When `api_key` is set in `config/config.json`, every `POST /api/*`
requires the header `X-API-Key: <key>`; otherwise 401 with
`error.code = "unauthorized"`. `GET` endpoints stay open for probes.
The dashboard takes the key at runtime (browser sessionStorage), never
from the bundle.

---

## Endpoints

### GET /api/health
Derived engine status. Returns `status` (`healthy|degraded|critical`),
`reason_codes[]`, `checks{}` (agent errors, DQ severity, staleness
SEPARATE from market-closed, quarantine counters, breaker, scheduler
fault state, feed finality per symbol…), `entries_allowed`, `uptime_sec`.
No secrets.

### GET /api/state
Full snapshot for the dashboard: candles, prices, signals, agents
(each tagged `telemetry_kind: "attempt"`), portfolio, derived health,
`execution_mode`, `mode` (OBSERVE/PAPER), `data_quality_states`,
`pending_orders`, `transaction` facts, `semantics_version`.

### POST /api/cycles/{n}
Run n engine cycles (1..500 — out-of-range is a 400 with the allowed
range, never a silent clamp). Returns `{ok, cycle}`.

### POST /api/config
Switch the data source. Body: `{"source": "simulator"|"real"}`.
Unknown source: 400 with the allowed list. Switching with open
positions: 409 (mixing simulated fills with real prices corrupts the
portfolio).

### POST /api/backtest
Start the shared-portfolio replay in a background thread.
Body: `{"bars": 100..5000, "modes": ["replay", ...research modes]}`.
Response carries run identity:

```json
{"ok": true, "state": "running", "run_id": "backtest-150-...",
 "modes": ["replay"], "will_run": {...}, "research_started": null}
```

A second start while running is refused: `ok: false, state: "busy"` —
the previous result is never overwritten silently.

### GET /api/backtest/status
`{running, error, state: running|completed|failed, run: {run_id,
started_at, finished_at, config_identity: {bars, modes,
semantics_version, execution_mode, source}}, result: {sample_bars,
semantics_version, engine_result}}` — the result is always labeled with
the run and sample it belongs to.

### POST /api/research[/{mode}]
Start a named research mode in a background thread (each mode runs
ONLY its own experiment; unknown mode: 400 with the descriptions).
Same run-identity response as backtest.

### GET /api/research/status
Same shape as backtest status (kind = research).

### POST /api/safe_mode/clear
The ONLY documented way to resume trading after a failed state
restore. Body: `{"operator", "reason"}`. 409 when the engine is not in
SAFE mode.

---

## Paper trading (virtual only — no broker transport exists)

All paper endpoints operate an ISOLATED virtual account (spec P1-1).
See [PAPER-TRADING-REPORT.md](PAPER-TRADING-REPORT.md) for the full
order-cycle semantics.

### GET /api/paper/state
READ-ONLY: returns the account snapshot WITHOUT any side effect - no
price feeding, no fill evaluation, no cash/positions/orders/audit
mutation. Fields: `cash, equity, positions, orders, open_orders,
kill_switch, reconciliation, last_price, restored_from` and
`paper_only: true`. Processing runs only on the explicit POST paths
below.

### POST /api/paper/tick
The EXPLICIT paper processing worker: feed the engine's committed
candles, evaluate queued orders on the event clock (a fill happens
only on a FINAL candle STRICTLY newer than the order's decision
watermark, at that candle's OPEN) and persist. Repeated ticks never
duplicate a fill or a ledger event.

### POST /api/paper/strategy/cycle
The automatic strategy path, end to end: run ONE engine cycle (21
agents -> risk decision -> the engine queues its order), mirror the
risk-approved queued order into the paper account with the
DETERMINISTIC idempotency identity `strategy|<event_id>` (a restart or
re-request replays into idempotency instead of duplicating), then
feed + tick. Manual orders stay on `POST /api/paper/order`
(`origin='manual'` in the audit trail) and may not exceed the
strategy's Risk/DQ gates (reduce/close always possible).

### POST /api/paper/order
Body: `{"symbol", "side": "buy"|"sell", "qty", "reduce_only"?,
"client_order_id"?}`. The response carries the order AFTER fill
evaluation: `{ok, order: {order_id, status: queued|filled|rejected|
cancelled|expired, reason_code, fill: {exec_price, commission,
cost_basis: "assumed", ...}}, state}`.
Invalid intents: 400 with `error.reason = "paper_intent_refused"`.
A retried `client_order_id` returns the ORIGINAL outcome and never
executes twice (also across a restart).

### POST /api/paper/kill  /  POST /api/paper/kill/clear
Activate / clear the kill switch. Body: `{"operator", "reason"}`.
While active, new exposure is refused (`kill_switch_active`);
risk-reducing orders stay possible.
v1.9 (P0-06): both responses carry `durable` — the activation/clear is
always applied in memory first (the safe direction), but `durable`
states whether the disk write succeeded. A failed write additionally
returns `persistence_ok: false` and a `warning`: an unpersisted
activation may be lost after a restart, while an unpersisted CLEAR
leaves the durable switch ACTIVE (a restart comes back safe).

### POST /api/paper/reconcile
Recompute balances from the trade ledger and compare. A mismatch
opens a breach: new entries blocked, alert surfaced in state.
v1.9 (P0-06): the response carries `durable` — `false` means the breach
itself could NOT be saved (a restart would lose the block); the in-memory
account still blocks new exposure either way.

### GET /api/paper/audit
`{count, audit: [...]}` — the exportable audit trail (decision, data,
costs, reason of every fill/reject).

---

## Live Demo (v1.9, Gate B) — `/api/live/demo/*`

OFF by default (`live_demo.enabled` in config). When enabled the
demo execution path runs over a REAL wire: a demo-scoped adapter
(`demo://in-memory` or a `demo-http://host:port` sandbox broker — the
stdlib `SandboxBrokerServer` speaks the broker contract on loopback).
Real trading stays gated off (`LIVE_TRADING_ALLOWED=false`).

- `GET /api/live/demo/state` — adapter state (demo_only, endpoint,
  orders, kill switch, persistence health).
- `POST /api/live/demo/order` — idempotent submit. Body:
  `{client_order_id, symbol, side, qty, order_type?, limit_price?,
  stop_dist?, stop_basis?}`. The stop contract is bound in the
  idempotency fingerprint (a changed stop under the same id is a
  400 `idempotency_key_conflict`), carried in the transport payload
  and stored on the order record.
- `POST /api/live/demo/cancel` `{order_id}` /
  `POST /api/live/demo/replace` `{order_id, qty?, limit_price?}` —
  `POST /api/live/demo/sync` — poll broker states, apply fills.
- `POST /api/live/demo/recover` — resolve `Unknown` orders
  (timeout / lost response) against the broker.
- `POST /api/live/demo/reconcile` — compare local vs broker snapshot;
  a breach that could not be saved returns `durable: false` + warning.
- `POST /api/live/demo/kill` / `POST /api/live/demo/kill/clear` —
  the same honest `durable` contract as the paper kill switch.

Every mutating response carries `durable` — `false` means the local
record could not be written to disk (the in-memory account stays
safe; new orders are refused until the write heals).

---

## Network exposure guard

`create_app` (and `run.py` at startup) REFUSE to start when
`api_host` is non-loopback and `api_key` is null. CORS is restricted
to the configured dashboard origins (default
`http://localhost:3000`) — no wildcard.
