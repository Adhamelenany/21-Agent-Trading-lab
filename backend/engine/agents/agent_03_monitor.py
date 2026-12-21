"""Agent 03/21 - Health Monitor (orchestration, analytical).

Collects the status/timing of every agent each cycle and reports engine
health (ok agents, errors, slowest agent, uptime).
"""
import time

from ..base_agent import BaseAgent


class HealthMonitorAgent(BaseAgent):
    id = "monitor"
    name = "Health Monitor"
    role = "orchestration"
    description = "Watches the health, errors and latency of all 21 agents."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.t0 = time.time()

    def process(self, ctx):
        agents = ctx["agents"]
        ok = [a.id for a in agents.values() if a.status == "ok"]
        errors = [{"id": a.id, "error": a.last_error}
                  for a in agents.values() if a.status == "error"]
        slow = max(agents.values(), key=lambda a: a.last_ms)
        return {"agent": "monitor", "cycle": ctx["cycle"],
                "agents_ok": len(ok), "agents_error": errors,
                "slowest": {"id": slow.id, "ms": round(slow.last_ms, 2)},
                "uptime_sec": round(time.time() - self.t0, 1)}
