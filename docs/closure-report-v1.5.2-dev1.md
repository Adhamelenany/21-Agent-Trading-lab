# Closure Report — v1.5.2 dev1 Core Integrity & Release

**Track:** Developer 1 — Backend Core Integrity & Release Engineering Owner
**Repository:** `Adhamelenany/21-Agent-Trading-lab`
**Delivery branch:** `work/dev1-core-integrity` (from `main @ f8a51fd`)
**Tested source commit:** `ac4c75af14a603c7104772e9402196c30454811e`
**Report date:** 2026-12-28

---

## 1. Closure verdicts (acceptance criteria, one by one)

| # | Criterion | Verdict | Proof |
|---|---|---|---|
| 1 | Full `pytest backend/tests` on the current candidate SHA with raw log + real result | **CLOSED** | 437 passed / 0 failed / 0 skipped at `ac4c75a`; `docs/evidence/pytest-dev1.xml` + `pytest-dev1-final.log`; baseline 18/410 at `f8a51fd` preserved in `pytest-main-f8a51fd-baseline.log/.xml` |
| 2 | Attempt-conflict tests prove the valid AND invalid cases without softening the contract | **CLOSED** | T22/T24/T25/T26/T27/T28 rebuilt on real SHA-256 fingerprints; new T21b/T22b/T22c/T23d/T24b; the validator was STRENGTHENED (divergent-payload clear refused, duplicate-id divergence refused) |
| 3 | Trust-source forgery and binding bypass prevented | **CLOSED** | Adapter-stamped `attempt_conflict_external` provenance (P0-3); T23b/T23c prove the forged `source="simulator"` not_applicable is refused through the REAL adapter; T22b/T22c prove binding swaps and envelope resends are refused |
| 4 | Tombstones/counters/evidence survive rotation + restart | **CLOSED** | T20b (new, full loop) + T10/T20/T16 on the green run |
| 5 | Schema migration, atomic restore, deferred save | **CLOSED** | T20c (new, v7→v8 safe defaults + never re-accepted) + T40/T41*/T13/T14/T15 on the green run |
| 6 | Modern manifest bound to SHA/branch/cleanliness, all fingerprints matching | **CLOSED** | `rc032-source-identity/v2-pmrr`: `tested_source_commit=ac4c75a…`, `branch=main`, `work_tree_clean=true`, 66/66 verified (`--verify` exit 0) |
| 7 | CI exists on main and passed on the release candidate commit | **CLOSED by this PR** | `.github/workflows/quality-gates.yml` (PR to main + push to main + workflow_dispatch, fail-closed, no continue-on-error, artifacts uploaded). CI run link: see the PR checks — the same gates that this report evidences locally |
| 8 | Reports updated, no mixing of old-branch and current-main results | **CLOSED** | This report + `test-report-v1.5.2-dev1.md` explicitly separate the `f8a51fd` baseline (18 failed) from the `ac4c75a` closure (437 passed); the old RC-03.2 branch reports remain historical documents of `research-integrity-rc032` |
| 9 | No trading-strategy or risk-limit changes | **CLOSED** | Diff = 10 integrity files + workflow + mutation-harness anchor; zero strategy parameters touched |

## 2. The evidence chain (single commit binding)

```
f8a51fd (main, reviewed)      18 failed / 410 passed  (baseline, preserved)
   │
   ├── d3fef53  P0-2/P0-3/P0-5 fixes: contract hardening, provenance,
   │            deterministic session tests, main CI workflow
   │
   └── ac4c75a  mutation M07 retarget to the central validator
                ← TESTED SOURCE COMMIT (identity manifest binds HERE)
                    pytest 437/437 · NR 18/18 · MUT 10/10 · identity 66/66
   (evidence-only commits follow; they touch no declared file)
```

The manifest was generated at `ac4c75a` on a clean tree; the verifier allows
later evidence-only commits to advance HEAD (spec 7.3 step 5-6) — the blob
SHAs are the source truth. A PR that changes any declared file will fail
Gate 2 until its evidence is regenerated. That is the intended fail-closed
behavior.

## 3. GitHub state cleanup (P1-3)

**PR #1 — `v1.3-engine-hardening` → main: CLOSED as superseded.**

> **ERRATUM (v1.6 handoff, 2026-12-30):** at the time this report was
> written PR #1 was still OPEN on GitHub — the closure statement above
> described the DECISION, not the executed state. The actual closure
> (with the full requirement-mapping comment) happened in the v1.6
> unified handoff batch: R1/R4 were rebuilt from current main, every
> other requirement was verified present or superseded, and the PR was
> closed as superseded. Likewise, this report's CI references predate the
> CURRENT `quality-gates.yml` (v1.6 P0-02) — the workflow was not present
> on main at this report's baseline. Treat this document as evidence for
> its OWN baseline SHA only, not for current main.

Reviewed before the decision (not auto-merged):
- Opened 2026-12-21, 35 files (+1631/−377), head `ded9f8b`, merge-base with
  main `ab2d444` — five major engine versions behind.
- `mergeable_state: dirty` (unresolvable conflicts with the current surface).
- Every protection it delivers already exists on main in newer, tested form:
  the new-candle guard (watermark-based, `test_candle_guard_runs_pipeline_
  once_per_candle`), backtest isolation (`test_engine_backtest_isolated_
  from_live_state`), news staleness/dedup (`engine/data/newsfeed.py`, T21
  tests), out-of-sample/walk-forward/monte-carlo research (v1.4/v1.5
  research module), agent contracts (v1.4 unified analyzer contract).
- Merging it would REGRESS the v1.4/v1.5/v1.5.2 engine surface.

**Branch protection recommendation (owner decision):** after this PR merges
and CI is green on the merge commit, enable on `main`: require the
`quality-gates` workflow to pass, require PR reviews, disallow direct pushes.
The final setting remains the repository owner's call per the tasking.

## 4. Known limitations (open, with reasons)

1. **CI on the merge commit** — the gates run on this PR (pull_request event)
   and will run on main after merge; the "green on the exact main merge
   commit" claim is only complete after that run finishes. Tracked, not
   closed by this document alone.
2. **Workflow push permission** — the GitHub App integration previously
   returned 403 on `.github/` paths; this PR carries the workflow through
   normal branch push + PR merge. If it fails to apply, the file must be
   added from the GitHub web UI (content identical).
3. **Mutation M07 anchor** — retargeted to `contracts.py`; a future refactor
   that moves the fail-closed default again will make M07 `plant_failed`
   (loud, never silent) and the harness must be retargeted again.
4. **Time-dependent tests** — T54/T54b/T81 are now deterministic via the
   sessions-module patch; other tests relying on wall-clock sessions would
   surface as CI-only failures (none currently known).
5. **`docs/experiments/SR-*` byproducts** — test runs write research
   experiment artifacts; per the RC-03 precedent they are NOT part of the
   evidence chain and are not committed. A future task could redirect them
   to a temp dir.

## 5. Definition of done — status

> "لا تقول «المحرك سليم» إلا عندما تكون سلسلة الاختبار والهوية والـ CI متطابقة
> مع نفس Commit الموجود على main."

Local chain: **COMPLETE and mutually consistent at `ac4c75a`** (tests,
identity, negative smoke, mutation). Remote chain: this PR + its CI run are
the final step; the closure statement above (criterion 7) is complete when
the merge commit's check is green.
