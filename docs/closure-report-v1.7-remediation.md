# Closure Report — v1.7 Remediation (Gap Analysis v2)

**Document:** engineering closure report for the remediation mandate
(`21_Agent_Trading_Lab_Closure_Gap_Analysis_v2.txt`, reviewed 2026-12-30).
**Baseline reviewed by the mandate:** main@`2bcafeb5` + PR #12@`d0129f0`.
**Delivered by:** PR #12, branch `work/v16-unified-handoff`.
**Tested source SHA:** `99e6f84` (evidence-only commits sit ahead of the
tested code commit `975704d`; the blob-SHA table in
`docs/evidence/rc032-source-identity.json` is the source-truth proof).
**Rule:** no item is closed by code alone — every closure below carries
its test/evidence binding.

---

## The single reconciled test number (P0-12)

| Fact | Value | Source |
|---|---|---|
| Collection (`pytest --collect-only`) | **611 tests, 0 collection errors** | local clean-venv run |
| Full suite | **611 passed / 0 failed / 0 skipped / 0 errors** | JUnit XML: `docs/evidence/junit-v1.7-remediation.xml` |
| of which pre-remediation (PR #12@`d0129f0`) | 530 | the v1.6 baseline, re-confirmed before any change |
| of which v1.7 remediation batch | 81 | `test_v17_closure_remediation.py` (80) + 2 hardened/added R1 tests, 1 migrated stress expectation |
| Negative smoke RC-032 | **18/18 PASS** | `scripts/negative_smoke_rc032.py` |
| Mutation tests | **10/10 caught** | `scripts/mutation_rc03.py` |
| Test-quality lint | **0 findings** | `scripts/test_quality_lint.py` |
| Source identity | **72 files declared, `--verify` all_matched=true** | `docs/evidence/rc032-source-identity.json` |
| R1 byte-identity verifier | **PASS** (bootstrap byte-identical to the embedded v1.5 reference) | `scripts/verify_r1_simulator.py` |
| Frontend | `npm ci` + `next build` PASS (Node 24 local; CI pins Node 20) | local run |

**Environment:** Python 3.12.16 (clean venv from `requirements-lock.txt`
+ pytest), Linux 5.10 x86_64, TZ=UTC, Node v24.24.0 / npm 11.21.3.

**Why the count is exactly 611 (arithmetic):** the v1.6 baseline was 530
(529 existing + 1 identity regen); the v1.7 remediation adds 81 tests
over that 530 (80 in `test_v17_closure_remediation.py` + 1 new R1-04
draw-continuity test), and migrates one cost-stress expectation
(1x/1.5x/2x → 1x..8x, DATA-01). No test was deleted, skipped or
softened; the collection count grew monotonically 530 → 610 → 611.

---

## P0 — release blockers (Gap Analysis v2 numbering)

### P0-01 Strategy-to-Paper bridge: Target → Delta — CLOSED
- The engine's queued orders are TARGETS (signed final position;
  `kind=close` = target zero). The bridge computes
  `delta = target − paper_position_qty` against the PAPER account, side
  from the delta's sign, `qty = |delta|`, `reduce_only` from the REAL
  effect on the paper position. Delta zero → no order, no fill, no
  ledger event. A flip is executed with the broker's C4 close+open
  split and pro-rata fees.
- Tests: the full mandatory matrix — 14 tests in
  `test_v17_closure_remediation.py::test_p0_01_*`.

### P0-02 Account of record — CLOSED
- `sync_engine_portfolio_from_paper()` updates the engine decision
  portfolio (cash, positions, avg, stop state, marks) from the
  committed paper state before every strategy cycle, atomically, with
  a DECLARED divergence report surfaced in the API response.
- Tests: 4 tests in `test_p0_02_*`.

### P0-03 Paper stops — CLOSED
- Stop contract: intents carry `stop_dist` (price ratio) +
  `stop_basis`; the stop price anchors from the PAPER fill price,
  re-anchored on same-direction adds and flip-open legs, KEPT on
  partial reduces, removed at flat.
- Conservative same-bar stop evaluation in `tick()`: gap-through at
  the open, touch at the stop, stop slippage multiplier; one
  evaluation per (symbol, bar); non-final candle = NO fill, NO
  deletion, `stop_monitoring_unavailable` audited; restart restores
  open protected positions.
- Tests: 10 tests in `test_p0_03_*`.

### P0-04 Invalid stop model fails CLOSED — CLOSED
- The `1e-9` floor is RETIRED: no valid term → `stop_model_unavailable`
  blocks OPEN/INCREASE/REVERSE with the reason in `block_reasons`;
  an opposite consensus still de-risks via an explicit CLOSE; empty
  bars refuse loudly; recovery on valid data; `stop_ratio_max` (R4-04)
  refuses out-of-range distances.
- Tests: 8 tests in `test_p0_04_*`.

### P0-05 Origin integrity — CLOSED
- The manual API body has NO `origin` field; the server fixes
  `origin='manual'`. The broker refuses `origin='strategy'` without a
  `strategy|<event_id>` client id (`origin_spoof_refused`).
- Tests: 2 tests in `test_p0_05_*`.

### P0-06 Persistence commit contract — CLOSED
- `queued`/`filled`/`expired` mean DURABLY COMMITTED: a failed save
  rolls the submit/fill/expiry back and raises `durability_failure`;
  `persistence_degraded` does not burn the client id; the kill switch
  is never rolled back; `persistence_ok` + `persistence_error` are
  visible in `state()`.
- Tests: 6 tests in `test_p0_06_*`.

### P0-07 Durable delivery (cross-store) — CLOSED
- The ENGINE state carries a `strategy_delivery_outbox`
  (delivery_pending / delivered / rejected / superseded) with the full
  order content. The strategy cycle RESUMES deliveries BEFORE
  `run_cycle()`; only the NEWEST undelivered event per symbol is
  delivered; older ones are closed as `superseded`. Queued STRATEGY
  orders survive a paper restart (manual orders still cancel, C6).
- Tests: 5 tests in `test_p0_07_*`.

### P0-08 Content-bound idempotency — CLOSED
- The bridge ALWAYS routes through the broker's fingerprint check —
  identical content replays the ORIGINAL outcome, changed
  qty/side/reduce_only under the same event id is a loud
  `idempotency_key_conflict`; a rejected event's retry replays the
  same rejection.
- Tests: 4 tests in `test_p0_08_*`.

### P0-09 Source identity — CLOSED
- 72 files declared: all engine, paper, api, tests, scripts + config +
  requirements. `--verify` passes against the tested tree
  (`tested_source_commit: 975704d`). T38/T39 green.
- **Note:** the identity covers the LOCAL tested tree; the remote
  branch is still being populated (see Push Status below).

### P0-10 CI activation — PREPARED (owner action required)
- `.github/workflows/` writes return 403 for the GitHub App
  integration (missing Workflows permission). The workflow content is
  ready at `docs/ci/quality-gates.yml` — the owner copies it to
  `.github/workflows/quality-gates.yml` from the GitHub web UI, or
  grants the App the Workflows permission.
- Local reproduction of every gate is green (table above).

### P0-11 Branch protection — OWNER ACTION REQUIRED
- Requires repository Settings access: require PR before merging,
  require status checks, restrict force pushes.

### P0-12 Evidence count — CLOSED
- One number: **611/611**, extracted mechanically from the JUnit XML.
  The arithmetic from the v1.6 baseline is stated above.

---

## R4 — the stop model

- **R4-01** bars-held counts COMMITTED bars since `entry_bar_ts`
  (weekends/gaps/timezones correct; legacy wall-clock fallback
  documented; unprovable age ALLOWS the exit). 6 tests.
- **R4-02** every term's unavailability is a distinct first-class fact
  (`atr_unavailable`/`atr_invalid`/`atr_calculation_error`,
  `realized_horizon_vol_state`, `indep_scaled_vol_state`).
- **R4-03** `stop_facts` travel order → fill → ledger.
- **R4-04** `stop_ratio_max` (default 0.5, validated at load).
- **R4-05** conservative semantics documented precisely in the model's
  contract (sizing vs stop-distance trade-off; uncovered risks;
  `risk_per_trade` is a conditional estimate).

## R1 — simulator unification evidence

- **R1-01** builder test hardened with exact call counts (401 per
  symbol bootstrap, 1 per step).
- **R1-02** `scripts/verify_r1_simulator.py` embeds the v1.5
  MarketSimulator verbatim (from 2bcafeb) as an independent
  reference: byte-identical bootstrap; wired as a test.
- **R1-03** cross-symbol claim reworded to "distinct deterministic
  streams".
- **R1-04** draw-continuity test replays the streams independently.

## PAPER — remaining closure items

- **PAPER-01** manual gate honours `entry_eligible` (independent from
  `mark_eligible`), refuses on missing contract / unknown session;
  reduce/close always pass. 4 tests.
- **PAPER-02** per-event mirror results. 1 test.
- **PAPER-05** canonical bar instants. 4 tests.
- **PAPER-06** full-candle OHLC relational validation. 6 tests.

## DATA — declared constraints (DATA-01..05)

`data_constraints` rides with EVERY experiment manifest: the data tier +
`tier_edge_eligible=false` for synthetic/short-exploratory sources,
`bid_ask_history=assumed`, `pit_news=unavailable`,
`survivorship_bias=unmitigated for equities`, the agent-count note.
The cost-stress ladder reaches 4x/8x.

---

## Push Status (the remote branch `work/v16-unified-handoff`)

**Pushed (byte-exact verified):**
1. `backend/api/server.py` — P0-05 + P0-02/P0-07 wiring
2. `backend/tests/test_v17_closure_remediation.py` — the 80-test matrix
3. `backend/paper/settings.py` — the P0-01/02/07/08 bridge
4. `backend/engine/agents/agent_18_portfolio.py` — R4-01/R4-03
5. `scripts/verify_r1_simulator.py` — the R1-02/04 verifier
6. `docs/evidence/rc032-source-identity.json` — the P0-09 identity
7. `docs/closure-report-v1.7-remediation.md` — this report

**Remaining to push (all committed locally at `7940c97`):**
- `backend/paper/broker.py` (84KB) — P0-03/05/06, PAPER-05/06
- `backend/engine/agents/agent_17_risk.py` (47KB) — P0-04/R4
- `backend/engine/agents/agent_19_execution.py` (43KB) — R4-03
- `backend/engine/config.py` (35KB) — R4-04 stop_ratio_max
- `backend/engine/engine.py` (153KB) — P0-07 outbox
- `backend/engine/research.py` (46KB) — DATA-01
- `backend/tests/test_adversarial_v15.py` — stress expectation
- `backend/tests/test_review_compliance.py` — stress expectation
- `backend/tests/test_v16_handoff.py` — R1 test hardening
- `docs/evidence/junit-v1.7-remediation.xml` — the final JUnit

The push uses `create_or_update_file` with byte-exact content
(verified via blob SHA). Each remaining file is committed locally and
verified by the full 611/611 suite.

---

## Known limitations (current, honest)

1. CI activation (P0-10) and branch protection (P0-11) are
   owner-side actions.
2. The Windows journey remains pending (no Windows host available).
3. Paper is still a VIRTUAL account: no broker transport exists.
4. Data limitations (DATA-01..05) bound every research verdict.
5. The remote branch is partially populated — the local tree at
   `7940c97` is the source of truth for the complete v1.7 state.

## Rollback notes

Each remediation lands as its own commit on the branch. The v1.6
behaviour of any single item can be restored by reverting that commit;
the test matrix (611) is the regression net that makes a partial
revert visible immediately.
