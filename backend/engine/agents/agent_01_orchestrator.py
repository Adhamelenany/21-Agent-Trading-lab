"""Agent 01/21 - Master Orchestrator (orchestration, executive).

Coordinates the pipeline for a single symbol. v1.5 splits every cycle
into the two phases required by spec 4.7 so the live engine and the
backtester can drive them identically:

- phase "fill" (at the bar OPEN): data -> quality -> features, then
  execution.fill_phase() fills pending orders at this bar's open and
  evaluates anchored stops INSIDE the bar's range (conservative model:
  fill at the stop, or at the open when the open gapped through it).
  Portfolio marking happens in the engine/backtest loop after ALL
  symbols' fill phases, so every decision sees a synchronized portfolio
  (spec 4.1 / T05) - the sequential per-symbol loop previously let a
  decision for symbol A see cycle-N-1 marks for symbols B and C,
  depending on dict order.
- phase "decide" (after the bar closes): 9 analytical votes -> consensus
  -> risk check -> order queueing -> portfolio update. Fills carry
  cycle + bar_ts so the portfolio keeps its trade lifecycle.

Vote contract (spec 4.5): votes are collected ONLY from analytical
agents whose output status is "success" and whose direction is a real
vote (not "abstain"). Errors and abstentions are recorded in
ctx["agent_failures"] and never enter a vote denominator. A failure of
a critical agent (data feed / quality / feature engineer / execution
fill phase) sets ctx["critical_failure"], which blocks NEW entries
while keeping risk reduction possible.

phase "full" (default) runs fill+decide in one call for single-symbol
callers.
"""
import time

from ..base_agent import BaseAgent
from ..contracts import CRITICAL_AGENTS

ANALYTICAL = {"trend", "momentum", "volatility", "volume", "pattern",
              "mean_reversion", "sentiment", "anomaly", "regime"}
ANALYTICAL_ORDER = ["trend", "momentum", "volatility", "volume", "pattern",
                    "mean_reversion", "sentiment", "anomaly", "regime"]
FILL_ORDER = ["data_feed", "data_quality", "feature_engineer"]


def _run_fill_phase(agent, ctx):
    """Run the execution agent's fill phase with lifecycle tracking."""
    t0 = time.perf_counter()
    errored = False
    try:
        out = agent.fill_phase(ctx)
        if "status" not in out:
            out["status"] = "success"
        agent.status = "ok"
        agent.last_output = out
        agent.bus.publish(f"agent.{agent.id}", out)
    except Exception as exc:
        agent.status = "error"
        agent.last_error = f"{type(exc).__name__}: {exc}"
        out = {"agent": agent.id, "status": "error",
               "error_code": type(exc).__name__}
        errored = True
    finally:
        agent.last_run_ts = time.time()
        agent.last_ms = (time.perf_counter() - t0) * 1000
        agent.runs += 1
    return out, errored


def _run_queue_phase(agent, ctx):
    t0 = time.perf_counter()
    try:
        out = agent.queue_phase(ctx)
        if "status" not in out:
            out["status"] = "success"
        agent.status = "ok"
        agent.last_output = out
    except Exception as exc:
        agent.status = "error"
        agent.last_error = f"{type(exc).__name__}: {exc}"
        out = {"agent": agent.id, "status": "error",
               "error_code": type(exc).__name__}
    finally:
        agent.last_run_ts = time.time()
        agent.last_ms = (time.perf_counter() - t0) * 1000
        agent.runs += 1
    return out


class OrchestratorAgent(BaseAgent):
    id = "orchestrator"
    name = "Master Orchestrator"
    role = "orchestration"
    description = "Two-phase pipeline: fill (open) then decide (close), per symbol."

    def process(self, ctx):
        agents = ctx["agents"]
        phase = ctx.get("phase", "full")
        failures = ctx.setdefault("agent_failures", [])

        if phase in ("fill", "full"):
            ctx["votes"] = []
            for aid in FILL_ORDER:
                out = agents[aid].run(ctx)
                if isinstance(out, dict) and out.get("status") == "error":
                    failures.append(aid)
            fill_out, ex_errored = _run_fill_phase(agents["execution"], ctx)
            if ex_errored:
                failures.append("execution")
            ctx["execution_fill"] = fill_out
            if phase == "fill":
                return {"symbol": ctx["symbol"], "phase": "fill",
                        "execution": fill_out}

        if phase in ("decide", "full"):
            if any(a in CRITICAL_AGENTS for a in failures):
                ctx["critical_failure"] = True
            # v1.4: seed the previous cycle's regime label so every
            # analyst's contract output carries regime_context without
            # look-ahead (last completed cycle's classification).
            agg = agents.get("aggregator")
            if agg is not None and hasattr(agg, "by_symbol"):
                prev = agg.by_symbol.get(ctx.get("symbol")) or {}
                if prev.get("regime"):
                    ctx.setdefault("regime_ctx", prev.get("regime"))

            votes = []
            ctx["votes"] = votes
            vote_allow = ctx.get("vote_allow")   # ablation baseline filter (4.8)
            for aid in ANALYTICAL_ORDER:
                if vote_allow is not None and aid not in vote_allow:
                    continue
                out = agents[aid].run(ctx)
                if not isinstance(out, dict):
                    continue
                if out.get("status") == "error":
                    failures.append(f"{aid}:error")
                    continue                     # failure is not a neutral vote
                if out.get("direction") == "abstain" or out.get("status") == "abstain":
                    failures.append(f"{aid}:abstain")
                    continue                     # recorded, never counted in
                votes.append(out)
            agents["aggregator"].run(ctx)
            agents["risk_manager"].run(ctx)
            _run_queue_phase(agents["execution"], ctx)
            agents["portfolio"].run(ctx)
            return {"symbol": ctx["symbol"], "cycle": ctx["cycle"],
                    "phase": "decide", "signal": ctx.get("signal") or {},
                    "votes": votes, "order": ctx.get("order_result"),
                    "critical_failure": bool(ctx.get("critical_failure")),
                    "agent_failures": sorted(set(failures))}
        raise ValueError(f"unknown orchestrator phase: {phase}")
