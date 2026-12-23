#!/usr/bin/env python3
"""v1.5.2 (spec P0-12): the TESTABLE production logic behind
run_full_tests.sh - the git dirty/untracked detection and the pytest
summary verification live HERE, in Python, so the T150-T156 tests drive
the same code the runner executes (no bash/pytest drift).

CLI:
    report_lib.py tree-state                    -> KEY=VALUE lines
    report_lib.py verify-counts COLLECTED PASSED FAILED SKIPPED XFAILED XPASSED ERRORS SUMMARY_TEXT
                                                -> verdict line / exit code
"""
import json
import re
import subprocess
import sys

# pytest summary tokens, e.g. "218 passed, 1 warning in 180.1s"
_NUM_TOKENS = {n: re.compile(rf"(\d+)\s+{n}\b")
               for n in ("passed", "failed", "skipped", "xfailed",
                         "xpassed", "errors", "warnings")}
_COLLECT_RE = re.compile(r"(\d+)\s+tests? collected")


def tree_state(root="."):
    """ONE reliable source: git status --porcelain -uall, categorised.
    The capture is labelled work_tree_before_test: the runner calls this
    BEFORE it generates its own report, so the artifact never counts
    itself as a tested source change (spec 6.2)."""
    try:
        out = subprocess.check_output(
            ["git", "-C", root, "status", "--porcelain",
             "--untracked-files=all"], text=True)
        lines = [l for l in out.splitlines() if l.strip()]
    except Exception:
        return {"state": "not_a_git_checkout", "total": 0}
    staged = sum(1 for l in lines if l and l[0] not in (" ", "?"))
    modified = sum(1 for l in lines if l.startswith(" M"))
    deleted = sum(1 for l in lines if l.startswith(" D"))
    untracked = sum(1 for l in lines if l.startswith("??"))
    total = len(lines)
    state = "dirty" if total else "clean"
    return {"state": state, "staged": staged, "modified": modified,
            "deleted": deleted, "untracked": untracked, "total": total,
            "captured_as": "work_tree_before_test"}


def parse_summary(summary_text):
    """Extract the pytest counters. Returns None when the line is
    unparseable (T155) - the caller must NEVER turn None into a pass."""
    if not summary_text:
        return None
    nums = {}
    for name, rx in _NUM_TOKENS.items():
        m = rx.search(summary_text)
        nums[name] = int(m.group(1)) if m else 0
    if "passed" not in summary_text:
        return None          # no 'passed' token at all -> not a summary
    return nums


def verify_counts(collected, summary_text):
    """spec 6.4: collected == passed+failed+skipped+xfail+xpass+errors
    must HOLD, else the numbers are inconsistent and the report may not
    certify success. Returns (verdict, detail)."""
    nums = parse_summary(summary_text)
    if nums is None:
        return "INCONSISTENT", f"unparseable pytest summary: {summary_text!r}"
    accounted = (nums["passed"] + nums["failed"] + nums["skipped"]
                 + nums["xfailed"] + nums["xpassed"] + nums["errors"])
    try:
        collected = int(collected)
    except (TypeError, ValueError):
        return "INCONSISTENT", f"collected value unparseable: {collected!r}"
    if accounted != collected:
        return "INCONSISTENT", (
            f"collected={collected} but accounted={accounted} "
            f"(passed={nums['passed']} failed={nums['failed']} "
            f"skipped={nums['skipped']} xfail={nums['xfailed']} "
            f"xpass={nums['xpassed']} errors={nums['errors']})")
    return "OK", f"collected={collected} accounted={accounted}"


def _cli():
    if len(sys.argv) >= 2 and sys.argv[1] == "tree-state":
        print(json.dumps(tree_state()))
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "verify-counts":
        verdict, detail = verify_counts(sys.argv[2], sys.argv[3])
        print(f"{verdict}: {detail}")
        return 0 if verdict == "OK" else 5
    print("usage: report_lib.py tree-state | verify-counts COLLECTED SUMMARY",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
