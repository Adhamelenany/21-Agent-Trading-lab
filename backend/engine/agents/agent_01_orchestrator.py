"""Agent 01/21 - Master Orchestrator (orchestration, executive).

Coordinates one full trading cycle for a single symbol:
data -> quality -> features -> 9 analytical votes -> consensus ->
risk check -> execution -> portfolio update.

v1.3 (R3 + R6): NEW-BAR GUARD. The engine used to run the whole pipeline
every cycle_seconds (1.5s) even when no new candle had arrived - in real
mode the cached feed returns the same last bar for up to a minute, so the
same bar produced repeated signals and repeated order intents. Now the
orchestrator runs data_feed first, compares the newest bar timestamp with
the engine's last-seen timestamp for the symbol, and suppresses the whole
pipeline (analysis AND order queuing) unless a new bar arrived. One bar
-> one cycle -> at most one signal arrow and one queued order per symbol.
"""
from ..base_agent import BaseAgent

ANALYTICAL = {"trend", "momentum", "volatility", "volume", "pattern",
              "mean_reversion", "sentiment", "anomaly", "regime"}


class OrchestratorAgent(BaseAgent):
    id = "orchestrator"
    name = "Master Orchestrator"
    role = "orchestration"
    description = "Coordinates the full analysis-to-execution pipeline per symbol, only on new bars."

    ORDER = ["data_feed", "data_quality", "feature_engineer", "trend", "momentum",
             "volatility", "volume", "pattern", "mean_reversion", "sentiment",
             "anomaly", "regime", "aggregator", "risk_manager", "execution", "portfolio"]

    def process(self, ctx):
        agents = ctx["agents"]
        votes = []
        ctx["votes"] = votes  # shared with the aggregator agent

        # 1) data first: it decides whether this cycle has work to do.
        out = agents["data_feed"].run(ctx)
        bar_ts = out.get("bar_ts") if isinstance(out, dict) else None

        # 2) new-bar guard (R3): replay mode (backtests/tests) always runs;
        #    live mode suppresses duplicate analysis of the same candle.
        if not ctx.get("bars_override") and bar_ts and \
                ctx.get("last_bar_ts", {}).get(ctx["symbol"]) == bar_ts:
            return {"symbol": ctx["symbol"], "cycle": ctx["cycle"],
                    "skipped": True, "processed": False, "bar_ts": bar_ts,
                    "reason": "no new bar since last analysis - cycle suppressed"}

        for aid in self.ORDER[1:]:
            o = agents[aid].run(ctx)
            if aid in ANALYTICAL and isinstance(o, dict):
                votes.append(o)

        # R6: stamp the consensus with the bar it belongs to (one arrow per
        # bar for the dashboard); by_symbol holds the same dict object.
        if isinstance(ctx.get("signal"), dict):
            ctx["signal"]["bar_ts"] = bar_ts
        return {"symbol": ctx["symbol"], "cycle": ctx["cycle"],
                "processed": True, "bar_ts": bar_ts,
                "signal": ctx.get("signal") or {}, "votes": votes,
                "order": ctx.get("order_result")}
