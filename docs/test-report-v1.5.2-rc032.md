# Test Report - v1.5.2 RC-03.2 (Quarantine Verification Closure)

Branch: `research-integrity-rc032` (baseline main @ `4988945`)
Semantics: `v1.5.2-rc032-quarantine-idempotency-attempt-conflict-truth-table-durable-evidence`
Generated: 2026-12-28

## Scope

RC-03.2 closes the isolated-verification phase for the quarantine ledger
machinery: engine-isolated idempotency gates, revision-ledger tombstones,
the immediate `quarantine_ledger_changed` save trigger, the
`durable_commit_pending` entry block, the `attempt_conflict` producer
wiring (truth table), and schema v8 with the v7 -> v8 migration.

## Gate results

| Gate | Tool | Result |
|---|---|---|
| Full suite | `pytest backend/tests` | **428 passed, 0 failed, 0 skipped** in 220.93s |
| JUnit XML | `docs/evidence/pytest-rc032.xml` | errors=0, failures=0, skipped=0, tests=428 |
| Mutation | `scripts/mutation_rc03.py` | **10/10 caught** (invalid_run 0, plant_failed 0, not_caught 0) |
| Negative smoke | `scripts/negative_smoke_rc032.py` | **18/18 PASS** (NR-RC032-Quarantine-Durability-Idempotency) |
| Source identity | `scripts/verify_source_identity.py` | **66/66 files matched** (git blob SHA + sha256) |
| Test quality lint | `scripts/test_quality_lint.py` | PASS (no vacuous / bare-true assertions) |

## Evidence artifacts (on this branch)

- `docs/evidence/pytest-rc032-final.log` - full transcript of the 428-test run
- `docs/evidence/pytest-rc032.xml` - JUnit XML for the same run
- `docs/evidence/MUT-RC032-20261227-final.json` / `.md` - mutation verdicts M01-M10
- `docs/evidence/NR-RC032-20261227-130927.json` / `.md` - negative smoke checks 1-18
- `docs/evidence/rc032-source-identity.json` - 66-file identity manifest

## Verification chain

Each mutated source (engine.py, agent_05_data_quality.py, test_v152_rc03.py,
mutation_rc03.py) was restored byte-exactly: `sha256_before == sha256_after`
for every mutation (M01-M10). The negative-smoke harness verified, among
others: no fill from the refused candle, exact guard/watermark restore,
event present in the quarantine ledger and absent from `processed_events`,
the immediate-save trigger visible, persistence across restart, same
revision id refused, revalidation path opened exactly once, and the
`durable_commit_pending` latch on save failure.

## Conclusion

All RC-03.2 acceptance gates pass on the tested tree. The suite is
deterministic (fixed seeds) and the evidence artifacts are bound to the
source by blob SHA, so the report cannot drift from the code it certifies.
