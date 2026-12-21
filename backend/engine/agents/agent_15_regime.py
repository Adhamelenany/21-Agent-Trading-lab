"""Agent 15/21 - Regime Detection (analytical).

Classifies the market regime (trending up/down, ranging, high
volatility) from volatility percentile and SMA50 slope, and provides
per-agent voting weights to the aggregator.
"""
from ..base_agent import BaseAgent


class RegimeAgent(BaseAgent):
    id = "regime"
    name = "Regime Detection"
    role = "analytical"
    description = "Classifies market regime and adapts the aggregator weights."

    def process(self, ctx):
        f = ctx["features"]
        if f["vol_pct"] > 0.85:
            regime = "high_volatility"
            hints = {"trend": 0.8, "momentum": 0.8, "mean_reversion": 1.0,
                     "volatility": 1.2, "anomaly": 1.5}
        elif f["sma50_slope"] > 0.0008:
            regime = "trending_up"
            hints = {"trend": 1.4, "momentum": 1.3, "mean_reversion": 0.5}
        elif f["sma50_slope"] < -0.0008:
            regime = "trending_down"
            hints = {"trend": 1.4, "momentum": 1.3, "mean_reversion": 0.5}
        else:
            regime = "ranging"
            hints = {"trend": 0.7, "momentum": 0.8, "mean_reversion": 1.4,
                     "volatility": 1.2}
        return {"agent": "regime", "direction": "neutral", "strength": 0.0,
                "regime": regime, "hints": hints,
                "note": f"vol_pct={f['vol_pct']:.2f}, sma50_slope={f['sma50_slope']:.5f}"}
