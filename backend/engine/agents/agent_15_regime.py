"""Agent 15/21 - Regime Detection (analytical).

Classifies the market regime (trending up/down, ranging, high
volatility) from volatility percentile and SMA50 slope, and provides
voting weights to the aggregator.

v1.2: hints now include FAMILY-level keys (momentum_family,
reversion_family, flow_family). The old hints only carried agent-level
keys, but the aggregator looks up family names - the family weights were
silently always 1.0, so regime never actually re-weighted families. The
dead "anomaly" hint is gone (anomaly is a confidence modifier, not a
weight).
"""
from ..base_agent import BaseAgent


class RegimeAgent(BaseAgent):
    id = "regime"
    name = "Regime Detection"
    role = "analytical"
    description = "Classifies market regime and adapts the aggregator weights."
    hypothesis = "Signal families have regime-dependent reliability: momentum works in trends, reversion in ranges, flow/volatility cues dominate in high-volatility regimes."

    def process(self, ctx):
        f = ctx["features"]
        if f["vol_pct"] > 0.85:
            regime = "high_volatility"
            hints = {"momentum_family": 0.8, "reversion_family": 1.1,
                     "flow_family": 1.2,
                     "trend": 0.8, "momentum": 0.8, "mean_reversion": 1.0,
                     "volatility": 1.2}
        elif f["sma50_slope"] > 0.0008:
            regime = "trending_up"
            hints = {"momentum_family": 1.4, "reversion_family": 0.5,
                     "flow_family": 1.0,
                     "trend": 1.4, "momentum": 1.3, "mean_reversion": 0.5}
        elif f["sma50_slope"] < -0.0008:
            regime = "trending_down"
            hints = {"momentum_family": 1.4, "reversion_family": 0.5,
                     "flow_family": 1.0,
                     "trend": 1.4, "momentum": 1.3, "mean_reversion": 0.5}
        else:
            regime = "ranging"
            hints = {"momentum_family": 0.7, "reversion_family": 1.4,
                     "flow_family": 1.2,
                     "trend": 0.7, "momentum": 0.8, "mean_reversion": 1.4,
                     "volatility": 1.2}
        return {"agent": "regime", "direction": "neutral", "strength": 0.0,
                "regime": regime, "hints": hints,
                "note": f"vol_pct={f['vol_pct']:.2f}, sma50_slope={f['sma50_slope']:.5f}"}
