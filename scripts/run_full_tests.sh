#!/usr/bin/env bash
# v1.5.2 FINAL CLOSURE (spec P0-12): credible, machine-generated test
# verification with FAIL-SAFE evidence handling.
#
# Guarantees (and what it does NOT overclaim):
# - ONE reliable source for the work-tree identity:
#   `git status --porcelain --untracked-files=all`, categorised into
#   staged / modified / deleted / untracked counts, captured BEFORE this
#   script writes its own report (work_tree_before_test). The old
#   `git diff`(+`--cached`) check was blind to UNTRACKED files (T152).
# - by DEFAULT a dirty tree is REFUSED (spec 6.3): set ALLOW_DIRTY=1 to
#   permit it, in which case the report says DIRTY in every verdict
#   line and is never presented as a clean-source result.
# - a failing `pytest --collect-only` cannot produce a PASSED report
#   (T154); an unparseable pytest summary cannot produce a PASSED
#   report (T155); the collected==passed+failed+skipped+xfail+xpassed
#   +errors equation is verified and a mismatch marks the numbers
#   INCONSISTENT instead of reporting success (6.4).
# - the numbers are PARSED FROM THE ACTUAL pytest output - never
#   hand-written; the raw stdout/stderr log is kept with a UNIQUE
#   per-run path (6.4) and its sha256 is recorded in the report.
# - network honesty: the SETUP phase installs from PyPI; the TEST phase
#   is local/offline (simulator source). NOT claimed network-isolated.
#
# Usage (repo root):  bash scripts/run_full_tests.sh
# Env: QENGINE_TEST_VENV, QENGINE_TEST_REPORT, ALLOW_DIRTY=1
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${QENGINE_TEST_VENV:-/tmp/qengine-venv}"
REPORT="${QENGINE_TEST_REPORT:-$ROOT/docs/test-report-v1.5.2.md}"
ALLOW_DIRTY="${ALLOW_DIRTY:-0}"
RUN_STAMP="$(date -u +%Y%m%d-%H%M%S)"
# FIC-10 (spec 12.2/12.3.5): the raw pytest log is EVIDENCE, not scratch
# - it must live OUTSIDE ephemeral /tmp (or be copied into a permanent
# evidence bundle) with its sha256 recorded. Default: docs/evidence/
# in-repo (committed with the report); override with QENGINE_LOG_DIR.
LOG_DIR="${QENGINE_LOG_DIR:-$ROOT/docs/evidence}"
mkdir -p "$LOG_DIR" 2>/dev/null || LOG_DIR="/tmp"
PYTEST_LOG="$LOG_DIR/pytest-v152-${RUN_STAMP}-$$.log"

fail_no_report() {   # a failure BEFORE any test run writes no success report
    echo "FATAL: $1 - no test report is written" >&2
    exit 2
}

# ---------------------------------------------------------------- [1]
# source identity - captured BEFORE the script generates its own report.
# The categorisation logic lives in scripts/report_lib.py (THE SAME code
# the T150-T156 tests exercise - no bash/test drift).
echo "[1/6] source identity (work_tree_before_test)"
GITSHA=$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo "(not a git checkout)")
BRANCH=$(git -C "$ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
TREE_JSON=$(python3 "$ROOT/scripts/report_lib.py" tree-state)
STAGED=$(echo "$TREE_JSON" | sed -n 's/.*"staged": \([0-9]*\).*/\1/p')
MODIFIED=$(echo "$TREE_JSON" | sed -n 's/.*"modified": \([0-9]*\).*/\1/p')
DELETED=$(echo "$TREE_JSON" | sed -n 's/.*"deleted": \([0-9]*\).*/\1/p')
UNTRACKED=$(echo "$TREE_JSON" | sed -n 's/.*"untracked": \([0-9]*\).*/\1/p')
TOTAL=$(echo "$TREE_JSON" | sed -n 's/.*"total": \([0-9]*\).*/\1/p')
: "${STAGED:=0}"; : "${MODIFIED:=0}"; : "${DELETED:=0}"; : "${UNTRACKED:=0}"; : "${TOTAL:=0}"
if [ "$TOTAL" -eq 0 ]; then
    TREE_STATE="clean"
else
    TREE_STATE="dirty (staged=$STAGED modified=$MODIFIED deleted=$DELETED untracked=$UNTRACKED total=$TOTAL)"
fi
if [ "$TOTAL" -gt 0 ] && [ "$ALLOW_DIRTY" != "1" ]; then
    echo "REFUSING to test a DIRTY source tree (spec P0-12/6.3):" >&2
    echo "  $TREE_STATE" >&2
    echo "  commit the changes (or set ALLOW_DIRTY=1 for an explicitly" >&2
    echo "  disclosed dirty-tree run that can never claim a clean source)" >&2
    exit 3
fi
TREE_STATE="${TREE_STATE} [work_tree_before_test, ALLOW_DIRTY=$ALLOW_DIRTY]"
REQ_HASH=$(sha256sum "$ROOT/requirements.txt" 2>/dev/null | awk '{print $1}' || echo "n/a")
DATE=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

# ---------------------------------------------------------------- [2]
echo "[2/6] clean virtual environment -> $VENV (network: PyPI install)"
rm -rf "$VENV"
if ! python3 -m venv "$VENV" 2>/tmp/venv-setup.log; then
    fail_no_report "venv creation failed"
fi
if ! "$VENV/bin/pip" install -q --disable-pip-version-check \
        -r "$ROOT/requirements.txt" pytest 2>/tmp/pip-install.log; then
    fail_no_report "dependency installation failed"
fi

cd "$ROOT"
PY="$VENV/bin/python"

# ---------------------------------------------------------------- [3]
echo "[3/6] pytest --collect-only"
set +e
COLLECT_OUT=$("$PY" -m pytest --collect-only -q backend/tests/ 2>&1)
COLLECT_RC=$?
set -e
COLLECTED=$(echo "$COLLECT_OUT" | tail -1 | awk '{print $1}')
if [ "$COLLECT_RC" -ne 0 ] || ! [[ "$COLLECTED" =~ ^[0-9]+$ ]]; then
    # T154: a failed collection can never yield a success report
    {
        echo "# Test Report - v1.5.2 (FAILED at collection)"
        echo ""
        echo "| Item | Value |"
        echo "| --- | --- |"
        echo "| Verdict | FAILED (pytest --collect-only failed, rc=$COLLECT_RC) |"
        echo "| tested_source_commit | $GITSHA |"
        echo "| work tree | $TREE_STATE |"
        echo "| Collected | UNPARSEABLE: $(echo "$COLLECT_OUT" | tail -1) |"
    } > "$REPORT"
    echo "FATAL: collection failed - FAILED report written (never PASSED)" >&2
    exit 4
fi

# ---------------------------------------------------------------- [4]
echo "[4/6] pytest (full suite)"
set +e
"$PY" -m pytest backend/tests/ -q -p no:cacheprovider --tb=short \
    > "$PYTEST_LOG" 2>&1
RC=$?
set -e
tail -1 "$PYTEST_LOG"

# ---------------------------------------------------------------- [5]
echo "[5/6] parsing + CONSISTENCY verification (via scripts/report_lib.py)"
SUMMARY=$(tail -1 "$PYTEST_LOG")
count() { (echo "$SUMMARY" | grep -o "[0-9]* $1" || true) | awk '{print $1}' | head -1; }
PASSED=$(count passed);    PASSED=${PASSED:-MISSING}
FAILED=$(count failed);    FAILED=${FAILED:-0}
SKIPPED=$(count skipped);  SKIPPED=${SKIPPED:-0}
XFAILED=$(count xfailed);  XFAILED=${XFAILED:-0}
XPASSED=$(count xpassed);  XPASSED=${XPASSED:-0}
ERRORS=$(count errors);    ERRORS=${ERRORS:-0}

# T154/T155 + 6.4: the SAME verify_counts the tests exercise decides
# whether the numbers may be certified at all.
VERIFY=$(python3 "$ROOT/scripts/report_lib.py" verify-counts \
    "$COLLECTED" "$SUMMARY" || true)
case "$VERIFY" in
    "OK"*) VERIFY_STATE="consistent" ;;
    "INCONSISTENT"*) VERIFY_STATE="$VERIFY" ;;
    *) VERIFY_STATE="INCONSISTENT (verify-counts failed: $VERIFY)" ;;
esac

if [[ "$VERIFY_STATE" == INCONSISTENT* ]]; then
    VERDICT="$VERIFY_STATE"
elif [ "$RC" -ne 0 ]; then
    VERDICT="FAILED (pytest exit code $RC)"
elif [ "${XPASSED:-0}" -gt 0 ]; then
    # FIC-10 (spec 12.3.8): an UNEXPECTED XPASS is a RELEASE-GATE BLOCKER
    # - a test marked xfail that passed means the known limitation it
    # documents no longer holds and the suite's claims are stale.
    VERDICT="FAILED (unexpected xpassed=$XPASSED - release gate)"
else
    VERDICT="PASSED"
fi
if [ "$TOTAL" -gt 0 ]; then
    # a dirty-tree run can never be presented as a clean-source result
    VERDICT="$VERDICT [DIRTY TREE: $TREE_STATE]"
fi
LOG_SHA=$(sha256sum "$PYTEST_LOG" 2>/dev/null | awk '{print $1}' || echo "n/a")

PYVER=$("$PY" -c "import sys; print(f'{sys.version.split()[0]}')")
PLATFORM=$("$PY" -c "import platform; print(f'{platform.system()}/{platform.machine()}')")
PTVER=$("$PY" -m pytest --version 2>/dev/null | head -1 | awk '{print $2}')
PDVER=$("$PY" -c "import pandas; print(pandas.__version__)")
NPVER=$("$PY" -c "import numpy; print(numpy.__version__)")
FAVER=$("$PY" -c "import fastapi; print(fastapi.__version__)")

# ---------------------------------------------------------------- [6]
echo "[6/6] writing $REPORT"
cat > "$REPORT" <<EOF
# Test Report - v1.5.2 final closure (auto-generated by scripts/run_full_tests.sh)

> Every number below is EXTRACTED from the real pytest output and
> consistency-checked (collected == passed+failed+skipped+xfail+xpass
> +errors). Do not edit by hand - re-run the script. An unparseable
> summary or a miscounting run is certified INCONSISTENT, never PASSED.

| Item | Value |
| --- | --- |
| Verdict | $VERDICT |
| tested_source_commit | $GITSHA |
| branch | $BRANCH |
| work_tree_before_test | $TREE_STATE |
| Generated | $DATE |
| Python | $PYVER |
| platform | $PLATFORM |
| pytest | $PTVER |
| pandas / numpy | $PDVER / $NPVER |
| fastapi | $FAVER |
| requirements.txt sha256 | $REQ_HASH |
| Collected | $COLLECTED |
| Passed | $PASSED |
| Failed | $FAILED |
| Skipped | $SKIPPED |
| xfailed | $XFAILED |
| xpassed | $XPASSED |
| Errors | $ERRORS |
| pytest exit code | $RC |
| raw log | $PYTEST_LOG (sha256 $LOG_SHA) |
| skips policy | skipped=$SKIPPED (every skip must be accounted below - never hidden inside passed) |
| xpass policy | xpassed=$XPASSED (an unexpected XPASS FAILS the release gate) |

## Network statement (accurate, no overclaiming)

The SETUP phase installs the dependencies from PyPI over the network.
The TEST phase is a local run: the engine's default source is the
offline simulator and the tests make no network calls. This run is NOT
claimed to be network-isolated.

## pytest summary line (raw)

\`\`\`
$SUMMARY
\`\`\`

## Scope

- \`backend/tests/test_engine_suite.py\` - engine/agent behaviour
- \`backend/tests/test_adversarial_v15.py\` - v1.5 adversarial suite
- \`backend/tests/test_review_compliance.py\` - review compliance checks
- \`backend/tests/test_api_surface_merge.py\` - REST surface (TestClient)
- \`backend/tests/test_v151_spec.py\` - v1.5.1 spec acceptance T29-T58
- \`backend/tests/test_v151_hardening.py\` - v1.5.1 hardening order
- \`backend/tests/test_v152_remediation.py\` - v1.5.2 remediation P0-01..P0-05
- \`backend/tests/test_v152_closure.py\` - v1.5.2 FINAL CLOSURE T110-T163
  (transactional cycle T110-T115, calendar entry gate T120-T125,
  restore hardening T130-T136, smoke/evidence tools T140-T146,
  git/report integrity T150-T156, semantics identity T160-T163)
- \`backend/tests/test_v152_integrity_closure.py\` - Final Integrity
  Closure FIC-01..FIC-14 (watermark ordering, evt:v2 identity,
  calendar fail-closed, transaction participants, commit boundary,
  DQ validation, smoke corruption detection, fingerprints, migration)
- \`backend/tests/test_v152_rc_batch.py\` - v1.5.2-RC-02 batch (gates
  RC01-RC13 + RC16: mark barrier state-mutation tests, eligibility
  contract, attempt-vs-committed metadata, session policy + deferred
  orders TTL, explicit execution mode, bus guard, instrument gate)
EOF

echo "report written: $REPORT (verdict: $VERDICT)"
if [ "$RC" -ne 0 ]; then
    exit $RC
fi
# T150-T156 note: an INCONSISTENT verdict must fail the script too
echo "$VERDICT" | grep -q "^PASSED" || exit 5
exit 0
