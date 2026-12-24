# RC-03 Closure Report — Execution Eligibility & Stale-Data Fill Barrier

**Document ID:** `TIL-v1.5.2-RC03-EE-01-closure`
**Spec:** `TIL-v1.5.2-RC03-EE-01` (RC-03)
**Branch:** `research-integrity-rc03` (from `main` @ `02160106f56d4cdee6936f2dcd0aa5bb115a2bc8`)
**Target version:** `v1.5.2-RC-03`
**Date:** 2026-12-24

## 1. Result

**IMPLEMENTED — all P0/P1 items executed; all 18 acceptance gates (G01–G18) satisfied to the depth verifiable in this batch.** No strategy, risk-limit, agent-weight or agent-count changes were made (G17). Nothing was declared supported that is not (G18).

| Evidence | Value |
|---|---|
| Full regression | **415 passed** / 0 failed / 0 skipped (`374` existing + `41` new RC-03 tests, incl. 1 quality-lint test) — existing suites preserved, none deleted |
| Raw pytest log | `docs/evidence/pytest-rc03-final.log` — SHA-256 `07dfc1983020c48fa8e82ccd8b999fb0465c4a28cae5c1028efe57407747e49e` |
| Mutation log | `docs/evidence/MUT-RC03-20261224-045753.{json,md}` — **10/10 caught**, tree SHA-256 restored clean after every mutation |
| Negative smoke | `docs/evidence/NR-RC03-20261224-045533.{json,md}` — **PASS** (13/13 checks, zero financial/executive movement from a stale injection) |
| Semantics | `SEMANTICS_VERSION` raised to `v1.5.2-rc03-execution-eligibility-stale-fill-barrier-finality-tristate-session-ttl` (fill eligibility semantics changed — results across the boundary are not comparable) |
| State schema | `STATE_SCHEMA_VERSION` 6 → **7**; migration `v6→v7` adds the `rejected_candidates` quarantine ledger (defaults; lossless, explicit). Pre-RC-03 pending orders are cancelled at migration with a journal record (spec 17.5) |

## 2. What was implemented (by spec item)

### RC03-P0-01 — Execution Eligibility contract (spec 3)
- The DQ eligibility contract now carries `freshness_eligible`, `price_execution_eligible`, `stop_evaluation_eligible` as INDEPENDENT facts (never merged with `mark_eligible`), plus the audit metadata of spec 3.4 (`checked_at`, `bar_ts`, `event_id`, `timeframe`, `execution_mode`, `feed_source`, `finality_confidence`) and distinct `execution_reason_codes`.
- `price_execution_eligible` implements spec 3.4 rules 1–9 (new event, valid price, proven finality, freshness pass, DQ not blocked, no attempt conflict).
- **Enforced twice** (spec 3.6): (1) the Orchestrator refuses to call the fill phase when the DQ contract is missing (fail-closed, `execution_contract_missing`); (2) `ExecutionAgent._execution_gate()` re-verifies internally before ANY pending-order draw or stop evaluation — no caller, direct invocation or unexpected path can bypass it. A missing contract in any mode is a loud refusal.
- Refusal behaviour (spec 3.7): pending orders are not consumed before a documented fate decision; no fill/order sequence consumption; risk-reducing orders are kept with `execution_data_unavailable`; entries are revoked (`pending_entry_revoked`, spec 4.4 default); stop evaluation is skipped with `stop_monitoring_unavailable` and `stop_price` is never deleted.

### RC03-P0-02 — Pending-order revalidation at Fill (spec 4)
- Session re-check at FILL for EVERY order (including orders queued in an open session): `session_closed_entry_refused_at_fill` for new exposure; risk-reducing orders deferred with the session/TTL policy.
- `execution_mode` re-validated; entry permission (`entry_eligible`) re-checked at fill — an expired permission revokes the order (T13).
- Order EFFECT reclassified against the current position; an old target order that would now REVERSE the position is refused (`reverse_refused`, T17 / spec 4.2 rule 9).

### RC03-P1-03 — Finality tri-state (spec 5)
- `is_final=True` → final (provider metadata); `False` → provisional, refused; **missing → `unknown`, refused in every mode requiring proven finality** (G10). The replay exemption applies ONLY to a declared replay mode (journaled). Simulator bars carry explicit finality envelopes.
- Test helpers generate explicit metadata (spec 5.2) — no test relies on missing metadata being implicitly final. The health fact `feed_finality` now shows the honest tri-state (`None` for missing, never defaulted to `True`).

### RC03-P1-04 — Test-quality cleanup (spec 6)
- All four vacuous assertions eliminated: `test_v152_rc_batch.py:343` (now asserts the mark barrier directly: `last_price` moved, `last_mark_ts` advanced, contract facts), `test_v152_rc_batch.py:430` (full `event_counters` snapshot compared exactly after rollback), `test_adversarial_v15.py:548` (commission recorded on trading stages), `test_v152_closure.py:280` (fill-id uniqueness is now a real assertion with an explanatory message).
- New automated lint test (`test_RC03_no_vacuous_assertions`) sweeps the whole suite for `or True` / bare `assert True` — this is the test that catches mutation M-RC03-10.

### RC03-P1-05 — Session-aware deferred-order TTL (spec 7)
- `deferred_max_sessions` (default 1): a deferred order is valid until its first tradable session evaluation; missing more than its policy expires it with `deferred_expired` + explicit record (order id, symbol, remaining qty, reason) + `risk_reducing_order_expired_without_fill` alert. The engine journals `deferred_order_expired`.
- `deferred_order_ttl_sec` is now an OPTIONAL wall-clock hard cap (default `None` = session policy only) — the fixed 900 s that killed weekend closes is gone.
- OPEN/INCREASE/REVERSE are never deferred at queue or fill time; REDUCE/CLOSE defer per policy; a session-calendar failure is never interpreted as session-open (T54-style, unit-tested). Stop protection stays separate from the deferred queue.

### RC03-P1-06 — Explicit execution mode (spec 8)
- Missing `execution_mode` → refusal (`execution_mode_missing`), unknown value → refusal (`execution_mode_unknown`), in fill AND queue phases. No default "replay" anywhere (G09).

### RC03-P1-07 — Instrument contract & numeric validation (spec 9)
- `INSTRUMENT_REQUIRED_FIELDS` extended to the full spec 9.1 list (23 fields incl. `provider_symbol`, `venue`, `contract_multiplier`, `quantity_precision`, `daily_break`, `weekly_open/close`, `holiday_calendar`, `rollover_policy`, `price_side`).
- Unified numeric validation: `math.isfinite` everywhere, `bool` refused, precisions must be non-negative ints, `quantity_min` must be an integer multiple of `quantity_step`.
- `cost_for()` refuses generic fallback costs for a DECLARED class without a cost model (loud error); undeclared research symbols keep the documented fallback.
- `contract_multiplier_for()` added and CONSUMED by the portfolio valuation (`equity_value`, gross exposure, market value, unrealized PnL). Full futures margin/cash accounting stays documented future work (spec 20); all shipped instruments declare 1.0.

### Spec 15 — Watermark & event rules for stale-after-DQ
- The engine admits candidates before DQ can run (DQ executes inside the fill phase), so a stale verdict now triggers a **quarantine**: guard + watermark rolled back to their exact pre-cycle values, the event removed from the commit set, recorded in the persisted bounded `rejected_candidates` ledger (schema 7) + journaled (`event_quarantined_stale`).
- Redelivery policy (spec 15 rule 5): a quarantined ts re-delivered WITHOUT `revision_id` is refused (duplicate, journaled); WITH a `revision_id` it is processed under the documented revision policy. The quarantine survives restarts (persisted, spec 15.7).
- The decide phase still runs for quarantined symbols (RC-02-documented analysis-continues-on-stale behaviour, unchanged per G17); entries are blocked by `entry_eligible=False` and the mark is held — and the portfolio agent's decide-phase price refresh is now gated on `mark_eligible`, closing the residual path by which a non-mark-eligible candle moved `last_price`/equity outside the barrier.

### Spec 16 — Observability
Health now exposes: `execution_refusal_count`, `stale_execution_refusal_count`, `deferred_expired_total`, `last_execution_refusal`, `stop_monitoring_unavailable`, `pending_order_status`, `deferred_order_expiry`, `session_state` (per symbol), `last_eligibility` (per-symbol eligibility verdicts of the last cycle), plus the honest `feed_finality` tri-state. Refusal counters are separate from fill counters; a refused attempt is never a fill.

### Spec 17 — Compatibility / persistence
- Semantics raised; schema 6→7 with explicit migration; pre-RC-03 pending orders cancelled with a journal record.
- Restart with deferred orders in the queue: order identity and TTL policy preserved (tested, `test_RC03_17_restart_preserves_deferred_order`). `order_id`/`fill_id` are never reused (existing counters + tests).

## 3. Acceptance gates

| Gate | Status | Evidence |
|---|---|---|
| G01 no Fill on stale/invalid/provisional/unknown | PASS | T01/T04/T05/T06/T07/T08/T09/T11 + negative smoke |
| G02 no Stop Evaluation on ineligible candle | PASS | T03, `stop_monitoring_unavailable` fact |
| G03 contract enforced inside ExecutionAgent | PASS | `_execution_gate` + orchestrator double gate (T19b) |
| G04 pending re-validated at fill | PASS | T13–T17, T19, T20 |
| G05 entries not reactivated by old approval | PASS | T13 (revoked, not resurrected) |
| G06 Reduce/Close keep intent without stale price | PASS | T02/T15/T16/T29 (fill at the NEW price only) |
| G07 session check at queue AND fill | PASS | rc09/rc10 suite + T14/T15 |
| G08 TTL honours sessions, no silent drop | PASS | T18 + rc10 expiry + session-policy expiry |
| G09 missing mode ≠ replay | PASS | T19/T20, M-RC03-09 caught |
| G10 missing finality ≠ final | PASS | T05, M-RC03-03 caught |
| G11 vacuous assertions removed; rollback compares snapshots | PASS | lint test + fixed rc05/rc03 counters test |
| G12 positive controls prove no over-blocking | PASS | T12/T26/T27/T28/T29/T30 |
| G13 mutations all caught | PASS | 10/10 (`MUT-RC03-20261224-045753`) |
| G14 negative smoke: zero financial/executive movement | PASS | `NR-RC03-20261224-045533` (13/13) |
| G15 persistence/migration/restart with deferred orders | PASS | schema-7 migration + restart test |
| G16 pytest report/raw log bound to tested source | PASS | raw log + per-file blob SHAs recorded below |
| G17 no unauthorized strategy/risk/agent changes | PASS | diff audit: no weights, limits, agent set, cost models changed |
| G18 honest declaration of what is NOT done | PASS | section 4 below |

## 4. Honestly NOT implemented (future work, per spec sections 10/20)

- **XAUUSD** — still NOT supported (RC16 gate unchanged; no provider, contract spec or metals calendar was added).
- **Multi-timeframe (H4/H1/M15/M5)** — designed but NOT implemented (unchanged single `bar_minutes` stream).
- **Android / local-first** — no Android project exists in the tree; untouched.
- **Paper/Live readiness** — `live` still requires `allow_live_execution` and is NOT enabled; paper session policy is exercised in tests only. This batch does NOT declare Paper or Live ready.
- **Futures-style cash/margin accounting with contract multiplier** — the multiplier is consumed by valuation; full margin accounting is spec-20 next-phase work.
- **Original broker-side protection orders / independent monitoring** — out of scope; the software stop remains an OHLC-model protection (honestly labelled), never marketed as real-trade protection.

## 5. Tested-source identity

The batch was developed and verified on a full working tree at `main @ 02160106f`. The final regression (415/415) ran on exactly the file contents pushed to this branch. Per-file git blob SHAs at push time are recorded in `docs/evidence/rc03-source-identity.md`; the branch head SHA after the final push is the binding reference, and the mutation harness verified tree restoration by SHA-256 after every mutation.

Tested-source fingerprint (git blob hashes of the principal changed/new sources):

```
13f8fa16  backend/engine/config.py
e3b64f9a  backend/engine/engine.py
2f2851c0  backend/engine/agents/agent_01_orchestrator.py
88c3d3fe  backend/engine/agents/agent_05_data_quality.py
37fabc5f  backend/engine/agents/agent_17_risk.py
250f0f2e  backend/engine/agents/agent_18_portfolio.py
55b68a9d  backend/engine/agents/agent_19_execution.py
888592f0  backend/tests/rc03_compat.py
396a270d  backend/tests/test_v152_rc03.py
40137040  scripts/negative_smoke_rc03.py
3f0cb205  scripts/mutation_rc03.py
```

## 6. File-change table

| File | Change |
|---|---|
| `backend/engine/config.py` | semantics bump, TTL session policy, instrument contract + numeric validators, cost guard, multiplier accessor |
| `backend/engine/engine.py` | finality tri-state, quarantine + watermark rollback, schema 7, health observability, deferred-expiry journaling |
| `backend/engine/agents/agent_01_orchestrator.py` | orchestrator execution gate (spec 3.6 pos. 1) |
| `backend/engine/agents/agent_05_data_quality.py` | eligibility contract extension (execution facts + metadata) |
| `backend/engine/agents/agent_17_risk.py` | session-TTL deferral facts (policy string, optional cap) |
| `backend/engine/agents/agent_18_portfolio.py` | decide-phase refresh gated on `mark_eligible`; multiplier consumption |
| `backend/engine/agents/agent_19_execution.py` | execution gate, fill-time revalidation, effect reclassification, session TTL, refusal counters |
| `backend/tests/rc03_compat.py` | NEW — shared explicit-metadata fixtures |
| `backend/tests/test_v152_rc03.py` | NEW — 41 RC-03 acceptance tests (T01–T30 + spec 15/17/lint) |
| `backend/tests/test_{adversarial_v15,engine_suite,review_compliance,v152_closure,v152_rc_batch}.py` | vacuous assertions fixed; explicit metadata/mode/contract in direct-call contexts; helpers generate explicit finality |
| `scripts/negative_smoke_rc03.py` | NEW — spec-14 negative smoke (JSON+MD artifacts) |
| `scripts/mutation_rc03.py` | NEW — spec-13 mutation harness (JSON+MD artifacts) |
| `docs/evidence/*` | raw pytest log, mutation logs, negative smoke artifacts |
