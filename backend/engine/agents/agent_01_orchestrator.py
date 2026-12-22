"""Agent 01/21 - Master Orchestrator (orchestration, executive).

Coordinates one full trading cycle for a single symbol:
data -> quality -> features -> 9 analytical votes -> consensus ->
risk check -> execution -> portfolio update.
"""
from ..base_agent import BaseAgent

ANALYTICAL = {"trend", "momentum", "volatility", "volume", "pattern",
              "mean_reversion", "sentiment", "anomaly", "regime"}


class OrchestratorAgent(BaseAgent):
    id = "orchestrator"
    name = "Master Orchestrator"
    role = "orchestration"
    description = "Coordinates the full analysis-to-execution pipeline for each symbol each cycle."

    ORDER = ["data_feed", "data_quality", "feature_engineer", "trend", "momentum",
             "volatility", "volume", "pattern", "mean_reversion", "sentiment",
             "anomaly", "regime", "aggregator", "risk_manager", "execution", "portfolio"]

    def process(self, ctx):
        agents = ctx["agents"]
        # v1.4: seed the previous cycle's regime label so every analyst's
        # contract output carries regime_context (Section 5) without any
        # look-ahead - it is the LAST completed cycle's classification.
        agg = agents.get("aggregator")
        if agg is not None and hasattr(agg, "by_symbol"):
            prev = agg.by_symbol.get(ctx.get("symbol")) or {}
            if prev.get("regime"):
                ctx.setdefault("regime_ctx", prev.get("regime"))
        votes = []
        ctx["votes"] = votes  # shared with the aggregator agent
        for aid in self.ORDER:
            out = agents[aid].run(ctx)
            if aid in ANALYTICAL and isinstance(out, dict):
                votes.append(out)
        return {"symbol": ctx["symbol"], "cycle": ctx["cycle"],
                "signal": ctx.get("signal") or {}, "votes": votes,
                "order": ctx.get("order_result")}
