#!/usr/bin/env python3
"""RC-03 Mutation Test harness (spec TIL-v1.5.2-RC03-EE-01 section 13).

Plants each of the 10 mandated defects ONE AT A TIME, runs the test that
must catch it, RESTORES the original file and verifies the tree is clean
(SHA-256 before == after). Every mutation result is recorded with
caught=true/false, the test name, the file and the planted change.

Outputs JSON + Markdown artifacts under docs/evidence/.
"""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND = os.path.join(ROOT, "backend")

# Each mutation: (id, file, description, [(old, new)], [catching tests])
MUTATIONS = [
    ("M-RC03-01",
     "backend/engine/agents/agent_19_execution.py",
     "remove the price_execution_eligible check from the execution gate",
     [("        if contract.get(\"price_execution_eligible\") is not True:",
       "        if False and contract.get(\"price_execution_eligible\") "
       "is not True:")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T01_stale_candle_with_"
      "pending_entry_no_fill",
      "backend/tests/test_v152_rc03.py::test_RC03_T02_stale_candle_with_"
      "pending_close_order_held"]),
    ("M-RC03-02",
     "backend/engine/agents/agent_19_execution.py",
     "allow the fill/stop flow to continue past the gate refusal "
     "(stop evaluation on a stale bar)",
     [("            if \"filled\" not in result:\n"
       "                result[\"filled\"] = False\n"
       "            return result\n"
       "        self.stop_unavailable = False",
       "            if \"filled\" not in result:\n"
       "                result[\"filled\"] = False\n"
       "            contract = {\"entry_eligible\": True}  # MUTATION\n"
       "        self.stop_unavailable = False")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T03_stale_candle_"
      "cannot_trigger_stop"]),
    ("M-RC03-03",
     "backend/engine/engine.py",
     "convert MISSING finality into final for every mode (not just "
     "declared replay)",
     [("            elif self.config.execution_mode == \"replay\":\n"
       "                # DECLARED replay: the historical source and its",
       "            elif True:  # MUTATION\n"
       "                # DECLARED replay: the historical source and its")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T05_missing_finality_"
      "is_unknown_and_refused"]),
    ("M-RC03-04",
     "backend/engine/agents/agent_01_orchestrator.py",
     "fill BEFORE the DQ verdict: the orchestrator injects a permissive "
     "fake contract instead of refusing",
     [("            if not isinstance(ctx.get(\"data_quality_contract\"), dict):\n"
       "                fill_out = {\"agent\": \"execution\", \"phase\": \"fill\",\n"
       "                            \"status\": \"refused\", \"filled\": False,\n"
       "                            \"execution_refused\": True,\n"
       "                            \"refusal_code\": \"execution_contract_missing\",\n"
       "                            \"reason\": \"orchestrator gate: no DQ eligibility \"\n"
       "                                      \"contract in the context - the fill \"\n"
       "                                      \"phase was NOT called (RC03-P0-01 3.6)\"}\n"
       "                ex_errored = False\n"
       "            else:\n"
       "                fill_out, ex_errored = _run_fill_phase(agents[\"execution\"], ctx)",
       "            if not isinstance(ctx.get(\"data_quality_contract\"), dict):\n"
       "                ctx[\"data_quality_contract\"] = {\n"
       "                    \"price_execution_eligible\": True,\n"
       "                    \"entry_eligible\": True}  # MUTATION (fill before DQ)\n"
       "            fill_out, ex_errored = _run_fill_phase(agents[\"execution\"], ctx)\n"
       "            if False:\n"
       "                ex_errored = False\n"
       "            else:\n"
       "                pass")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T19b_missing_contract_"
      "is_a_loud_refusal"]),
    ("M-RC03-05",
     "backend/engine/agents/agent_19_execution.py",
     "reactivate a pending entry despite entry_eligible=false",
     [("            if not self._is_risk_reducing(order, sym, pf) and \\\n"
       "                    contract.get(\"entry_eligible\") is not True:",
       "            if False and not self._is_risk_reducing(order, sym, pf) "
       "and \\\n"
       "                    contract.get(\"entry_eligible\") is not True:")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T13_pending_entry_with_"
      "entry_eligible_false_is_revoked"]),
    ("M-RC03-06",
     "backend/engine/agents/agent_19_execution.py",
     "skip the session re-check at FILL for non-deferred orders",
     [("        elif order:\n"
       "            # RC03-P0-02 (spec 4.3): SESSION RE-CHECK AT FILL for EVERY\n"
       "            # order - including orders queued in an open session. If the\n"
       "            # market moved to a closed/unassessable state between queue\n"
       "            # and fill, the order does NOT fill as if the session were\n"
       "            # still open.\n"
       "            if self._session_closed_now(ctx, mode):",
       "        elif order:\n"
       "            if False:  # MUTATION")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T14_pending_entry_into_"
      "closed_session_refused_at_fill"]),
    ("M-RC03-07",
     "backend/engine/agents/agent_19_execution.py",
     "execute a deferred close during a closed session (stale price) "
     "instead of holding it",
     [("            elif self._session_closed_now(ctx, mode):\n"
       "                self.pending[sym] = order        # keep waiting",
       "            elif False:  # MUTATION\n"
       "                self.pending[sym] = order        # keep waiting")],
     ["backend/tests/test_v152_rc_batch.py::test_rc10_deferred_order_is_"
      "held_then_fills_at_the_fresh_open"]),
    ("M-RC03-08",
     "backend/engine/agents/agent_19_execution.py",
     "drop an expired deferred order WITHOUT the expiry record/alert",
     [("                if seen > max_sessions:\n"
       "                    result.update(self._expire_deferred(\n"
       "                        order,\n"
       "                        \"deferred order expired (session policy): "
       "it missed \"",
       "                if seen > max_sessions:\n"
       "                    order = None  # MUTATION (silent drop)\n"
       "                    result.update({\"filled\": False})\n"
       "                    _ = self._expire_deferred\n"
       "                    if False:\n"
       "                        result.update(self._expire_deferred(\n"
       "                            order,\n"
       "                            \"deferred order expired (session policy): "
       "it missed \"")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T18_session_policy_"
      "expiry_with_alert_and_no_fill"]),
    ("M-RC03-09",
     "backend/engine/agents/agent_19_execution.py",
     "default execution_mode to replay when missing from the context",
     [("        mode = ctx.get(\"execution_mode\")\n"
       "        if mode is None:\n"
       "            return None, self._record_refusal(",
       "        mode = ctx.get(\"execution_mode\", \"replay\")  # MUTATION\n"
       "        if mode is None:\n"
       "            return None, self._record_refusal(")],
     ["backend/tests/test_v152_rc03.py::test_RC03_T19_missing_execution_"
      "mode_fills_are_refused"]),
    ("M-RC03-10",
     "backend/tests/test_v152_rc03.py",
     "reintroduce a vacuous `or True` assertion (quality lint)",
     [("    _stale_cycle(e)\n"
       "    after = _fin_state(e)\n"
       "    _assert_no_fin_change(before, after)",
       "    _stale_cycle(e)\n"
       "    after = _fin_state(e)\n"
       "    _assert_no_fin_change(before, after)"),
      ("        assert after[k] == before[k], f\"financial state changed: {k}\"",
       "        assert after[k] == before[k] or True, "
       "f\"financial state changed: {k}\"  # MUTATION")],
     ["backend/tests/test_v152_rc03.py::test_RC03_no_vacuous_assertions"]),
]


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _plant(path, pairs):
    src = open(path).read()
    for old, new in pairs:
        if old not in src:
            raise RuntimeError(f"plant anchor not found in {path}:\n{old}")
        src = src.replace(old, new, 1)
    open(path, "w").write(src)


def _run_tests(tests):
    cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", "-x"] + tests
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                       timeout=600)
    return p.returncode, (p.stdout or "")[-400:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default=os.path.join(ROOT, "docs",
                                                     "evidence"))
    args = ap.parse_args()
    outdir = os.path.abspath(args.outdir)
    os.makedirs(outdir, exist_ok=True)
    run_id = ("MUT-RC03-"
              + datetime.datetime.now(datetime.timezone.utc)
              .strftime("%Y%m%d-%H%M%S"))
    records = []
    for mid, rel, desc, pairs, tests in MUTATIONS:
        path = os.path.join(ROOT, rel)
        sha_before = _sha256(path)
        shutil.copyfile(path, path + ".mutation-bak")
        caught, notes, failed_test = False, "", None
        try:
            _plant(path, pairs)
            rc, out = _run_tests(tests)
            caught = rc != 0
            notes = out.replace("\n", " ")[:300]
        except Exception as exc:
            notes = f"plant/run error: {exc}"
        finally:
            shutil.move(path + ".mutation-bak", path)
        sha_after = _sha256(path)
        clean = sha_before == sha_after
        records.append({"id": mid, "file": rel, "change": desc,
                        "caught": bool(caught), "tree_restored": clean,
                        "sha_before": sha_before[:16],
                        "sha_after": sha_after[:16],
                        "tests": tests, "notes": notes})
        print(f"{mid}: caught={caught} restored={clean}")
    all_caught = all(r["caught"] and r["tree_restored"] for r in records)
    result = {"run_id": run_id,
              "generated_at": datetime.datetime.now(
                  datetime.timezone.utc).isoformat(),
              "spec": "TIL-v1.5.2-RC03-EE-01 section 13",
              "total": len(records),
              "caught": sum(1 for r in records if r["caught"]),
              "tree_clean": all(r["tree_restored"] for r in records),
              "pass": all_caught,
              "mutations": records}
    with open(os.path.join(outdir, f"{run_id}.json"), "w") as f:
        json.dump(result, f, indent=2)
    with open(os.path.join(outdir, f"{run_id}.md"), "w") as f:
        f.write(f"# RC-03 Mutation Log - {run_id}\n\n")
        score = f"{result['caught']}/{result['total']}"
        f.write(f"- result: **{score}** caught, tree clean: "
                f"{result['tree_clean']}\n\n")
        f.write("| id | change | caught | tree restored |\n|---|---|---|---|\n")
        for r in records:
            f.write(f"| {r['id']} | {r['change']} | "
                    f"{'caught' if r['caught'] else 'SURVIVED'} | "
                    f"{r['tree_restored']} |\n")
    print(json.dumps({"run_id": run_id, "pass": all_caught,
                      "caught": result["caught"],
                      "total": result["total"]}, indent=2))
    sys.exit(0 if all_caught else 1)


if __name__ == "__main__":
    main()
