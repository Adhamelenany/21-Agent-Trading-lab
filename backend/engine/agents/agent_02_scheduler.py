"""Agent 02/21 - Scheduler (orchestration, executive).

Drives the engine loop: triggers one full cycle across all symbols on a
fixed interval (engine.config.cycle_seconds).
"""
from ..base_agent import BaseAgent


class SchedulerAgent(BaseAgent):
    id = "scheduler"
    name = "Scheduler"
    role = "orchestration"
    description = "Triggers one full engine cycle on every tick of the loop."

    def process(self, ctx):
        engine = ctx.get("engine")
        if engine is None:
            return {"agent": "scheduler", "triggered": False,
                    "reason": "no engine reference in context"}
        engine.run_cycle()
        return {"agent": "scheduler", "triggered": True, "cycle": engine.cycle,
                "interval_sec": engine.config.cycle_seconds}
