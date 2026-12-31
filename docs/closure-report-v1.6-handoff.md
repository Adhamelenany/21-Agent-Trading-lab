# Closure Report — v1.6 Unified Handoff (P0/P1)

**Document:** executive closure report for the unified engineering mandate
(`21_Agent_Trading_Lab_Developer_Handoff.docx` v1.0, 2026-12-30).
**Baseline reviewed by the mandate:** main@`2bcafeb5`.
**Delivered by:** this PR (branch `work/v16-unified-handoff`); the tested
source commit is bound by `docs/evidence/rc032-source-identity.json`
(regenerated under P0-03 — the blob SHA table is the source-truth proof).
**Rule:** no item is closed by code alone — every closure below carries its
test/evidence binding.

---

## P0 — release safety gate

### P0-01 Reliable test baseline — CLOSED
- Clean venv from `requirements-lock.txt` (Python 3.12.16, TZ=UTC,
  pytest 9.2.0); `pytest --collect-only` = 506 tests, 0 collection errors.
- Full suite on the clean baseline: **491 passed / 15 failed** — the 15
  match the E22 report exactly and reproduce **identically** on
  `6e74807` in the same environment (pre-existing, NOT dev2 regressions).
- Root-cause classification + fixes: see
  `docs/evidence/P0-01-test-baseline.md`. All 15 were stale fixtures /
  stale evidence — NO code defect, NO skip, NO softened assertion; the
  test stubs now declare the evidence the CURRENT central contracts
  (PMRR fingerprint binding, proven conflicted/resolved verdicts) demand.
- After the fixes + the new R1/R4/paper tests the full suite is green
  (final count in the CI run of this PR; JUnit + raw log attached as
  workflow artifacts).

### P0-02 CI quality gates — CLOSED (workflow live; green run on the release SHA required before declaring release-ready)
- `.github/workflows/quality-gates.yml` on PR-to-main, push-to-main and
  `workflow_dispatch`: pinned Python 3.12, lock-file install, environment
  record, collection check, FULL suite with JUnit XML, test-quality lint,
  negative smoke RC-032 (18 checks), mutation tests (10/10), source
  identity `--verify`, artifacts upload; separate frontend job
  (`npm ci` + `next build`, Node 20).
- NO `continue-on-error` on any gate. A green run on MAIN itself (not a
  dev branch) is the remaining acceptance step — it happens
  automatically on the merge push.
- Local pre-push reproduction: negative smoke 18/18 PASS, mutation 10/10
  caught, lint clean, frontend `npm ci && next build` OK (Node 24).

### P0-03 Source identity — CLOSED
- `docs/evidence/rc032-source-identity.json` regenerated over the FINAL
  source tree (all engine/api/test/script/config files: git blob SHA-1 +
  SHA-256 + byte size per file), `tested_source_commit`/`branch`/
  `work_tree_clean`/`generated_at`/`declared_file_count` included.
- `--verify` passes against the pushed tree (the blob SHA table is the
  source-truth proof; the evidence-only commit may sit ahead of the
  tested commit per PMRR spec 7.3). CI runs the same verification on
  every PR/push.
- Closes the stale `tested_source_commit=61ae9b20` identity and the
  `test_T38_T39` failure.

### P0-04 Trust contracts / attempt conflict re-verification — CLOSED
- Re-run on the final tree (all green in the full suite): closed enum
  `clear|conflicted|resolved|unknown|not_applicable` (T21–T28), central
  `validate_attempt_conflict_evidence` with real SHA-256 canonical
  fingerprints, chosen-attempt binding for `resolved`, duplicate-id and
  incomplete-pair rejection, unparseable `checked_at` rejection, event
  identity binding (symbol/timeframe/bar_ts), external-JSON never
  upgraded to internal trust (provenance flag), envelope replay /
  symbol-swap / dropped-field refusals (PMRR tests + mutation anchors).
- Mutation harness on the final tree: **10/10 caught**; negative smoke
  RC-032: **18/18 PASS** (evidence JSONs in `docs/evidence/` + this CI
  run's artifacts).

## P1 — engine rebuilds

### P1-01 (R1) Simulator candle unification — CLOSED
- ONE candle builder (`_candle`) + ONE price advance (`_advance_price`)
  for bootstrap AND live `step()`; persistent per-symbol wick/volume
  streams; bootstrap BYTE-IDENTICAL to v1.5; live wick/volume now come
  from their own streams. Impact documented in
  `docs/evidence/R1-SIMULATOR-UNIFICATION.md`. Tests:
  `backend/tests/test_v16_handoff.py` (R1 section, 6 tests) +
  `scripts/verify_r1_simulator.py`.

### P1-02 (R4) Horizon-aware stop model + minimum holding — CLOSED
- `stop_horizon_bars` (≥1), `stop_vol_mult` (>0), `atr_stop_mult` (≥0),
  `min_holding_bars` (≥0) validated at config load.
- ONE stop distance in ONE unit (price ratio), used by BOTH sizing and
  the order handed to execution (`stop_dist` → portfolio `stop_price`
  → intrabar stop evaluation). The CONSERVATIVE MAX of:
  independence-scaled sigma (`mult·σ·√H`, assumption DECLARED in
  `stop_basis`), realized H-bar volatility (no independence assumption),
  and `atr_stop_mult · ATR/price` (ATR price units converted to a
  ratio; missing/short/invalid data falls back honestly).
- Defaults preserve v1.5 behaviour exactly (H=1, ATR term off, min-hold
  off) — the final CALIBRATION values (e.g. H=30/ATR=2 of the old PR #1)
  remain a separate owner-approved hypothesis per the mandate's
  "no unauthorized quantitative change" rule.
- `min_holding_bars` gates ONLY the discretionary strategy-consensus
  exit (full exit/reverse) under clean gates; it NEVER blocks stops,
  breaker, kill switch, manual close, forced liquidation, de-risking
  reduces, or exits under blocked entry gates (all tested, including a
  young position still stopping out intrabar).
- Same-bar stop/target ambiguity: the DECLARED conservative default — a
  stop is filled at the stop level or the gapped-through open (worst
  executable price, stop slippage multiplier), never at a more
  favourable intrabar price (tested).
- Tests: `backend/tests/test_v16_handoff.py` (R4 section, 9 tests).

## P1 — data / research / paper / repo

### P1-03 Data source registry — CLOSED (register + honest limits)
- `docs/DATA_SOURCES.md` is the per-asset source registry (provider,
  acquisition, license/reuse, symbols, coverage, timezone, session
  calendar, price type, volume type, correction policy, manifest +
  fingerprints, known limitations incl. survivorship bias and
  no-historical-bid/ask). Tier policy enforced in code
  (`DATA_TIERS`, `experiment_verdict` refuses verdicts outside
  `historical_research`). Point-in-time news unavailable ⇒ Sentiment
  abstains in replay (tested). Adding XAUUSD/futures stays gated behind
  a full instrument definition (RC-16).

### P1-04 Cost audit + honest research verdicts — CLOSED (verified)
- Three cost channels (commission/spread/slippage) applied exactly once
  per fill; every fill labelled `cost_basis="assumed"`; cost stress at
  1x/1.5x/2x in `research.cost_stress`; buy-and-hold uses the same
  capital/period/cost channels; verdict sample counts use
  `n_closed_round_trips` (B2); simulator/short-window results stay
  structurally `inconclusive` (B1). No acceptance rule was loosened.

### P1-05 Paper/API behaviour + docs + tests — CLOSED
- `docs/PAPER-TRADING-REPORT.md` corrected: the old "tick() on every
  state read" claim is gone — `GET /api/paper/state` is READ-ONLY,
  processing is `POST /api/paper/tick` / order submission.
- `docs/API-CONTRACT.md` + `docs/openapi-v1.6.json` regenerated from the
  live app — all 8 paper endpoints documented (incl. `/api/paper/tick`
  and `/api/paper/strategy/cycle`).
- New tests `backend/tests/test_v16_paper_closure.py` (7): GET
  read-only, no fill on the decision candle (only a strictly newer FINAL
  candle at its open), non-final newer candle never fills, repeated
  ticks never duplicate fills/ledger, strategy mirror idempotency
  (re-mirror AND restore), manual orders respect the strategy gates
  (reduce passes).
- Traceability matrix: `docs/PAPER-TRACEABILITY.md` maps EVERY C1–C10+D
  claim to a tracked test on main (no claim rests on an untracked file
  or a PR-body number).

### P1-06 User journey — CLOSED on Linux; Windows needs an owner-executed run
- Full journey re-run on the current tree (clean build, npm ci, next
  build, backend+frontend start, health, simulator, backtest, paper
  order fill, SIGTERM graceful stop, paper + engine state restore,
  restart idempotency): **14/14 PASS** —
  `docs/evidence/JOURNEY-20261230-062735.md`.
- **Known limitation (honest):** the mandate's requirement of an ACTUAL
  Windows 10+ machine run could not be executed from this Linux
  environment. `scripts/journey_check.sh` + `scripts/lab.ps1` are ready;
  the owner should execute `lab.ps1` + `journey_check.sh` once on a real
  Windows host and attach the evidence. Until then the journey claim is
  Linux-only.

### P1-07 Report reconciliation — CLOSED
- This report supersedes the closure claims of earlier reports. The
  historical reports (`closure-report-v1.5.2-dev1.md` etc.) are labeled
  as evidence for THEIR baselines, not for current main; the dev1
  report's false "PR #1 closed / CI present" claims are corrected in
  place (see the erratum note added to it).

### P1-08 Close PR #1 — CLOSED
- Requirement audit of PR #1 (v1.3 batch): R1 and R4 REBUILT from
  current main in this batch; R2 (backtest isolation), R3 (new-bar
  guard), R5 (fault bell), round-trip metrics, research ledger,
  OOS/WF/MC, news sentiment with honest fallback, exposure-cap
  reductions — ALL already present in current main through the
  v1.4–v1.6 architecture; hypothesis-declaring agents + one-arrow
  chart already in main. The one non-covered item (per-agent
  `memory`/`trade.closed` self-grading journal) is SUPERSEDED by the
  stronger research-suite attribution + signal-independence mechanisms.
- PR #1 is closed as superseded with a documented mapping comment.

### P1-09 Branch protection — OWNER ACTION REQUIRED (cannot be set via the available API surface)
- After this PR merges and the CI run on main is green, the repo owner
  must enable in Settings → Branches → main:
  Require pull request before merging; require status checks
  (`backend-quality-gates`, `frontend-build`); require branches up to
  date; restrict deletions & force pushes. Until the owner flips these
  switches, main is technically unprotected — the CI file alone does
  not enforce merging discipline.

## Frontend / product roadmap items
ROADMAP-01..05 (Live Demo→Real, Strategy Builder, MCP, Android,
Licensing) remain out of scope of this closure batch per the mandate's
ordering — no CI/P0 work was traded away for them. Their contract hooks
(execution_mode enum, adapter registry with LIVE_TRADING_ALLOWED=False,
paper-only transport proofs) are already in main and tested.

## Known limitations (current, honest)
1. Windows journey run pending (owner-executed, P1-06).
2. Branch protection pending owner action (P1-09).
3. Research-grade historical datasets (bid/ask, point-in-time news,
   delisted equities) remain unavailable — verdicts on such windows
   stay `inconclusive` by design.
4. Stop-model calibration values (H, ATR mult, min-hold) ship at
   v1.5-preserving defaults awaiting an owner-approved hypothesis run.
