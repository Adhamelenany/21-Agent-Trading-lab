"""Agent 16/21 - Signal Aggregator (analytical).

Combines the analytical votes into one consensus per symbol.

Design note (v1.1): the old version averaged all 9 votes as if they were
independent evidence. They are not: trend/momentum/sentiment all read the
same price series, so correlated votes double-counted one signal, and
permanently-neutral votes (regime, anomaly) diluted the score through the
denominator. Now votes are grouped into three FAMILIES; each family yields
one score, so repeated readers of the same information count once. Regime
and anomaly act only as modifiers (weights / confidence), never as voters.

v1.3: enabled_families - the ablation study (research.py) builds the
system up family by family (baseline -> +momentum -> +reversion -> +flow
-> full) to prove whether each family adds out-of-sample, risk-adjusted
value after costs. A family not in enabled_families does not vote; None
(default) means all families vote.
"""
from ..base_agent import BaseAgent

_VAL = {"long": 1.0, "short": -1.0, "neutral": 0.0}

# Correlated voters grouped into families. Members within a family read the
# same underlying information; the family contributes ONE score, not N.
FAMILIES = {
    "momentum_family": ["trend", "momentum", "sentiment"],
    "reversion_family": ["mean_reversion", "pattern"],
    "flow_family": ["volume", "volatility"],
}
# regime + anomaly are modifiers only and are never listed above.
MODIFIERS = {"regime", "anomaly"}


class SignalAggregatorAgent(BaseAgent):
    id = "aggregator"
    name = "Signal Aggregator"
    role = "analytical"
    description = "Family-based consensus of analytical votes, adapted by regime."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.by_symbol = {}         # symbol -> latest consensus (shown in dashboard)
        self.enabled_families = None  # None = all families vote (ablation sets subsets)

    def process(self, ctx):
        votes = ctx.get("votes", [])
        by_agent = {v.get("agent"): v for v in votes if isinstance(v, dict)}
        regime = by_agent.get("regime", {})
        hints = regime.get("hints", {})
        anomaly = any(bool(v.get("anomaly")) for v in votes)

        num = den = 0.0
        families = {}
        for fam, members in FAMILIES.items():
            if self.enabled_families is not None and fam not in self.enabled_families:
                continue  # ablation: this family is switched off
            fnum = fden = 0.0
            for m in members:
                v = by_agent.get(m)
                if not v:
                    continue
                w = float(hints.get(m, 1.0))          # regime-adjusted weight
                fnum += w * _VAL.get(v.get("direction", "neutral"), 0.0) * float(v.get("strength", 0.0))
                fden += w
            if fden <= 0:                              # no member voted this cycle
                continue
            fam_score = fnum / fden                    # in [-1, 1]
            fam_weight = float(hints.get(fam, 1.0))
            families[fam] = round(fam_score, 3)
            num += fam_weight * fam_score
            den += fam_weight

        score = num / den if den > 0 else 0.0
        confidence = min(1.0, abs(score))
        if anomaly:
            confidence *= 0.5
        if score > 0.12:
            d = "long"
        elif score < -0.12:
            d = "short"
        else:
            d = "neutral"
        out = {"agent": "aggregator", "symbol": ctx["symbol"], "direction": d,
               "confidence": round(confidence, 3), "score": round(score, 3),
               "anomaly": anomaly, "regime": regime.get("regime", "unknown"),
               "families": families,
               "families_enabled": ("all" if self.enabled_families is None
                                    else sorted(self.enabled_families)),
               "n_votes": len([a for a in by_agent if a not in MODIFIERS])}
        self.by_symbol[ctx["symbol"]] = out
        ctx["signal"] = out  # consumed by the risk manager agent
        return out
