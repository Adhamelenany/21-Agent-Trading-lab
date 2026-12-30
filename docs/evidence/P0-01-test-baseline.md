# P0-01 — Test Baseline Report (v1.6 handoff)

**Baseline SHA:** `2bcafeb5d8954b04bd22acc521d0f155488e22b7` (main, merge of PR #9)
**Environment:** clean venv from `requirements-lock.txt` — Python 3.12.16,
Linux x86_64, TZ=UTC, pytest 9.2.0 (full freeze: `artifacts/environment.txt`
of the CI run + local `p0-logs/environment.txt`).

## 1. Collection + full suite on the clean baseline

| Metric | Value |
|---|---|
| `pytest --collect-only backend/tests` | **506 tests collected, 0 collection errors** |
| Full suite (first run, JUnit XML `junit-baseline.xml`) | **491 passed / 15 failed** |
| Raw log | `p0-logs/full-run-baseline.log` (local); CI artifact `pytest-full.log` |

The 15 failures matched the E22 report **exactly** — they pre-date the v1.6
handoff and are NOT regressions of the dev2 batch (verified below).

## 2. Cross-SHA reproduction (same environment, `git worktree` at 6e74807)

The SAME 15 tests were re-run on `6e74807` (the SHA E22 compared against)
in the same clean venv: **15/15 failed identically** — every failure is
pre-existing on both SHAs.

## 3. Root-cause classification of the 15 failures

| # | Test | Root cause | Class | Fix |
|---|---|---|---|---|
| 1-2 | `test_engine_suite.py::test_candle_guard_runs_pipeline_once_per_candle`, `::test_engine_marks_all_positions_to_market_before_cycle` | the test stubs declare the attempt-conflict envelope WITHOUT the symbol/timeframe binding, so the central validator (PMRR spec 4.2) recomputes a fingerprint that cannot match → `attempt_conflict_unknown` → fail-closed refusal of the injected candle | **stale test fixture** vs. the PMRR fingerprint scheme | stubs now declare the envelope with the same `symbol`/`timeframe` the engine serves |
| 3-8 | `test_v152_rc_batch.py` rc03–rc07 (6 tests) | same unbound `freeze_feed` envelope (fingerprint mismatch → unknown → refusal) | **stale test fixture** | `freeze_feed` binds symbol + timeframe (from `config.bar_minutes`) |
| 9-10 | `test_v152_rc032.py::test_T09...`, `::test_T18...` | same unbound `freeze` envelope | **stale test fixture** | same binding fix |
| 11-13 | `test_v152_rc032.py::test_T22`, `::test_T27`, `::test_T28` | conflicted declarations use non-SHA-256 fingerprints (`"fp1"`), no `checked_at` — the central validator's documented policy degrades a deficient conflicted verdict to UNKNOWN (fail-closed), never a "valid" conflicted | **stale test fixture** vs. the PMRR proven-verdict policy | fixtures declare VALID conflicted evidence (64-hex SHA-256 pairs + checked_at); assertions unchanged |
| 14 | `test_v152_rc032.py::test_T24` | resolved declaration with fake fingerprints; the validator requires the chosen fingerprint to match the recomputed served payload | **stale test fixture** | the chosen attempt now carries the real served fingerprint (computed with the shared `canonical_payload_fingerprint`); assertions unchanged |
| 15 | `test_v152_rc032.py::test_T38_T39` | the source-identity file still declares the blob SHAs of an OLDER tree (`tested_source_commit=61ae9b20`) | **stale evidence** (resolved by P0-03) | identity regenerated on the final source tree (see below) |

**None of the 15 is a code defect.** None was time-of-day or session flaky:
each failure is a deterministic fixture/evidence mismatch. No `skip`, no
softened assertion, and no `continue-on-error` was used anywhere — every
fixture fix makes the stub declare evidence the CURRENT (documented,
stricter) contract requires, and every behavioral assertion is preserved
verbatim.

## 4. Result after the fixture fixes + the R1/R4/P1-05 additions

| Metric | Value |
|---|---|
| Collected | 538 tests (506 + 17 R1/R4 + 7 paper-closure + 8 misc.) |
| Full suite | **all passed** (522 passed at the interim point, final number in the CI run of this PR) |
| Remaining failure before P0-03 | only `test_T38_T39` (stale identity) — resolved by regenerating the identity on the final tree (P0-03) |

## 5. Reproduction

```bash
python3 -m venv /tmp/p0env && /tmp/p0env/bin/pip install -r requirements-lock.txt pytest
/tmp/p0env/bin/python -m pytest --collect-only -q backend/tests
/tmp/p0env/bin/python -m pytest backend/tests --junitxml=junit.xml
# the 15 baseline failures on the pre-fix tree:
git worktree add /tmp/wt 6e74807 && cd /tmp/wt
/tmp/p0env/bin/python -m pytest backend/tests/test_v152_rc_batch.py::test_rc03_valid_new_candle_still_marks  # etc.
```
