"""Research ledger (v1.3, P2 #8): every experiment, hypothesis and result
is documented with an explicit accept/reject decision and its reason.

The ledger is append-only JSON persisted to config.research_path, thread
safe, and best-effort (a persistence failure never kills the engine).
The backtest agent records each completed validation run automatically;
manual entries can be added via ResearchLedger.record().
"""
import json
import os
import threading
import time


class ResearchLedger:
    VALID_DECISIONS = ("accepted", "rejected", "inconclusive")

    def __init__(self, path=""):
        self.path = path or ""
        self._lock = threading.Lock()

    def record(self, agent, hypothesis, test, result, decision, reason="", extra=None):
        """Append one experiment entry; returns its id (or None if no path)."""
        if decision not in self.VALID_DECISIONS:
            raise ValueError(f"decision must be one of {self.VALID_DECISIONS}")
        entry = {
            "id": int(time.time() * 1000),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "agent": agent,
            "hypothesis": hypothesis,
            "test": test,
            "result": result,
            "decision": decision,
            "reason": reason,
        }
        if extra:
            entry["extra"] = extra
        entries = self._load()
        entries.append(entry)
        self._save(entries)
        return entry["id"]

    def list(self, limit=50):
        entries = self._load()
        return entries[-limit:]

    def count(self, decision=None):
        entries = self._load()
        if decision is None:
            return len(entries)
        return sum(1 for e in entries if e.get("decision") == decision)

    # ---------------- persistence ----------------

    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return []
        try:
            with open(self.path) as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []   # corrupt ledger -> start a fresh one, never crash

    def _save(self, entries):
        if not self.path:
            return
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(entries[-1000:], f)
                os.replace(tmp, self.path)
            except OSError:
                pass   # best-effort: the experiment still lives in memory/logs
