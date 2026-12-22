"""Agent 07/21 - Trend (analytical).

SMA20/SMA50 crossover confirmed by ADX strength.

v1.4 (review Section 5): explicit evidence, horizon and invalidation;
ABSTAINS when SMA50 or ADX history is too short instead of voting on
synthetic zeros (the feature_validity gate).

v1.5 (spec 6.4): the note says "elevated ADX>18" because that is exactly
what is tested; calling it "rising ADX" without measuring the ADX slope
was a description the data did not support.
"""
from ..base_agent import BaseAgent


class TrendAgent(BaseAgent):
    id = "trend"
    name = "Trend Analyst"
    role = "analytical"
    horizon = "swing"
    invalidation = "SMA20 crosses back through SMA50, or ADX drops below 18"
    description = "Detects trend direction via SMA crossover + ADX strength."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not (val.get("sma50") and val.get("adx")):
            return {"agent": "trend", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": "insufficient history for SMA50/ADX",
                    "evidence": []}
        adx_ok = f["adx"] > 18
        evidence = [{"metric": "sma20", "value": f["sma20"]},
                    {"metric": "sma50", "value": f["sma50"]},
                    {"metric": "adx", "value": f["adx"]},
                    {"metric": "sma50_slope", "value": f["sma50_slope"]}]
        if f["sma20"] > f["sma50"] and f["sma50_slope"] > 0 and adx_ok:
            d, s, note = "long", min(1.0, f["adx"] / 40.0), "SMA20>SMA50 with elevated ADX>18 (uptrend)"
        elif f["sma20"] < f["sma50"] and f["sma50_slope"] < 0 and adx_ok:
            d, s, note = "short", min(1.0, f["adx"] / 40.0), "SMA20<SMA50 with elevated ADX>18 (downtrend)"
        else:
            d, s, note = "neutral", 0.0, "No confirmed trend"
        return {"agent": "trend", "direction": d, "strength": round(s, 3),
                "note": note, "evidence": evidence}
