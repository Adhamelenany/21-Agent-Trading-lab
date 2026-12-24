#!/usr/bin/env python3
"""v1.5.2-RC-02 mutation testing (spec TIL-v1.5.2-RC-02 section 12.3).

Applies 8 DELIBERATE defects, one at a time, to the working tree, runs
the corresponding test, and requires the test to FAIL (catch the
mutation). The file is restored after every mutation - the working tree
is never left mutated, and the log records mutation -> catching test.

Run (from repo root):  python scripts/mutation_check.py
Exit code 0 = every mutation was caught.
"""
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# (mutation_id, description, file, old_snippet, new_snippet, pytest_target)
MUTATIONS = [
    ("M1",
     "Move mark-to-market back BEFORE event classification (the P0-01 "
     "defect: rejected candles move the portfolio)",
     "backend/engine/engine.py",
     "        mark_prices = {}\n        for s, ctx in ctxs.items():\n            contract = ctx.get(\"data_quality_contract\") or {}",
     "        pf.mark_to_market({s: float(df[\"close\"].iloc[-1])\n                           for s, df in bars_by_sym.items() if len(df)})\n        mark_prices = {}\n        for s, ctx in ctxs.items():\n            contract = ctx.get(\"data_quality_contract\") or {}",
     "backend/tests/test_v152_rc_batch.py::test_rc01_late_candle_with_extreme_price_changes_no_financial_state"),
    ("M2",
     "Let a LATE event be treated as NEW (late candles re-enter the "
     "trading path)",
     "backend/engine/engine.py",
     "            if wm is not None and ts < wm:",
     "            if False and wm is not None and ts < wm:",
     "backend/tests/test_v152_rc_batch.py::test_rc01_late_candle_with_extreme_price_changes_no_financial_state"),
    ("M3",
     "Ignore feed finality (provisional candles are processed)",
     "backend/engine/engine.py",
     "            if not ok or feed_meta.get(\"is_final\") is False:",
     "            if not ok:",
     "backend/tests/test_v152_rc_batch.py::test_rc03_provisional_candle_is_refused"),
    ("M4",
     "Allow non-finite OHLC (NaN/Inf prices reach the portfolio)",
     "backend/engine/engine.py",
     "            if _pd.isna(v) or not math.isfinite(f):\n                return False, f\"non_finite_{k}\"",
     "            if False:\n                return False, f\"non_finite_{k}\"",
     "backend/tests/test_v152_rc_batch.py::test_rc03_nan_price_is_refused"),
    ("M5",
     "Skip the session-closed entry gate (entries in closed markets)",
     "backend/engine/agents/agent_17_risk.py",
     "        if mode in (\"live\", \"paper\"):\n            if isinstance(session_state, str) and session_state.startswith(\"closed\"):",
     "        if False:\n            if isinstance(session_state, str) and session_state.startswith(\"closed\"):",
     "backend/tests/test_v152_rc_batch.py::test_rc08_closed_session_blocks_open"),
    ("M6",
     "Hard-code execution_mode='live' in the engine cycle (a simulation "
     "described as live)",
     "backend/engine/engine.py",
     "                         \"execution_mode\": self.config.execution_mode,",
     "                         \"execution_mode\": \"live\",",
     "backend/tests/test_v152_rc_batch.py::test_rc11_engine_contexts_carry_the_config_mode"),
    ("M7",
     "Leak ATTEMPT feed metadata into the COMMITTED metadata on abort",
     "backend/engine/engine.py",
     "        self.last_committed_feed_meta = copy.deepcopy(\n            snap[\"last_committed_feed_meta\"])",
     "        self.last_committed_feed_meta = copy.deepcopy(\n            snap[\"last_committed_feed_meta\"])\n        self.last_committed_feed_meta.update(\n            {s: dict(v.get(\"meta\") or {})\n             for s, v in self.last_attempt_feed_meta.items()})",
     "backend/tests/test_v152_rc_batch.py::test_rc06_abort_does_not_leak_attempt_metadata_into_committed"),
    ("M8",
     "Invoke external bus subscribers during the transaction",
     "backend/engine/bus.py",
     "        if handlers and self.transaction_active and \\\n                topic not in self.allowed_internal_subscribers:",
     "        if False and handlers and self.transaction_active and \\\n                topic not in self.allowed_internal_subscribers:",
     "backend/tests/test_v152_rc_batch.py::test_rc13_publish_during_transaction_skips_external_handlers"),
]


def run_one(mutation):
    mid, desc, rel, old, new, target = mutation
    path = REPO / rel
    original = path.read_text()
    if old not in original:
        return {"id": mid, "caught": None,
                "note": "SNIPPET NOT FOUND - mutation not applicable"}
    try:
        path.write_text(original.replace(old, new, 1))
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", target, "-q", "-p",
             "no:warnings"],
            cwd=REPO, capture_output=True, text=True, timeout=300)
        # caught == the test FAILED under the mutation (nonzero exit)
        caught = proc.returncode != 0
        note = "" if caught else \
            "NOT CAUGHT: the test PASSED under the mutation"
        return {"id": mid, "description": desc, "file": rel,
                "caught_by": target, "caught": caught, "note": note}
    finally:
        path.write_text(original)


def main():
    results = []
    for m in MUTATIONS:
        r = run_one(m)
        results.append(r)
        status = ("CAUGHT" if r["caught"]
                  else ("N/A" if r["caught"] is None else "NOT CAUGHT"))
        print(f"[{r['id']}] {status} - {m[1][:70]}")
    out = REPO / "docs" / "evidence" / "mutation-log-v152-rc02.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(
        {"spec": "TIL-v1.5.2-RC-02 12.3", "results": results}, indent=2))
    caught = [r for r in results if r["caught"] is True]
    print(f"\n{len(caught)}/{len(results)} mutations caught; log: {out}")
    return 0 if len(caught) == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
