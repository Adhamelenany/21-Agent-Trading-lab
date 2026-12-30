# Paper Trading Traceability Matrix — C1–C10 + D (v1.6)

Every C/D contract claim mapped to the test that proves it ON MAIN
(no claim rests on an untracked file or a number quoted in a PR body).
Baseline: see `docs/evidence/rc032-source-identity.json`
(`tested_source_commit`) — the tests listed are in the tracked test
files of that commit.

| Claim | The claim (one line) | Proof (tracked test) |
|---|---|---|
| C1 | `GET /api/paper/state` is READ-ONLY; processing runs only on `POST /api/paper/tick` / order submission | `backend/tests/test_v16_paper_closure.py::test_c1_get_state_never_runs_the_paper_cycle`, `::test_c1_get_returns_identical_snapshots` |
| C2 | Event clock: an order fills ONLY on a FINAL candle strictly newer than its decision watermark, at that candle's OPEN | `test_v16_paper_closure.py::test_c2_order_waits_for_a_strictly_newer_final_candle`, `::test_c2_a_non_final_newer_candle_never_fills`, `backend/tests/test_dev3_api_contract.py::test_paper_order_reject_then_fill_via_api` |
| C3 | Re-observing the same `bar_ts` keeps the original arrival time (freshness is not polling) | `test_v16_paper_closure.py::test_c3_repeated_ticks_never_duplicate_fills_or_ledger` (same-candle re-delivery never fills) |
| C4 | A flip is split into close + open ledger records with pro-rata commission | `backend/tests/test_dev2_quant_data.py` (B6 paper fill/cost tests); `backend/paper/broker.py::_fill` split accounting exercised by `test_dev3_paper.py::test_order_cycle_queued_fill_ledger_audit` |
| C5 | `client_order_id` idempotency is content-bound; a retry returns the original outcome, never executes twice | `test_dev3_paper.py::test_idempotency_retry_never_executes_twice`; restart replay: `test_v16_paper_closure.py::test_d3_remirror_and_restore_never_duplicate_the_order` |
| C6 | Durable, atomic, schema-versioned saves; restore cancels queued orders (never re-executes) | `test_dev3_paper.py::test_save_is_atomic_and_versioned`, `::test_restore_preserves_account_and_cancels_queued` |
| C7 | Reconciliation recomputes from the ledger; a breach blocks entries, never reductions | `test_dev3_paper.py::test_reconciliation_ok_by_default`, `::test_reconciliation_breach_blocks_entries_not_reductions` |
| C8 | Order budget counted per documented session id | `test_dev3_paper.py::test_session_order_budget` |
| C9 | Data-source provenance travels on every order and fill | `test_dev3_paper.py::test_order_cycle_queued_fill_ledger_audit` (fill `bar_source`/`data_source` fields); `test_dev3_api_contract.py` paper endpoints |
| C10 | Audit retention: last 5000 events in memory + durable archive | `backend/paper/broker.py` `AUDIT_MEMORY_LIMIT`; `test_dev3_api_contract.py::test_paper_kill_and_reconcile_and_audit` |
| D3 | Strategy bridge mirrors engine orders with the deterministic identity `strategy|<event_id>`; re-mirror/restore never duplicates | `test_v16_paper_closure.py::test_d3_remirror_and_restore_never_duplicate_the_order` |
| D4 | The broker applies its own hard caps, kill switch, reconciliation and session budget to mirrored intents | `test_dev3_paper.py::test_position_and_gross_caps`, `::test_kill_switch_blocks_new_exposure_allows_reduction` |
| D5 | A manual order may not bypass the strategy's Risk/DQ gates; reduce/close always possible | `test_v16_paper_closure.py::test_d5_manual_order_respects_the_strategy_gates`; `backend/api/server.py::paper_order` gate |
| D6 | Provenance: mirrored intents `origin='strategy'`, manual orders `origin='manual'` | `test_v16_paper_closure.py::test_d3_...` (origin assertions); broker audit trail |
| D7 | No broker transport: static import scan + registry gate + paper-only feed path | `test_dev3_paper.py::test_paper_package_has_no_network_or_broker_imports`, `::test_adapter_registry_ships_paper_only_and_refuses_live` |
| — | Costs: paper and backtest share ONE cost table (`cost_basis: "assumed"`) | `test_dev2_quant_data.py::test_b6_paper_fill_matches_engine_cost_formula`, `::test_b6_build_paper_broker_uses_engine_cost_table` |

Note on the historical report: `docs/PAPER-TRADING-REPORT.md` previously
stated that `tick()` runs on every state read. That described the
pre-v1.6-closure code and was corrected in the v1.6 handoff (P1-05):
`GET /api/paper/state` is read-only; the processing path is
`POST /api/paper/tick`.
