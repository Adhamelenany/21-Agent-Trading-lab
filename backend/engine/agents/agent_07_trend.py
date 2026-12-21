"""Agent 07/21 - Trend (analytical).

SMA20/SMA50 crossover confirmed by ADX strength.
"""
from ..base_agent import BaseAgent


class TrendAgent(BaseAgent):
    id = "trend"
    name = "Trend Analyst"
    role = "analytical"
    description = "Detects trend direction via SMA crossover + ADX strength."

    def process(self, ctx):
        f = ctx["features"]
        adx_ok = f["adx"] > 18
        if f["sma20"] > f["sma50"] and f["sma50_slope"] > 0 and adx_ok:
            d, s, note = "long", min(1.0, f["adx"] / 40.0), "SMA20>SMA50 with rising ADX (uptrend)"
        elif f["sma20"] < f["sma50"] and f["sma50_slope"] < 0 and adx_ok:
            d, s, note = "short", min(1.0, f["adx"] / 40.0), "SMA20<SMA50 with rising ADX (downtrend)"
        else:
            d, s, note = "neutral", 0.0, "No confirmed trend"
        return {"agent": "trend", "direction": d, "strength": round(s, 3), "note": note}
