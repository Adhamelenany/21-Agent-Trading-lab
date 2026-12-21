"""Agent 12/21 - Mean Reversion (analytical).

Z-score of price vs its rolling mean: stretches beyond +/-1.5 sigma
fade back toward the mean.
"""
from ..base_agent import BaseAgent


class MeanReversionAgent(BaseAgent):
    id = "mean_reversion"
    name = "Mean Reversion"
    role = "analytical"
    description = "Fades extreme Z-score stretches back to the rolling mean."
    hypothesis = "Deviations beyond +/-1.5 sigma from the 100-bar mean overextend and fade back toward the mean within the holding horizon."

    def process(self, ctx):
        z = ctx["features"]["zscore"]
        if z < -1.5:
            d, s = "long", min(1.0, abs(z) / 3.0)
        elif z > 1.5:
            d, s = "short", min(1.0, abs(z) / 3.0)
        else:
            d, s = "neutral", 0.0
        self.remember_vote(ctx, d, s)
        return {"agent": "mean_reversion", "direction": d, "strength": round(s, 3),
                "note": f"Z-score={z:.2f}"}
