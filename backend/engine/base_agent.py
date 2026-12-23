"""BaseAgent: shared lifecycle for all 21 agents (status, timing, snapshot).

v1.4 (review Section 5 - unified analyzer contract): every ANALYTICAL
agent's output is decorated with the standard interpretable fields the
external review requires, so outputs are comparable and auditable:

  agent_id, symbol, timeframe, bar_id, as_of, direction, strength,
  evidence[], horizon, regime_context, invalidation, data_quality,
  uncertainty, abstain_reason, version

- "abstain" is a FIRST-CLASS direction: an analyst with no usable
  evidence returns direction="abstain" + abstain_reason instead of a
  synthetic neutral vote; the aggregator excludes abstentions from the
  family scores instead of diluting them through the denominator.
- uncertainty defaults to the complement of the agent's own strength
  (self-evidence, never derived from vote agreement) until it is
  calibrated out-of-sample; agents may override it.
- version pins the rule version so every decision is reproducible.

v1.5 status contract (spec 4.5): every output ALSO carries
status = success | abstain | error | skipped. The error branch now tags
"error" WITH an error_code - the old error dict {"agent", "error"} had no
status, so the orchestrator appended it to votes and the aggregator
diluted its family score with a phantom neutral. Errors and abstentions
are the ABSENCE of evidence, never a neutral vote.
"""
import time
import traceback

CONTRACT_VERSION = "1.5"


class BaseAgent:
    # Subclasses override these
    id = "base"
    name = "Base Agent"
    role = "analytical"        # analytical | executive | orchestration
    description = ""
    horizon = "intraday"       # evidence validity horizon (swing / intraday / event)
    invalidation = None        # what falsifies the agent's hypothesis
    version = CONTRACT_VERSION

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
                if "status" not in out:
                    out["status"] = "abstain" if out.get("direction") == "abstain" \
                        else "success"
                if self.role == "analytical":
                    self._decorate(out, ctx)
                self.bus.publish(f"agent.{self.id}", out)
        except Exception as exc:
            self.status = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            out = {"agent": self.id, "status": "error",
                   "error_code": type(exc).__name__, "error": self.last_error}
            traceback.print_exc()
        finally:
            self.last_run_ts = time.time()
            self.last_ms = (time.perf_counter() - t0) * 1000
            self.runs += 1
        return out

    def _decorate(self, out, ctx):
        """Attach the Section-5 contract fields to an analytical output.
        setdefault: agents may override any field with a richer value."""
        dq = ctx.get("data_quality") or {}
        timeframe = getattr(self.config, "bar_minutes", 1.0)
        timeframe = f"{timeframe:g}m"
        out.setdefault("agent_id", self.id)
        out.setdefault("symbol", ctx.get("symbol"))
        out.setdefault("timeframe", timeframe)
        out.setdefault("bar_id", ctx.get("bar_ts"))
        out.setdefault("as_of", ctx.get("bar_ts") or ctx.get("time"))
        out.setdefault("data_quality", dq.get("status", "unknown"))
        out.setdefault("horizon", self.horizon)
        if self.invalidation:
            out.setdefault("invalidation", self.invalidation)
        out.setdefault("regime_context", ctx.get("regime_ctx"))
        out.setdefault("version", self.version)
        try:
            s = float(out.get("strength", 0.0) or 0.0)
        except (TypeError, ValueError):
            s = 0.0
        out.setdefault("uncertainty", round(max(0.0, 1.0 - s), 3))
        if out.get("direction") == "abstain" and not out.get("abstain_reason"):
            out["abstain_reason"] = out.get("note", "insufficient evidence")

    def process(self, ctx):  # pragma: no cover - overridden by every agent
        raise NotImplementedError

    def snapshot(self):
        """FIC-13: this is ATTEMPT telemetry - it describes the agent's
        LAST attempt (including failed/aborted ones), never the last
        COMMITTED cycle's decision state. The engine's snapshot() carries
        the committed facts (transaction block, health checks) beside it;
        the explicit telemetry_kind marker stops a dashboard from showing
        an aborted attempt's output as if it were a committed result."""
        return {
            "id": self.id, "name": self.name, "role": self.role,
            "description": self.description, "status": self.status,
            "telemetry_kind": "attempt",
            "runs": self.runs, "last_ms": round(self.last_ms, 2),
            "last_output": self.last_output, "last_error": self.last_error,
        }
