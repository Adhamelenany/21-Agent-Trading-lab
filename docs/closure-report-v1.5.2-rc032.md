# Closure Report - v1.5.2 RC-03.2 (Quarantine Verification Closure)

Branch: `research-integrity-rc032` (baseline main @ `4988945`)
Date: 2026-12-28

## What RC-03.2 delivers

1. **Engine-isolated idempotency gates** - the quarantine ledger, revision
   tombstones and event counters live entirely inside the engine; aborted
   cycles roll the ledger back exactly (test_v152_rc032.py T17).
2. **Immediate durable save** - any `quarantine_ledger_changed` transition
   persists the ledger in the same cycle, no manual save needed (T11/T12),
   and the refused evidence is on disk right after `run_cycle()`.
3. **`durable_commit_pending` block** - a failed atomic snapshot latches the
   pending state and refuses OPEN/INCREASE/REVERSE until a successful retry
   clears it (T13/T14/T15).
4. **`attempt_conflict` producer wiring** - the truth table verdicts
   (`clear` / `unknown` / `conflict` / `resolved`) match the spec exactly;
   absent conflict evidence is `unknown`, never `clear` (T21-T27).
5. **Schema v8 + v7 -> v8 migration** - quarantine ledger, revision history
   and counters persist and restore across restart (T16, T20).

## Verdict

| Requirement | Verdict | Evidence |
|---|---|---|
| Full suite green | **428 passed / 0 failed / 0 skipped** | pytest-rc032-final.log, pytest-rc032.xml |
| Mutation harness cannot be fooled | **10/10 caught** | MUT-RC032-20261227-final.json/.md |
| Durability + idempotency harness | **18/18 PASS** | NR-RC032-20261227-130927.json/.md |
| Pushed source == tested source | **66/66 blob SHAs match** | rc032-source-identity.json |
| Byte-exact push to the branch | **verified per file** | commits 0bc8927..d435f133 on research-integrity-rc032 |

## Files landed on the branch (verified byte-exact after every push)

Source: `engine.py`, `config.py`, `agent_04_data_feed.py`,
`agent_05_data_quality.py`, `rc03_compat.py`, `test_v152_rc03.py`,
`test_v152_rc031.py`, `test_v152_rc032.py`, `test_v152_rc_batch.py`,
`test_review_compliance.py`, `test_adversarial_v15.py`,
`test_engine_suite.py`, `test_v151_spec.py`, `test_v152_closure.py`,
`mutation_rc03.py`, `negative_smoke_rc032.py`, `test_quality_lint.py`,
`verify_source_identity.py`.
Evidence: the six `docs/evidence/` artifacts listed in the test report plus
this closure report.

## Known remaining item

`.github/workflows/quality-gates.yml` could not be created through the
GitHub App integration (403 "Resource not accessible by integration" on
`.github/` paths - the integration lacks the `workflows` permission on this
repository). The complete workflow content (lint gate, source-identity
gate, full-suite gate, negative-smoke gate) is prepared and must be pushed
manually, or the app must be granted the `workflows: write` permission for
this repository. Until then, CI status on GitHub is not applicable; all
quality gates were executed locally with the evidence above.

## Deliberately not pushed

`docs/experiments/SR-*` (94 untracked experiment artifacts) - same policy
as the RC-03 precedent; they are session-local research outputs, not
release evidence.
