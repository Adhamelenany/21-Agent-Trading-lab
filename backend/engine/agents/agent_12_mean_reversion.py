"""Agent 12/21 - Mean Reversion (analytical).

Z-score of price vs its rolling mean: stretches beyond +/-1.5 sigma
fade back toward the mean.

v1.4 (review Section 5 + the statistical-reversion responsibility): the
agent abstains when the 100-bar Z-score window has too little history
(fading a "stretch" computed from a synthetic zero is exactly the bug
the review flagged), and reports the regime fit - reversion is only
meaningful in a ranging regime.

v1.5 (spec 6.3): regime_fit is now a DECISION, not a note. In a trending
regime (|sma50_slope| above the trending threshold) the fade vote is
scaled down by a fixed regime_fit factor of 0.5 and the note reports it;
a strong-trend stretch is halved in influence instead of silently fading
against a persistent trend. The factor is a code constant frozen before
any OOS evaluation (spec 13).
"""
from ..base_agent import BaseAgent

TREND_SLOPE_THRESHOLD = 0.0008   # mirrors agent_15's trending threshold
REGIME_FIT_FACTOR = 0.5


class MeanReversionAgent(BaseAgent):
    id = "mean_reversion"
    name = "Mean Reversion"
    role = "analytical"
    horizon = "intraday"
    invalidation = "Z-score returns inside +/-1.5 before follow-through"
    description = "Fades extreme Z-score stretches; regime-fit scaling in trends."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not val.get("zscore"):
            return {"agent": "mean_reversion", "direction": "abstain",
                    "strength": 0.0,
                    "abstain_reason": "insufficient history for the 100-bar Z-score",
                    "evidence": []}
        z = f["zscore"]
        trending = abs(f.get("sma50_slope", 0.0)) > TREND_SLOPE_THRESHOLD
        # v1.5 (spec 6.3): regime_fit is a DECISION, not a note. In a
        # trending regime the fade vote is scaled down by a fixed factor
        # (frozen before any OOS evaluation) - the note-only version let
        # the agent fade persistent trends at full strength.
        regime_fit_factor = REGIME_FIT_FACTOR if trending else 1.0
        if z < -1.5:
            d, s = "long", min(1.0, abs(z) / 3.0) * regime_fit_factor
        elif z > 1.5:
            d, s = "short", min(1.0, abs(z) / 3.0) * regime_fit_factor
        else:
            d, s = "neutral", 0.0
        return {"agent": "mean_reversion", "direction": d, "strength": round(s, 3),
                "regime_fit": "trending" if trending else "ranging",
                "regime_fit_factor": regime_fit_factor,
                "note": f"Z-score={z:.2f} (regime_fit={'trending x0.5' if trending else 'ranging'})",
                "evidence": [{"metric": "zscore", "value": z},
                             {"metric": "regime_fit_factor", "value": regime_fit_factor}]}
