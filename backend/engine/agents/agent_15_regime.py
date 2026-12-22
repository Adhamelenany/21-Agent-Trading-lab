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

v1.5 (spec 6.4): regime transitions use HYSTERESIS - a new candidate
regime must persist for config.regime_hold_bars consecutive cycles
before the label switches (high_volatility switches immediately, for
safety). Crossing a single threshold used to flip the label cycle by
cycle in ranging markets, which made any downstream adaptation noisy.

v1.5.1 (spec P0-10) - HINTS MATCH THE FINAL REGIME: classification is
split into classify_candidate() (a pure function of the features) and
hints_for() (a pure function of the FINAL stabilized label). The old
order built hints from the CANDIDATE classification and then returned
the PREVIOUS regime from hysteresis - the displayed state said "ranging"
while trending_up modifiers were applied (or the reverse). Now the
hysteresis runs FIRST and the hints are rebuilt from the final regime,
so during a hold period the hints always match the displayed label, and
on a confirmed transition the regime and its hints change in the SAME
cycle (T51/T52). The hysteresis state is stored durable-friendly
(candidate/since/current) for persistence.
"""
from ..base_agent import BaseAgent


class RegimeAgent(BaseAgent):
    id = "regime"
    name = "Regime Detection"
    role = "analytical"
    horizon = "session"
    invalidation = "The regime label flips on the next classification"
    description = "Classifies market regime and adapts the aggregator weights."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self._state = {}   # v1.5 hysteresis: symbol -> {"current", "candidate", "since"}

    # v1.5.1 (spec P0-10): pure classifier - a function of the features ONLY.
    def classify_candidate(self, f):
        if f["vol_pct"] > 0.85:
            return "high_volatility"
        if f["sma50_slope"] > 0.0008:
            return "trending_up"
        if f["sma50_slope"] < -0.0008:
            return "trending_down"
        return "ranging"

    # v1.5.1 (spec P0-10): pure hint builder - a function of the FINAL
    # stabilized regime, never of the transient candidate.
    @staticmethod
    def hints_for(regime):
        if regime == "high_volatility":
            return {"momentum_family": 0.8, "reversion_family": 1.1,
                    "flow_family": 1.2,
                    "trend": 0.8, "momentum": 0.8, "mean_reversion": 1.0,
                    "volatility": 1.2}
        if regime in ("trending_up", "trending_down"):
            return {"momentum_family": 1.4, "reversion_family": 0.5,
                    "flow_family": 1.0,
                    "trend": 1.4, "momentum": 1.3, "mean_reversion": 0.5}
        if regime == "ranging":
            return {"momentum_family": 0.7, "reversion_family": 1.4,
                    "flow_family": 1.2,
                    "trend": 0.7, "momentum": 0.8, "mean_reversion": 1.4,
                    "volatility": 1.2}
        # "unknown" is a real state: it produces NO directional modifiers
        return {}

    def stabilize(self, candidate, symbol):
        """Hysteresis (v1.5 spec 6.4): a new candidate must persist
        config.regime_hold_bars consecutive classifications before the
        label switches (high_volatility switches immediately for safety).
        Returns the FINAL stabilized regime."""
        key = symbol or "_"
        st = self._state.setdefault(key, {"current": "ranging",
                                          "candidate": None, "since": 0})
        hold = max(int(getattr(self.config, "regime_hold_bars", 2)), 1)
        if candidate != st["current"]:
            if candidate == "high_volatility":
                st.update(current=candidate, candidate=None, since=0)
            elif st["candidate"] == candidate:
                st["since"] += 1
                if st["since"] >= hold:
                    st.update(current=candidate, candidate=None, since=0)
            else:
                st.update(candidate=candidate, since=1)
        else:
            st.update(candidate=None, since=0)
        return st["current"]

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not (val.get("vol20") and val.get("sma50_slope")):
            return {"agent": "regime", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": "insufficient history for vol/slope classification",
                    "regime": "unknown", "hints": {}, "evidence": []}
        htf = f.get("htf15_trend", 0.0)
        htf_note = {1.0: "HTF15 up", -1.0: "HTF15 down", 0.0: "HTF15 flat"}.get(htf, "HTF15 n/a")
        # v1.5.1 (spec P0-10): classify -> stabilize -> build hints from the
        # FINAL regime. The hints can never disagree with the displayed
        # label: during a hold they stay on the old regime's modifiers, on
        # a confirmed transition both change in the same cycle.
        candidate = self.classify_candidate(f)
        regime = self.stabilize(candidate, ctx.get("symbol"))
        hints = self.hints_for(regime)
        return {"agent": "regime", "direction": "abstain", "strength": 0.0,
                "abstain_reason": "descriptive classifier - modifier role, never a directional vote",
                "regime": regime, "hints": hints,
                "candidate": candidate,
                "hysteresis": dict(self._state.get(ctx.get("symbol", "_"), {})),
                "note": f"vol_pct={f['vol_pct']:.2f}, sma50_slope={f['sma50_slope']:.5f}, {htf_note}",
                "evidence": [{"metric": "vol_pct", "value": f["vol_pct"]},
                             {"metric": "sma50_slope", "value": f["sma50_slope"]},
                             {"metric": "htf15_trend", "value": htf}]}
