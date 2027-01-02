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

## Live Real (v1.9 Gate E + v2.0 Gate F safety closure) — `/api/live/real/*`

The REAL execution path — five independent gates, ALL required before
a single real order can leave this process. The layer ships OFF and a
partially-armed config is a LOUD startup failure, never a silent
downgrade:

1. **Code gate** — `paper.adapter.LIVE_TRADING_ALLOWED` ships `False`;
   flipping it is an approved, reviewed code change (the same constant
   that guards `register_adapter(..., allow_live=True)`). The adapter
   refuses to even CONSTRUCT over a real endpoint until it is flipped,
   and restore re-applies the gate.
2. **Config gate** — the `live_real` block (unknown keys are loud
   errors): `enabled` (default `false`) AND the exact typed
   acknowledgement `I ACCEPT REAL-MONEY RISK AND THE LOSS OF MY DEPOSIT`.
3. **Credentials gate** — credentials ONLY from the environment
   (`LIVE_BROKER_API_KEY` / `LIVE_BROKER_API_SECRET`); never in the
   repo, never in a config file, never inside an order intent (refused).
   They travel the wire as request headers (`X-Live-Key` /
   `X-Live-Secret`) — the sandbox broker's capture hook proves it.
4. **Runtime arming gate** — the adapter starts DISARMED. `arm` is an
   explicit runtime action (`operator` + `reason` + the exact confirm
   phrase `ARM REAL TRADING`), durably AUDITED but never persisted — a
   restart forces DISARMED (fail-safe, proven by test). v2.0 (Gate F):
   arming FIRST verifies the broker's ACCOUNT (the snapshot must carry
   a well-formed `account` block; a declared `expect_account_id` must
   MATCH the broker-reported identity; `min_account_equity` is
   enforced) and PROVES the state path with a real write→read-back
   round trip (`durability_probe_failed` refuses the arming BEFORE the
   adapter can ever become armed).
5. **Endpoint gate** — a real `https://` broker endpoint; plain `http`
   only for a declared local test harness
   (`allow_insecure_http`, loudly reported in state). v2.0 (Gate F):
   the insecure boundary is enforced IN THE CODE at both the config
   and the transport layer — a declared plain-http endpoint must
   resolve to LOOPBACK (`localhost` / `127.x.x.x` / `::1`); anything
   else is a loud refusal (the credential headers must never cross an
   unencrypted network hop).
6. **Risk gate (v2.0, Gate F)** — NO real order bypasses the risk
   discipline: every config-built real adapter carries a wired
   `RealOrderRiskGate` (live/risk_gate.py). The engine's drawdown
   breaker, the session rule (an unknown session is a refusal) and
   the Data-Quality ENTRY contract (both `mark_eligible` AND the
   independent `entry_eligible`; a MISSING contract is a refusal —
   fail-closed like the manual paper gate) apply to EVERY order from
   EVERY surface, plus the account's own loud-typed exposure limits:
   `max_order_qty`, `max_open_orders`, `max_net_position_qty` and
   `max_order_notional` (bounded by a PRICE PROOF — the limit price,
   else the newest broker-reported fill; a market order with NO price
   proof is refused). `reduce_only` orders always pass (the safe
   direction); an idempotent replay is read-only and never re-gated;
   every decision — approved AND refused — is audited as
   `real_risk_decision`. A REST refusal is a **409 `risk_refused`**
   carrying the full `risk_decision` in the error envelope.
7. **Durable state (v2.0, Gate F)** — the real adapter refuses to even
   CONSTRUCT without a durable state path (`durable_state_path_required`);
   an empty `live_real.state_path` is refused at config-load, at build
   and at construction. `durable: true` is never a claim without a
   place to write to.

```json
{
  "live_real": {
    "enabled": true,
    "endpoint": "https://broker.example.com",
    "acknowledgement": "I ACCEPT REAL-MONEY RISK AND THE LOSS OF MY DEPOSIT",
    "state_path": "state/live_real_state.json",
    "allow_insecure_http": false,
    "max_open_orders": 10,
    "max_order_qty": 1.0,
    "max_net_position_qty": 2.0,
    "max_order_notional": 25000.0,
    "expect_account_id": "",
    "min_account_equity": 0.0
  }
}
```

Isolation (v1.8 exec-spec §7): NO AI / Builder / MCP surface can
activate real mode — the assistant's closed scope catalogue has no
write scopes and NO live_real tool exists (proven by test); a
Strategy Builder paper cycle leaves a fully-armed real adapter at
ZERO orders (proven end-to-end).

Routes (all 404 when disabled): `GET state`; `POST arm`
(`{operator, reason, confirm}`); `POST disarm`; `POST order`
(`{client_order_id, symbol, side, qty, order_type?, limit_price?,
stop_dist?, stop_basis?}` — the same body contract as the demo
layer); `POST cancel` / `replace`; `POST sync` / `recover` /
`reconcile`; `POST kill` / `kill/clear`. An unarmed order is a 409
`real_adapter_not_armed`; a wrong arming phrase is a 400
`real_adapter_arm_refused`; a risk-gated refusal is a **409
`risk_refused`** (code `risk_refused`, the full decision in
`error.risk_decision`); an arming-time account or durability refusal
is a 400 `real_adapter_arm_refused` naming the reason
(`account_verification_failed`, `durability_probe_failed`). Every
mutating response carries `durable` — the same honest fail-closed
contract as the paper and demo layers (while the adapter cannot
durably record its state, NO new order is sent to the broker).

The sandbox broker (Gate F) also exposes the execution-side stop
lifecycle: `POST /prices` with `{symbol: price}` evaluates every
protected position against the observed price and EXECUTES triggered
protective stops (conservative fills — the worse of the observed
price and the stop level; at-most-once; each stop close is a
queryable broker-side order record of kind `stop_close`), and the
snapshot now carries the broker-side `account` block the real adapter
verifies at arming.

---

## Strategy Builder (v1.9, priority 3) — `/api/strategy/*`

A user-authored strategy is a DECLARATIVE document (schema `sb/1`) —
no code, no eval. It travels one path: **validate → compile →
research → deploy to the isolated paper account**. The document is
STATELESSLY the deployment: there is no server-side strategy registry,
so a saved strategy can never drift from its validated source. The
behaviour fingerprint is the identity — and it feeds the deterministic
`client_order_id` of the paper path.

Document shape (unknown keys are 400-refused, never silently ignored):

```json
{
  "schema": "sb/1",
  "name": "ema-cross",
  "symbol": "BTC/USD",
  "indicators": [
    {"id": "fast", "kind": "ema", "period": 8, "input": "close"},
    {"id": "slow", "kind": "ema", "period": 40},
    {"id": "mac", "kind": "macd", "fast": 12, "slow": 26, "sig": 9}
  ],
  "entry_long":  "fast > slow AND mac.hist > 0",
  "exit_long":   "fast < slow",
  "entry_short": "fast < slow",
  "exit_short":  "fast > slow",
  "sizing":   {"mode": "risk_pct", "risk_pct": 1.0},
  "execution": {"stop_dist": 0.02, "stop_basis": "dsl_stop_ratio"}
}
```

- **Indicator kinds**: `sma ema rsi zscore atr adx stochastic vwap
  vwap_session macd bollinger` (multi-output kinds expose
  `<id>.line/.signal/.hist`, `<id>.upper/.mid/.lower`). Price fields
  `open high low close volume` are usable directly. Expressions are
  comparisons joined by `AND` / `OR` / `NOT` — a bare operand is never
  a condition.
- **The stop contract is MANDATORY** (`execution.stop_dist`): a
  strategy without a stop is a naked position and is refused. The
  engine's `stop_ratio_max` ceiling (R4-04) applies — out-of-range is
  refused with the bound, never clamped.
- **Sizing**: `risk_pct` (the stop loses exactly that % of equity) or
  `notional_pct`; the account's `max_position_pct` cap ALWAYS applies
  on top — a strategy may be more conservative than the account, never
  more exposed.
- The fingerprint hashes BEHAVIOUR only (schema, symbol, indicators,
  rules, sizing, execution): `name`/`description` are metadata. A
  re-described identical strategy keeps its identity and its live
  orders; a behaviour change creates a new one.

### POST /api/strategy/validate
Body `{"strategy": {...}}`. Returns 200 with the full report —
validation refusal is a RESULT, not an HTTP error:
`{ok, valid, errors[], warnings[], strategy_fingerprint?,
warmup_bars?}`. Structured errors carry `{code, path, message}`.
Only a malformed envelope (missing/non-object `strategy`) is a 400.

### POST /api/strategy/compile
Validate + compile. 200: `{ok, compiled: {strategy_fingerprint,
short_id, indicators, rules (round-tripped), sizing, stop_contract,
warmup_bars, decision_price, execution_semantics}}`. An invalid
document is 400 `error.reason = "strategy_validation_failed"` with the
FULL report in `detail` — a partial compilation of a broken document
never exists.

### POST /api/strategy/research
Body `{"strategy": {...}, "bars": 100..5000}`. An isolated,
DETERMINISTIC replay of the compiled strategy (synchronous — the
response IS the completed run record with start/finish timestamps and
config identity). The replay follows the engine's own discipline:
decisions on a bar's close execute at the NEXT bar's open (no
look-ahead), every fill pays commission + slippage + half the assumed
spread (stops pay the `stop_slippage_mult` multiplier — the same
channels the PaperBroker charges), intra-candle stops fill at the
level (a gap-through fills at the open), a still-open position at the
end is force-closed WITH costs and counted `open_at_end` — never
reclassified as a closed round trip. The response carries metrics from
the engine's own `compute_metrics` (completed round trips, net of
fees), a costed buy & hold baseline, `edge_vs_buy_hold_pct`, and an
honest verdict: a zero-trade run is labelled `no_trades` with its
reason, and `sample: "in_sample_only"` — a single-window replay makes
NO out-of-sample claim.

### POST /api/strategy/paper/cycle
Body `{"strategy": {...}}`. Requires the paper layer (404 when
disabled, like every `/api/paper/*` route). One strategy cycle into
the isolated paper account:

1. read the engine's latest FINAL candle — a forming bar is an
   `abstain` (`bar_not_final`), never a decision on partial data;
2. evaluate the compiled strategy (pure): warmup and conflicting
   entries abstain WITH reasons; there are NO implicit reversals (a
   long closes via `exit_long` or the stop, never a silent flip);
3. submit the position delta (target − current paper position) as ONE
   audited intent with the deterministic, content-bound
   `client_order_id = "strategy|sb:<fp16>:<symbol>:<bar_ts>:<decision>"`
   — replays hit the broker's idempotency ledger instead of doubling
   the position, across restarts too;
4. the fill happens on the NEXT final bar's open (the broker's event
   clock) — this cycle submits, it never pretends the fill happened.

The broker's own risk gates (kill switch, breaker, session budgets,
exposure caps) still apply — a builder order never bypasses them; a
risk-refused order returns `ok: false` with the honest `reason_code`.
A failed durable save is a 503 `durability_failure` (never a false
acceptance). The `durable: true` on a successful submit means the
order record is on disk — the broker's submit is atomic-durable.

---

## AI Assistant (v1.9, feature 4) — `/api/assistant/*`

A deterministic, permissioned, auditable assistant over a CLOSED
tool registry — the same registry the MCP server (feature 5) exposes.
"AI" here means a rule-based intent router: the same utterance always
routes to the same tool; nothing outside the registry is reachable; no
model calls, no network, no eval. The toolset is READ-ONLY by
construction (no tool moves capital, flips a switch or deploys
anything) and every operation — success AND refusal — is appended to
the assistant operation log (`state/assistant_operations.jsonl`).

Config block (unknown keys are loud startup errors; `enabled` defaults
to `true` — the surface is read-only over the same state
`GET /api/state` already serves, and SEC-01 guards it like every
other endpoint):

```json
{
  "assistant": {
    "enabled": true,
    "grants": ["read:state", "read:paper", "read:strategy"],
    "log_path": "state/assistant_operations.jsonl"
  }
}
```

The closed scope catalogue: `read:state`, `read:paper`, `read:audit`,
`read:strategy`, `read:live_demo` (there are NO write scopes in this
build). An unknown scope in config is a startup refusal. The default
grants are the conservative read-only set minus `read:audit` and
`read:live_demo` (those stay opt-in).

The closed toolset: `engine.state`, `engine.health`, `paper.state`,
`paper.audit`, `live_demo.state`, `strategy.validate`,
`strategy.compile`, `strategy.research` — each reads through the SAME
objects the REST routes read (a disabled layer answers with a loud
config-pointing refusal, never an empty success).

### `GET /api/assistant/tools`

Returns `{"tools": [{name, description, inputSchema, scopes,
examples}...], "granted": [...]}`. 404 when the assistant is disabled.

### `POST /api/assistant/ask`

Body: `{"text": "...", "arguments": {...}, "session_id": "..."}` —
the text carries intent; structured payloads (the strategy document,
the research window, the audit tail) travel in `arguments` (the
honest channel — documents are never scraped out of prose).

- 400 (unified envelope) for a malformed envelope (missing `text`,
  non-object `arguments`);
- 200 `{"ok": true, "tool": "...", "result": ...}` for a routed,
  granted, successful call;
- 200 `{"ok": false, "tool": "...", "refusal": {code, message,
  ...}}` for every assistant-level refusal — `unknown_intent` (with
  the tool list as help), `scope_denied` (with the missing scopes
  and the granted set), `tool_refused` (the tool's own loud
  refusal; a strategy compile refusal carries the full validator
  report in `details`). Refusals are RESULTS: the assistant's whole
  job is to say no clearly.

## MCP Server (v1.9, feature 5) — `python -m mcp` (stdio)

The SAME closed tool registry over line-delimited JSON-RPC 2.0 on
stdio, for external tool integrations:

```json
{
  "mcp": {
    "enabled": true,
    "api_token": "a-long-random-secret",
    "grants": ["read:state", "read:paper", "read:strategy"],
    "log_path": "state/assistant_operations.jsonl"
  }
}
```

Refuses to start when disabled or tokenless (a tokenless tool server
is not an option). Methods: `initialize` (server info + granted
scopes), `notifications/initialized` (no response),
`tools/list`, `tools/call`. Every request carries
`{"token": "..."}` in params (or `"auth": "Bearer ..."`); a bad
token is `-32001` and is AUDITED. Protocol errors: `-32700` parse,
`-32600` invalid request, `-32601` unknown method, `-32602` bad
arguments. Tool failures are `-32002` (with the tool's message); an
ungranted scope is `-32003` (naming what is missing). Every auth
refusal, scope denial, error and successful tool call is written to
the assistant operation log under session `"mcp"`.

---

## Network exposure guard

`create_app` (and `run.py` at startup) REFUSE to start when
`api_host` is non-loopback and `api_key` is null. CORS is restricted
to the configured dashboard origins (default
`http://localhost:3000`) — no wildcard.
