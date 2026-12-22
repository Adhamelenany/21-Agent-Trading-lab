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

v1.4: the regime agent is a DESCRIPTIVE CLASSIFIER - it emits
direction="abstain" (Section 5 contract: a classifier may abstain) and
reports the higher-timeframe context in its evidence. It abstains when
its inputs are invalid instead of classifying from synthetic zeros.
"""
from ..base_agent import BaseAgent


class RegimeAgent(BaseAgent):
    id = "regime"
    name = "Regime Detection"
    role = "analytical"
    horizon = "session"
    invalidation = "The regime label flips on the next classification"
    description = "Classifies market regime and adapts the aggregator weights."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not (val.get("vol20") and val.get("sma50_slope")):
            return {"agent": "regime", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": "insufficient history for vol/slope classification",
                    "regime": "unknown", "hints": {}, "evidence": []}
        htf = f.get("htf15_trend", 0.0)
        htf_note = {1.0: "HTF15 up", -1.0: "HTF15 down", 0.0: "HTF15 flat"}.get(htf, "HTF15 n/a")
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
        return {"agent": "regime", "direction": "abstain", "strength": 0.0,
                "abstain_reason": "descriptive classifier - modifier role, never a directional vote",
                "regime": regime, "hints": hints,
                "note": f"vol_pct={f['vol_pct']:.2f}, sma50_slope={f['sma50_slope']:.5f}, {htf_note}",
                "evidence": [{"metric": "vol_pct", "value": f["vol_pct"]},
                             {"metric": "sma50_slope", "value": f["sma50_slope"]},
                             {"metric": "htf15_trend", "value": htf}]}
