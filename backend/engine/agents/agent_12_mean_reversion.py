"""Agent 12/21 - Mean Reversion (analytical).

Z-score of price vs its rolling mean: stretches beyond +/-1.5 sigma
fade back toward the mean.

v1.4 (review Section 5 + the statistical-reversion responsibility): the
agent abstains when the 100-bar Z-score window has too little history
(fading a "stretch" computed from a synthetic zero is exactly the bug
the review flagged), and reports the regime fit - reversion is only
meaningful in a ranging regime.
"""
from ..base_agent import BaseAgent


class MeanReversionAgent(BaseAgent):
    id = "mean_reversion"
    name = "Mean Reversion"
    role = "analytical"
    horizon = "intraday"
    invalidation = "Z-score returns inside +/-1.5 before follow-through"
    description = "Fades extreme Z-score stretches back to the rolling mean."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not val.get("zscore"):
            return {"agent": "mean_reversion", "direction": "abstain",
                    "strength": 0.0,
                    "abstain_reason": "insufficient history for the 100-bar Z-score",
                    "evidence": []}
        z = f["zscore"]
        regime_fit = "ranging" if abs(f.get("sma50_slope", 0.0)) <= 0.0008 else "trending"
        if z < -1.5:
            d, s = "long", min(1.0, abs(z) / 3.0)
        elif z > 1.5:
            d, s = "short", min(1.0, abs(z) / 3.0)
        else:
            d, s = "neutral", 0.0
        return {"agent": "mean_reversion", "direction": d, "strength": round(s, 3),
                "note": f"Z-score={z:.2f} (regime_fit={regime_fit})",
                "evidence": [{"metric": "zscore", "value": z},
                             {"metric": "regime_fit", "value": regime_fit}]}
