"""Agent 03/21 - Health Monitor (orchestration, analytical).

Collects the status/timing of every agent each cycle and reports engine
health (ok agents, errors, slowest agent, uptime).

v1.3 (R5 - fault bell, RE-ARMED): the old loop died silently on any
unhandled exception outside BaseAgent.run - the bell rang once (one
traceback) and the engine was dead forever. Now:
- run.py catches loop exceptions and calls engine.note_fault(); the loop
  keeps running (the bell RE-ARMS itself after every fault);
- a fault latch (engine.fault_active) is cleared by the next SUCCESSFUL
  cycle, so the alarm auto-resolves when the engine recovers;
- a stall alarm fires when no cycle completed for > 5*cycle_seconds
  (e.g. a wedged scheduler thread or a blocked lock).
alarms is computed fresh every snapshot - an alarm that no longer applies
disappears instead of latching forever.
"""
import time

from ..base_agent import BaseAgent


class HealthMonitorAgent(BaseAgent):
    id = "monitor"
    name = "Health Monitor"
    role = "orchestration"
    description = "Watches health, errors, latency and engine alarms (fault bell)."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.t0 = time.time()

    def alarms(self, engine):
        """Fresh alarm list - re-evaluated every call, auto-clearing (R5)."""
        alarms = []
        if engine is not None:
            if getattr(engine, "fault_active", False):
                alarms.append({"type": "fault",
                               "detail": engine.last_fault or "unknown engine fault"})
            stall = float(getattr(engine.config, "cycle_seconds", 1.5)) * 5.0
            last = getattr(engine, "last_cycle_ts", None)
            if last and (time.time() - last) > stall and not getattr(engine, "backtest_running", False):
                alarms.append({"type": "stall",
                               "detail": f"no completed cycle for {time.time() - last:.1f}s"})
        return alarms

    def process(self, ctx):
        agents = ctx["agents"]
        engine = ctx.get("engine")
        ok = [a.id for a in agents.values() if a.status == "ok"]
        errors = [{"id": a.id, "error": a.last_error}
                  for a in agents.values() if a.status == "error"]
        slow = max(agents.values(), key=lambda a: a.last_ms)
        return {"agent": "monitor", "cycle": ctx["cycle"],
                "agents_ok": len(ok), "agents_error": errors,
                "slowest": {"id": slow.id, "ms": round(slow.last_ms, 2)},
                "uptime_sec": round(time.time() - self.t0, 1),
                "alarms": self.alarms(engine),
                "fault_count": getattr(engine, "fault_count", 0)}
