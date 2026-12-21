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

    def process(self, ctx):
        z = ctx["features"]["zscore"]
        if z < -1.5:
            d, s = "long", min(1.0, abs(z) / 3.0)
        elif z > 1.5:
            d, s = "short", min(1.0, abs(z) / 3.0)
        else:
            d, s = "neutral", 0.0
        return {"agent": "mean_reversion", "direction": d, "strength": round(s, 3),
                "note": f"Z-score={z:.2f}"}
