"""BaseAgent: shared lifecycle for all 21 agents (status, timing, snapshot)."""
import time
import traceback


class BaseAgent:
    # Subclasses override these
    id = "base"
    name = "Base Agent"
    role = "analytical"        # analytical | executive | orchestration
    description = ""

    def __init__(self, bus, config):
        self.bus = bus
        self.config = config
        self.status = "idle"          # idle | ok | error
        self.last_error = None
        self.last_output = None       # JSON-safe dict, shown in the dashboard
        self.last_run_ts = None
        self.last_ms = 0.0
        self.runs = 0

    def run(self, ctx):
        """Execute one processing step; returns the agent output dict."""
        t0 = time.perf_counter()
        try:
            out = self.process(ctx)
            self.last_output = out
            self.status = "ok"
            if isinstance(out, dict):
                self.bus.publish(f"agent.{self.id}", out)
        except Exception as exc:
            self.status = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            out = {"agent": self.id, "error": self.last_error}
            traceback.print_exc()
        finally:
            self.last_run_ts = time.time()
            self.last_ms = (time.perf_counter() - t0) * 1000
            self.runs += 1
        return out

    def process(self, ctx):  # pragma: no cover - overridden by every agent
        raise NotImplementedError

    def snapshot(self):
        return {
            "id": self.id, "name": self.name, "role": self.role,
            "description": self.description, "status": self.status,
            "runs": self.runs, "last_ms": round(self.last_ms, 2),
            "last_output": self.last_output, "last_error": self.last_error,
        }
