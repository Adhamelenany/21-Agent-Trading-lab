# Paper Trading Report — v1.6 (Developer 3, spec P1-1)

## 1. What it is

`backend/paper/` is a fully ISOLATED virtual execution layer:

- its own cash, positions, orders, trades and audit log — completely
  separate from the engine's simulator portfolio and from any real
  account;
- VIRTUAL ONLY: no broker transport exists in the build, and none can
  be registered (see §7);
- every fill is labelled `cost_basis: "assumed"` — commission, spread
  and slippage come from the engine's cost tables (config
  `class_costs` / `commission_bps` / `slippage_bps`), never from a
  real order book.

## 2. The order cycle (implemented + tested)

```
intent -> risk decision -> queued -> paper fill/reject ->
          position update -> trade/ledger -> audit event
```

| Phase | Where | Facts |
|---|---|---|
| intent | `POST /api/paper/order` | strict validation: real numbers only, bool refused as qty, NaN/Inf refused, known symbol + side |
| risk decision | `PaperBroker._risk_decision` | ordered guards: reconciliation breach -> reduce_only_violation -> kill_switch_active -> no_valid_price_data -> position_cap_exceeded -> gross_exposure_cap_exceeded -> session_order_budget_exhausted |
| queued | `submit_intent` | unique `order_id` (PO-…), optional `client_order_id`, audited |
| fill/reject | `POST /api/paper/tick` (the EXPLICIT processing path) | fills only against a FRESH, FINAL, committed candle STRICTLY newer than the order's decision watermark, at that candle's OPEN (`GET /api/paper/state` is READ-ONLY - it never runs the fill evaluation); an entry without valid data is REJECTED (never filled at a stale price); a reduce-only order waits (TTL 900 s default) then expires with an audit record |
| position update | `_fill` | average-price accounting, realized PnL on reductions, cash debit/credit |
| trade/ledger | `trades` | the single source of truth used by reconciliation |
| audit event | `audit` | every decision, refusal, fill, cost and state transition |

Cost application on a fill: buy executes at `ref * (1 + (spread+slippage)/1e4)`,
sell at `ref * (1 - …)`; commission = `notional * commission_bps/1e4`.

## 3. Idempotency (retry + restart)

- `client_order_id` is the idempotency key: a retry returns the
  ORIGINAL outcome (same order, same status) and is audited as
  `duplicate_intent_ignored` — never executed twice.
- The processed-id ledger is part of the durable state, so the
  guarantee survives restarts. Verified live: after stop/start, the
  replayed journey order returned the original fill and the trade
  count did not increase (JOURNEY evidence, restart idempotency step).

## 4. Persistence & restore (no re-execution)

- `save_state` is atomic (tmp + fsync + rename), schema-versioned.
- `restore` reloads the account but CANCELS every queued order
  (`cancelled_on_restore`, audited) — old orders are never re-executed.
- `initial_cash` on restore comes from the SAVED file, not from the
  current config (the account is what it was).

## 5. Reconciliation

`reconcile()` recomputes cash and positions from the trade ledger and
compares with the live balances:

- match -> `reconciliation.ok = true`;
- mismatch -> breach recorded (exact fields + ledger vs account
  values), NEW ENTRIES blocked (`reconciliation_breach`), alert
  surfaced in `/api/paper/state` and the dashboard; risk-REDUCING
  orders remain possible (spec: a breach stops new entry).

`POST /api/paper/reconcile` runs it on demand; the dashboard shows the
result and offers a "Reconcile now" button.

## 6. Kill switch

`POST /api/paper/kill {operator, reason}` blocks ALL new exposure
(opening, growing, flipping) — new orders are refused with
`kill_switch_active`. Risk-reducing orders (closing, reducing,
`reduce_only`) remain possible. Clearing requires an explicit operator
+ reason (`POST /api/paper/kill/clear`), audited both ways.

## 7. No-broker proof (acceptance criterion)

Three independent proofs:

1. **Static**: `test_paper_package_has_no_network_or_broker_imports`
   AST-scans every file in `backend/paper/` and refuses imports of
   socket/ssl/urllib/http/requests/httpx/websockets/paramiko/ccxt/
   binance/alpaca/ib_insync/… — the layer cannot even open a socket.
2. **Registry gate**: `register_adapter(..., allow_live=True)` raises
   `PermissionError` (LIVE_TRADING_ALLOWED ships as False); the only
   registered adapter is `paper`. Confirmed by
   `test_adapter_registry_ships_paper_only_and_refuses_live`.
3. **Contract**: the paper layer's only market-data input is
   `feed_prices_from_engine()` which reads the engine's committed
   candles in-process. There is no code path to an external venue.

## 8. Session limits / stale data / budgets

- Entries require a price fresher than `max_price_age_sec` (default
  120 s) and marked FINAL; a closed-market candle is not a fill price.
- `max_orders_per_session` (default 200) — a runaway loop cannot
  spam unlimited virtual orders.
- Reduce-only orders expire after `order_ttl_sec` (default 900 s)
  when no valid price appears, with an audit trail.

## 9. Dashboard

The Paper panel carries a permanent banner ("PAPER — no broker,
virtual money") and shows: cash/equity/trades, positions, the last
orders with status + reason codes, kill switch state, reconciliation
state, the restore note ("restored from … N queued orders cancelled —
never re-executed") and the last 10 audit events.

## 10. Test evidence

- `backend/tests/test_dev3_paper.py` — 16 tests: the full cycle,
  reason codes, retry idempotency, strict validation, caps, budget,
  kill switch, reduce-only guard, reconciliation (ok + breach),
  restore semantics, atomic save, no-broker proofs, settings
  validation.
- `backend/tests/test_dev3_api_contract.py` — paper endpoints through
  the real FastAPI app (reject -> fill -> replay, kill, reconcile,
  audit, 400 envelope).
- Live journey evidence: `docs/evidence/JOURNEY-*.md` (14/14 steps,
  including "paper order filled", "paper state restored",
  "restart idempotency").
