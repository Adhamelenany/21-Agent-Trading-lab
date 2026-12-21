"""Agent 16/21 - Signal Aggregator (analytical).

Combines the 9 analytical votes into one consensus per symbol:
regime-adjusted weighted vote -> direction + confidence. An anomaly
halves the confidence.
"""
from ..base_agent import BaseAgent

_VAL = {"long": 1.0, "short": -1.0, "neutral": 0.0}


class SignalAggregatorAgent(BaseAgent):
    id = "aggregator"
    name = "Signal Aggregator"
    role = "analytical"
    description = "Weighted consensus of all analytical votes, adapted by regime."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.by_symbol = {}  # symbol -> latest consensus (shown in dashboard)

    def process(self, ctx):
        votes = ctx.get("votes", [])
        regime = next((v for v in votes if v.get("agent") == "regime"), {})
        weights = regime.get("hints", {})
        anomaly = any(bool(v.get("anomaly")) for v in votes)
        num = den = 0.0
        for v in votes:
            w = weights.get(v.get("agent", ""), 1.0)
            num += w * _VAL.get(v.get("direction", "neutral"), 0.0) * float(v.get("strength", 0.0))
            den += w
        score = num / den if den > 0 else 0.0
        confidence = min(1.0, abs(score))
        if anomaly:
            confidence *= 0.5
        if score > 0.12:
            d = "long"
        elif score < -0.12:
            d = "short"
        else:
            d = "neutral"
        out = {"agent": "aggregator", "symbol": ctx["symbol"], "direction": d,
               "confidence": round(confidence, 3), "score": round(score, 3),
               "anomaly": anomaly, "regime": regime.get("regime", "unknown"),
               "n_votes": len(votes)}
        self.by_symbol[ctx["symbol"]] = out
        ctx["signal"] = out  # consumed by the risk manager agent
        return out
