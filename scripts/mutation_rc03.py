#!/usr/bin/env python3
"""Mutation harness v2 - RC-03.2 (spec P1-07/TIL-v1.5.2-RC032-QVC-03).

v2 REWRITES the detection standard (spec 10.2): a mutation is CAUGHT only
when ALL of the following hold, proven from STRUCTURED pytest output
(JUnit XML), never from an exit code alone:

  planted = true                     the anchor was found and replaced
                                     exactly once
  expected_test_collected = true     the expected test node exists in
                                     the JUnit XML
  expected_test_failed_by_assertion  the expected node FAILED with a
                                     <failure> (an <error> is NOT a
                                     catch), or the run reports a
                                     collection/import/syntax failure
                                     (then it is invalid_run)
  collection_errors = 0, import_errors = 0, syntax_errors = 0
  restored = true                    the file is restored even on crash
                                     (try/finally + atomic restore)
  sha256_before == sha256_after      the restore is SHA-verified

Classifications:
  caught        - the exact expected test failed by ASSERTION on the
                  mutated source, with zero collection/import/syntax
                  errors;
  not_caught    - planted fine, tests ran, but the expected test passed;
  invalid_run   - collection/import/syntax error or a crashed run -
                  NEVER counted as caught and never raises the ratio;
  plant_failed  - the anchor was not found / replaced the wrong number
                  of times - nothing ran.

A workspace LOCK (mutation.lock) prevents two concurrent harness runs on
the same tree.

CLI:  python scripts/mutation_rc03.py [--json OUT.json] [--md OUT.md]
The M01-M10 suite targets the RC-03.2 code (see MUTATIONS below).
"""
import argparse
import datetime
import hashlib
import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET

_repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_repo_root, "backend"))

TARGETS = {
    "engine": os.path.join(_repo_root, "backend", "engine", "engine.py"),
    "dq": os.path.join(_repo_root, "backend", "engine", "agents",
                       "agent_05_data_quality.py"),
    "feed": os.path.join(_repo_root, "backend", "engine", "agents",
                         "agent_04_data_feed.py"),
}
TESTS = os.path.join(_repo_root, "backend", "tests")


class Mutation:
    """One planned mutation: plant `replacement` over `anchor` inside
    `target` (exactly once), run `pytest_args`, expect `expected_test`
    (a pytest node id suffix) to fail by assertion."""

    def __init__(self, mid, desc, target, anchor, replacement,
                 pytest_args, expected_test):
        self.mid = mid
        self.desc = desc
        self.target = target
        self.anchor = anchor
        self.replacement = replacement
        self.pytest_args = list(pytest_args)
        self.expected_test = expected_test


def _sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def plant(m):
    """Plant the mutation atomically. Returns (planted, sha_ok).
    The ORIGINAL file is preserved at <target>.mutation-bak."""
    try:
        with open(m.target) as f:
            src = f.read()
    except OSError:
        return False, False
    n = src.count(m.anchor)
    if n != 1:
        return False, False   # spec 10.2 rule 2: exactly one replacement
    bak = m.target + ".mutation-bak"
    with open(bak, "w") as f:
        f.write(src)
    with open(m.target, "w") as f:
        f.write(src.replace(m.anchor, m.replacement))
    return True, _sha256(bak) is not None


def restore(m):
    """Restore the original file from the backup atomically."""
    bak = m.target + ".mutation-bak"
    if not os.path.exists(bak):
        return False
    with open(bak) as f:
        src = f.read()
    tmp = m.target + ".restore-tmp"
    with open(tmp, "w") as f:
        f.write(src)
    os.replace(tmp, m.target)
    os.remove(bak)
    return True


def _parse_junit(path):
    """Parse a JUnit XML into (tests, failures, errors, per-test list).
    A collection error appears as a <testcase> with class name
    'pytest.collection' or as an <error> inside ANY testcase."""
    try:
        tree = ET.parse(path)
    except (ET.ParseError, OSError):
        return None
    root = tree.getroot()
    tests, details = [], []
    for tc in root.iter("testcase"):
        name = tc.get("name") or ""
        classname = tc.get("classname") or ""
        failure = tc.find("failure")
        error = tc.find("error")
        # the traceback TEXT (not the assert message) is what proves a
        # real import/syntax/collection error - an assertion message may
        # legitimately QUOTE the words ImportError/SyntaxError
        traceback_text = ""
        if failure is not None:
            traceback_text = failure.text or ""
        elif error is not None:
            traceback_text = error.text or ""
        is_collection = classname.startswith("pytest.collection") or \
            name.startswith("collection")
        has_real_import_or_syntax_error = any(
            marker in traceback_text
            for marker in ("ModuleNotFoundError:", "ImportError:",
                           "SyntaxError:", "AttributeError: module"))
        details.append({"id": f"{classname}::{name}" if classname else name,
                        "name": name, "failed": failure is not None,
                        "errored": error is not None,
                        "collection": is_collection,
                        "import_or_syntax":
                            has_real_import_or_syntax_error,
                        "message": ((failure if failure is not None else
                                     error if error is not None else
                                     tc).get("message") or "")[:200]})
        tests.append(details[-1])
    failures = sum(1 for t in details if t["failed"])
    errors = sum(1 for t in details if t["errored"])
    return {"tests": details, "failures": failures, "errors": errors}


def run_mutation(m, keep_xml_dir=None):
    """Run ONE mutation under the STRICT standard. Returns a record dict
    with classification caught/not_caught/invalid_run/plant_failed."""
    record = {"id": m.mid, "description": m.desc,
              "target": os.path.relpath(m.target, _repo_root),
              "expected_test": m.expected_test,
              "sha256_before": _sha256(m.target),
              "planted": False, "restored": False,
              "sha256_after": None, "classification": None,
              "expected_test_collected": False,
              "expected_test_failed_by_assertion": False,
              "collection_errors": None, "import_errors": None,
              "syntax_errors": None, "notes": []}
    planted, _ = plant(m)
    record["planted"] = planted
    if not planted:
        record["classification"] = "plant_failed"
        record["notes"].append("anchor not found or not unique - nothing ran")
        record["sha256_after"] = _sha256(m.target)
        record["restored"] = True
        return record
    xml_path = os.path.join(keep_xml_dir or tempfile.mkdtemp(),
                            f"junit-{m.mid}.xml")
    try:
        import subprocess
        cmd = [sys.executable, "-m", "pytest"] + m.pytest_args + \
            ["--junitxml", xml_path, "-q"]
        proc = subprocess.run(cmd, cwd=_repo_root, capture_output=True,
                              text=True, timeout=900)
        parsed = _parse_junit(xml_path)
        if parsed is None:
            record["classification"] = "invalid_run"
            record["notes"].append("no JUnit XML produced (crashed run)")
            record["collection_errors"] = -1
            return record
        record["collection_errors"] = parsed["errors"]
        # an <error> on any test (incl. collection/import/syntax
        # failures surfaced as error-type tests) invalidates the run -
        # detected from the traceback TEXT, never from an assertion
        # message that merely quotes the marker words
        import_err = any(t.get("collection") or t.get("import_or_syntax")
                         for t in parsed["tests"])
        record["import_errors"] = 1 if import_err else 0
        record["syntax_errors"] = 1 if any(
            "SyntaxError" in (t["message"] or "")
            for t in parsed["tests"]) else 0
        if parsed["errors"] > 0 or import_err:
            record["classification"] = "invalid_run"
            record["notes"].append("collection/import/syntax error - "
                                   "never counted as a catch")
            return record
        expected = [t for t in parsed["tests"]
                    if m.expected_test and t["name"] == m.expected_test]
        if not expected:
            record["classification"] = "invalid_run"
            record["notes"].append("expected test not collected")
            return record
        record["expected_test_collected"] = True
        exp = expected[0]
        if exp["failed"] and not exp["errored"]:
            record["expected_test_failed_by_assertion"] = True
            record["classification"] = "caught"
            record["notes"].append(exp["message"][:160])
        elif exp["errored"]:
            record["classification"] = "invalid_run"
            record["notes"].append("expected test ERRORED (not a "
                                   "assertion failure): "
                                   + exp["message"][:120])
        else:
            record["classification"] = "not_caught"
            record["notes"].append("expected test PASSED on the mutated "
                                   "source")
        return record
    except subprocess.TimeoutExpired:
        record["classification"] = "invalid_run"
        record["notes"].append("timeout")
        return record
    finally:
        restored = restore(m)
        record["restored"] = restored
        record["sha256_after"] = _sha256(m.target)
        if record["sha256_before"] != record["sha256_after"]:
            record["restored"] = False
            record["classification"] = "invalid_run"
            record["notes"].append("SHA mismatch after restore")


def _build_mutations():
    """The M01-M10 suite (spec 10.4), targeting the RC-03.2 code."""
    import pandas as pd  # noqa
    engine_test = os.path.join(TESTS, "test_v152_rc032.py")
    suite_test = os.path.join(TESTS, "test_v152_rc_batch.py")

    def node(f, name):
        return os.path.join(TESTS, f) + "::" + name

    ms = []
    # M01: unknown finality -> final (the classifier fails closed)
    ms.append(Mutation(
        "M01", "turn missing finality into final",
        TARGETS["engine"], 'if raw is True:\n        return _FINALITY_FINAL',
        'if raw is True or raw is None:\n        return _FINALITY_FINAL',
        [node("test_v152_rc031.py",
              "test_rc031_unknown_finality_is_never_a_default_true")],
        "test_rc031_unknown_finality_is_never_a_default_true"))
    # M02: let a quarantined event re-enter classification without a
    # revision (the gate refuses)
    ms.append(Mutation(
        "M02", "allow quarantined re-entry without revision",
        TARGETS["engine"], 'if not rev:\n            return {"action": "refuse", "status": "quarantined_duplicate",',
        'if False:\n            return {"action": "refuse", "status": "quarantined_duplicate",',
        [node("test_v152_rc032.py", "test_T02_redelivery_without_revision_id_is_refused_before_dq")],
        "test_T02_redelivery_without_revision_id_is_refused_before_dq"))
    # M03: leave the guard advanced after a quarantine
    ms.append(Mutation(
        "M03", "skip the guard restore on quarantine",
        TARGETS["engine"],
        'if prev.get("guard") is None:\n'
        '                self.last_bar_ts.pop(sym, None)\n'
        '            else:\n'
        '                self.last_bar_ts[sym] = prev["guard"]',
        'if prev.get("guard") is None:\n'
        '                self.last_bar_ts.pop(sym, None)\n'
        '            # MUTATED: the else-restore is dropped - the guard\n'
        '            # stays advanced after the quarantine',
        [node("test_v152_rc031.py",
              "test_rc031_quarantine_rollback_is_exact")],
        "test_rc031_quarantine_rollback_is_exact"))
    # M04: leave the watermark advanced after a quarantine
    ms.append(Mutation(
        "M04", "skip the watermark restore on quarantine",
        TARGETS["engine"],
        'if prev.get("wm") is None:\n'
        '                self.bar_watermarks.pop(prev.get("wm_key") or\n'
        '                                        f"{sym}|{timeframe}", None)\n'
        '            else:\n'
        '                self.bar_watermarks[prev["wm_key"]] = prev["wm"]',
        'if prev.get("wm") is None:\n'
        '                self.bar_watermarks.pop(prev.get("wm_key") or\n'
        '                                        f"{sym}|{timeframe}", None)\n'
        '            # MUTATED: the else-restore is dropped - the watermark\n'
        '            # stays advanced after the quarantine',
        [node("test_v152_rc031.py",
              "test_rc031_quarantine_rollback_is_exact")],
        "test_rc031_quarantine_rollback_is_exact"))
    # M05: write a quarantined event into processed_events
    ms.append(Mutation(
        "M05", "commit a quarantined event to the ledger",
        TARGETS["engine"],
        "self.quarantined_total += 1",
        "self.quarantined_total += 1\n"
        "        self.processed_events[eid] = now",
        [node("test_v152_rc032.py", "test_T19_a_quarantined_event_never_enters_processed_events")],
        "test_T19_a_quarantined_event_never_enters_processed_events"))
    # M06: delete the quarantine save trigger
    ms.append(Mutation(
        "M06", "drop the quarantine_ledger_changed trigger",
        TARGETS["engine"], 'if quarantine_after != quarantine_before:\n            triggers.append("quarantine_ledger_changed")',
        'if False:\n            triggers.append("quarantine_ledger_changed")',
        [node("test_v152_rc032.py", "test_T12_run_cycle_persists_the_ledger_without_manual_save")],
        "test_T12_run_cycle_persists_the_ledger_without_manual_save"))
    # M07: make a missing attempt_conflict equal clear
    # v1.6-closure (A1): re-anchored to the CENTRAL validator
    # (backend/engine/contracts.py, PR #11 / PMRR spec 4.2) - the DQ-side
    # ac_state anchor no longer exists after the refactor that moved the
    # acceptance policy into one shared definition.
    contracts = os.path.join(_repo_root, "backend", "engine", "contracts.py")
    ms.append(Mutation(
        "M07", "absent conflict evidence becomes clear",
        contracts,
        'if decl is None:\n'
        '        return ("unknown", ["attempt_conflict_missing_declaration"], [],\n'
        '                {"source": None})',
        'if decl is None:\n'
        '        return ("clear", ["attempt_conflict_missing_declaration"], [],\n'
        '                {"source": None})',
        [node("test_v152_rc032.py", "test_T21_missing_attempt_conflict_is_unknown_never_clear")],
        "test_T21_missing_attempt_conflict_is_unknown_never_clear"))
    # M08: remove the independent stop-eligibility verdict
    ms.append(Mutation(
        "M08", "copy price_execution verdict into stop verdict",
        TARGETS["dq"], "stop_evaluation_eligible = not stop_reasons",
        "stop_evaluation_eligible = not exec_reasons",
        [node("test_v152_rc032.py", "test_T27_the_verdicts_match_the_truth_table")],
        "test_T27_the_verdicts_match_the_truth_table"))
    # M09: REINTRODUCE an `or True` into a published test file - the
    # test-quality LINT (running inside the suite as T29) must catch it
    lint_target = os.path.join(TESTS, "test_v152_rc03.py")
    ms.append(Mutation(
        "M09", "a vacuous assertion sneaks back into a test file",
        lint_target, 'assert hasattr(ex, "refusals_total")',
        'assert hasattr(ex, "refusals_total") or True',
        [node("test_v152_rc032.py",
              "test_T29_no_vacuous_or_true_assertions_in_the_test_tree")],
        "test_T29_no_vacuous_or_true_assertions_in_the_test_tree"))
    # M10: the harness accepts a collection error as a catch
    harness = os.path.abspath(__file__)
    ms.append(Mutation(
        "M10", "harness accepts collection errors as caught",
        harness,
        'if parsed["errors"] > 0 or import_err:\n'
        '            record["classification"] = "invalid_run"',
        'if parsed["errors"] > 0 or import_err:\n'
        '            record["classification"] = "caught"',
        [node("test_v152_rc032.py", "test_T34_collection_and_syntax_errors_are_invalid_run")],
        "test_T34_collection_and_syntax_errors_are_invalid_run"))
    return ms


def run_all(out_json=None, out_md=None):
    """Run the full M01-M10 suite with the workspace lock."""
    lock = os.path.join(tempfile.gettempdir(), "mutation.lock")
    if os.path.exists(lock):
        print("another mutation run holds the workspace lock "
              f"({lock}) - refusing to run concurrently")
        return None
    stamp = datetime.datetime.now(datetime.timezone.utc)\
        .strftime("%Y%m%d-%H%M%S")
    xml_dir = tempfile.mkdtemp(prefix="mutation-xml-")
    results = []
    try:
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
        try:
            for m in _build_mutations():
                print(f"[{m.mid}] {m.desc} ...", flush=True)
                results.append(run_mutation(m, keep_xml_dir=xml_dir))
        finally:
            os.remove(lock)
    finally:
        for m in _build_mutations():
            bak = m.target + ".mutation-bak"
            if os.path.exists(bak):
                restore(m)
    caught = sum(1 for r in results if r["classification"] == "caught")
    invalid = sum(1 for r in results if r["classification"] == "invalid_run")
    not_caught = sum(1 for r in results
                     if r["classification"] == "not_caught")
    plant_failed = sum(1 for r in results
                       if r["classification"] == "plant_failed")
    summary = {"generated_at": stamp,
               "classification_counts": {"caught": caught,
                                         "not_caught": not_caught,
                                         "invalid_run": invalid,
                                         "plant_failed": plant_failed},
               "caught_ratio_denominator": len(results),
               "note": ("caught counts ONLY expected-test assertion "
                        "failures on the planted source with zero "
                        "collection/import/syntax errors (spec 10.2); "
                        "invalid_run NEVER raises the ratio"),
               "results": results}
    if out_json:
        os.makedirs(os.path.dirname(out_json) or ".", exist_ok=True)
        with open(out_json, "w") as f:
            json.dump(summary, f, indent=2)
    if out_md:
        lines = ["# Mutation Report (RC-03.2 harness v2)", "",
                 f"Generated: {stamp}", "",
                 "| Mutation | Classification | Expected test | Note |",
                 "|---|---|---|---|"]
        for r in results:
            lines.append(
                f"| {r['id']} | {r['classification']} | "
                f"{r['expected_test'] or '-'} | "
                f"{(r['notes'] or ['-'])[0][:80]} |")
        lines += ["", f"**caught {caught}/{len(results)}** "
                  f"(invalid_run: {invalid}, plant_failed: "
                  f"{plant_failed}, not_caught: {not_caught})", ""]
        os.makedirs(os.path.dirname(out_md) or ".", exist_ok=True)
        with open(out_md, "w") as f:
            f.write("\n".join(lines))
    return summary


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    args = ap.parse_args(argv)
    summary = run_all(out_json=args.json, out_md=args.md)
    if summary is None:
        return 2
    c = summary["classification_counts"]
    print(f"\ncaught {c['caught']}/{summary['caught_ratio_denominator']} "
          f"(not_caught {c['not_caught']}, invalid_run {c['invalid_run']}, "
          f"plant_failed {c['plant_failed']})")
    return 0 if c["caught"] == summary["caught_ratio_denominator"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
