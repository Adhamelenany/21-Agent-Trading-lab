# Test Report — v1.5.2 dev1 Core Integrity (main baseline closure)

**Track:** Developer 1 — Backend Core Integrity & Release Engineering
**Repository:** `Adhamelenany/21-Agent-Trading-lab`
**Starting point (reviewed):** `main @ f8a51fd53bbbf8e814590684ee36915e356f5e67` (merge of PR #8, 2026-12-28)
**Tested source commit (identity-bound):** `ac4c75af14a603c7104772e9402196c30454811e`
**Report date:** 2026-12-28

---

## 1. Baseline — the REAL run on main (P0-1)

The static review findings were confirmed by an actual clean run (no skips, no
softened assertions):

| Item | Value |
|---|---|
| Command | `python -m pytest backend/tests -v --junitxml=...` |
| Environment | Linux (Ubuntu sandbox), Python 3.12.16, fresh venv from `requirements.txt` |
| Key deps | pandas 3.1.2, numpy 2.5.5, fastapi 0.169.1, starlette 1.11.2, httpx 0.29.0, pytest 9.2.0 |
| Collection | 428 tests collected, 0 collection errors |
| **Baseline result @ f8a51fd** | **18 failed, 410 passed** |
| Raw evidence | `docs/evidence/pytest-main-f8a51fd-baseline.log` + `.xml` (JUnit) |

The old `428 passed` claims belonged to the `research-integrity-rc032` branch
(baseline `main @ 4988945`) and were invalidated on current main by the
RC032-PMRR layer merged through PR #6 (commits `ea217cc`, `07a97ee`,
`bfde725`, `8ab1a1c`): the producer/validator contract was strengthened but
the test fixtures were never rebased onto it.

## 2. Failure classification (all 18, none hidden)

### Class 1 — fixtures not bound to the strict PMRR contract (14 failures)
The PMRR central validator recomputes the served payload's SHA-256 fingerprint
bound to `(symbol, timeframe, bar_ts)` and refuses any declaration that does
not prove out. The test stubs declared `_attempt_conflict_envelope(df,
"injected"/"fixed")` **without** the event binding → the declared fingerprint
could never match the recomputed one → `unknown` → every injected candidate
was refused by the quarantine barrier.

- `test_v152_rc032.py`: T09, T18, T22, T24, T27, T28
- `test_v152_rc_batch.py`: rc03_valid, rc04_mixed, rc05, rc06, rc07, rc07_post
- `test_engine_suite.py`: candle_guard, marks_all_positions

**Fix:** the `freeze` / `freeze_feed` / `fixed` stub helpers now declare with
`symbol=` + `timeframe="1m"`; the conflicted/resolved fixtures now carry REAL
SHA-256 fingerprints computed through `engine.contracts.
canonical_payload_fingerprint` (never shape-only `fp1`/`fp2`), plus valid
`source`, `checked_at` and event binding.

### Class 2 — time-dependent session tests (3 failures)
T54 / T54b (v151_spec) and T81 (remediation) monkeypatched
`agent_05.session_context` — but `session_assessment` resolves that name in
the **sessions module**, so the patch had no effect and the verdicts depended
on the wall clock: the tests passed on weekends/before the US open and failed
exactly during US market hours. **Fix:** patch `engine.sessions.
session_context` (the real resolution point).

### Class 3 — stale identity manifest (1 failure)
T38/T39 compared the on-main `rc032-source-identity.json` (v1 schema, blob
SHAs of the pre-PMRR files) against the current tree. **Fix:** regenerated as
`rc032-source-identity/v2-pmrr` bound to the tested commit (P0-4).

## 3. Contract hardening delivered with the fix (no weakening)

1. **clear cannot hide divergent payloads** — a clear declaration whose
   attempt history contains more than ONE distinct fingerprint is a conflict:
   `attempt_conflict_clear_with_divergent_payloads` (T23d).
2. **duplicate attempt ids with divergent fingerprints** are corrupt evidence
   — rejected explicitly, never silently dict-collapsed (T24b).
3. **not_applicable requires PROVEN internal origin** (P0-3): the Data Feed
   adapter stamps `attempt_conflict_external` on its OWN envelope — a sibling
   field the injected JSON cannot set. An external injection path can never
   grant itself the internal single-result source contract by claiming
   `source="simulator"` in its JSON (T23b, T23c — forgery proven refused
   through the REAL adapter).
4. **binding swaps refused** — symbol/timeframe/bar_ts of a valid declaration
   replayed against another event is corrupt evidence (T22b); a valid envelope
   RESENT for a new event fails the fingerprint recomputation (T22c).
5. **missing mandatory identity** (source / checked_at / pairs) → `unknown`
   with explicit, auditable validation errors (T21b, T24b).

## 4. Durability & migration coverage added (P1-1 / P1-2)

- **T20b** — ledger rotation evicts the detail record → the tombstone refuses
  the redelivery → checkpoint → RESTART → the counter and the refusal both
  survive, and the event is still refused after the restart.
- **T20c** — a schema-7 state file (no revision history, no tombstones, no
  redelivery counters) migrates explicitly to v8: positions preserved, legacy
  quarantine records get SAFE defaults, migrated records are never re-accepted.
- Existing coverage re-verified on the green run: durable_commit_pending
  latch (T13/T14/T15), atomic corrupt-state refusal (T40/T41* family), restart
  restores (T16/T20, T55).

## 5. Final verified run (the evidence chain)

| Gate | Result | Evidence |
|---|---|---|
| Collection | 437 tests (428 + 9 new) | `pytest-dev1-final.log` |
| **Full suite** | **437 passed, 0 failed, 0 skipped** (174.8s) | `pytest-dev1.xml` (JUnit) + `.log` |
| Negative smoke | 18/18 PASS | `NR-dev1-20261228.json/.md` |
| Mutation (v2 harness) | 10/10 caught (0 not_caught, 0 invalid_run, 0 plant_failed) | `MUT-dev1-20261228.json/.md` |
| Test-quality lint | 0 findings | Gate 1 (CI) |
| Source identity | 66/66 blob SHAs matched, `all_matched: true` | `rc032-source-identity.json` (v2-pmrr) |

**Commands (from repo root, Python 3.12):**

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-metadata pytest-json-report httpx
.venv/bin/python -m pytest backend/tests -v --junitxml=docs/evidence/pytest-dev1.xml | tee docs/evidence/pytest-dev1-final.log
.venv/bin/python scripts/negative_smoke_rc032.py --json docs/evidence/NR-dev1-20261228.json --md docs/evidence/NR-dev1-20261228.md
.venv/bin/python scripts/mutation_rc03.py --json docs/evidence/MUT-dev1-20261228.json --md docs/evidence/MUT-dev1-20261228.md
.venv/bin/python scripts/verify_source_identity.py --generate   # at the frozen commit, clean tree
.venv/bin/python scripts/verify_source_identity.py --verify     # exit 0
```

## 6. New test inventory (9)

| Test | Proves |
|---|---|
| `test_T20b_tombstone_refusal_survives_rotation_checkpoint_restart` | P1-1 full durability loop |
| `test_T20c_v7_state_migrates_to_v8_with_safe_quarantine_defaults` | P1-2 explicit migration |
| `test_T21b_missing_mandatory_identity_is_unknown_never_skipped` | fail-closed identity |
| `test_T22b_symbol_timeframe_bar_ts_swap_is_corrupt_evidence` | binding integrity |
| `test_T22c_envelope_resend_for_a_new_event_is_refused` | replayed-evidence refusal |
| `test_T23b_not_applicable_requires_proven_internal_origin` | provenance matrix |
| `test_T23c_injection_path_cannot_forge_the_internal_source` | real-adapter forgery refusal |
| `test_T23d_clear_cannot_hide_divergent_payloads` | conflict cannot be declared clear |
| `test_T24b_incomplete_or_contradictory_attempt_pairs_are_rejected` | pair integrity |

Plus the harness retarget: mutation **M07** now plants "absent evidence
becomes clear" in the central validator (`contracts.py`) where the fail-closed
default actually lives after the PMRR refactor.

## 7. Not tested / out of scope

- No trading-strategy parameters (weights, thresholds, family conditions,
  risk limits) were touched — the diff is integrity-only (10 source files +
  workflow + mutation harness retarget).
- Mutation M07's old anchor is gone by design (see §6); all 10 mutations
  plant against current code.
