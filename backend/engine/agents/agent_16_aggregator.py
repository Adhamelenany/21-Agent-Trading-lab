"""Agent 16/21 - Evidence Fusion & Decision (analytical).

v1.1 design note: the original version averaged all 9 votes as if they
were independent evidence. They are not: trend/momentum/sentiment all
read the same price series, so correlated votes double-counted one
signal, and permanently-neutral votes (regime, anomaly) diluted the
score through the denominator. Votes are grouped into FAMILIES by
information source; each family yields ONE score, so repeated readers of
the same information count once. Regime and anomaly act only as
modifiers (weights / confidence), never as voters.

v1.3: enabled_families - the ablation study (research.py) builds the
system up family by family (baseline -> +momentum -> +reversion -> +flow
-> full) to prove whether each family adds out-of-sample, risk-adjusted
value after costs. A family not in enabled_families does not vote; None
(default) means all families vote.

v1.4 (review Sections 6.1/6.3 - evidence fusion):
- ABSTENTION IS REAL: a vote with direction="abstain" (no usable
  evidence - short history, no news, unavailable feature) is EXCLUDED
  from its family score entirely, instead of diluting it like a
  synthetic neutral. The output reports n_voting / n_abstained and the
  abstained agent ids, so "no decision" is visible, not buried.
- CONFLICT IS SHOWN: when voting families strongly disagree in sign the
  output flags conflict=true - the review's requirement that the fusion
  layer surface disagreement rather than hide it in one average.
- v1.5 (spec 4.4/4.5): the conflict flag becomes a 3-LEVEL gate input
  (low/medium/high from opposing family evidence with code-constant
  thresholds frozen before any OOS evaluation), the output carries
  families_agreeing (independent families supporting the consensus
  direction) for the risk manager's family-quorum gate, and error/abstain
  votes are counted but NEVER enter any denominator (spec 4.5: failure
  is not neutrality - the old path let an error dict dilute its family
  with a phantom neutral).
- THE SCORE IS A FUSION SCORE, NOT A PROBABILITY: confidence = abs(score)
  is agreement strength, so the field is now named signal_strength (the
  old "confidence" key is mirrored for API compatibility and explicitly
  documented as UNCALIBRATED). It may only be read as a probability after
  out-of-sample calibration (review Section 6.3).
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
    name = "Evidence Fusion & Decision"
    role = "analytical"
    description = "Family-based evidence fusion with abstention and conflict reporting."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.by_symbol = {}         # symbol -> latest consensus (shown in dashboard)
        self.enabled_families = None  # None = all families vote (ablation sets subsets)

    def process(self, ctx):
        votes = ctx.get("votes", [])
        by_agent = {}
        error_count = 0
        for v in votes:
            if not isinstance(v, dict):
                continue
            if v.get("status") == "error":
                error_count += 1
                continue                     # failure is not a neutral vote
            by_agent[v.get("agent")] = v
        regime = by_agent.get("regime", {})
        hints = regime.get("hints", {})
        # An anomaly dampens confidence only when it is a MARKET shock; a
        # data anomaly is the quality gate's job (v1.4). Votes without a
        # type keep the old behaviour (treated as a shock).
        anomaly = any(bool(v.get("anomaly")) and
                      v.get("anomaly_type", "market_shock") != "data"
                      for v in votes)

        abstained, voting = [], []
        for aid, v in by_agent.items():
            if aid in MODIFIERS:
                continue
            if v.get("direction") == "abstain":
                abstained.append(aid)
            else:
                voting.append(aid)

        num = den = 0.0
        families = {}
        for fam, members in FAMILIES.items():
            if self.enabled_families is not None and fam not in self.enabled_families:
                continue  # ablation: this family is switched off
            fnum = fden = 0.0
            for m in members:
                v = by_agent.get(m)
                if not v or v.get("direction") == "abstain":
                    continue  # abstention: no usable evidence, no vote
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
        # UNCALIBRATED agreement strength - never a probability of success.
        signal_strength = min(1.0, abs(score))
        if anomaly:
            signal_strength *= 0.5
        if score > 0.12:
            d = "long"
        elif score < -0.12:
            d = "short"
        else:
            d = "neutral"
        # Conflict (v1.5 spec 4.4): voting families pull in opposite
        # directions - surfaced as a 3-LEVEL gate input, not just a flag.
        # Thresholds are code constants, frozen before OOS evaluation.
        positive = [v for v in families.values() if v > 0]
        negative = [v for v in families.values() if v < 0]
        conflict = False
        conflict_level = "low"
        if positive and negative:
            strong_side = min(max(positive), -min(negative))
            if strong_side >= 0.30:
                conflict = True
                conflict_level = "high"
            elif strong_side >= 0.15:
                conflict = True
                conflict_level = "medium"
        sign = 1.0 if d == "long" else -1.0 if d == "short" else 0.0
        families_agreeing = 0 if sign == 0 else \
            sum(1 for v in families.values() if v * sign > 0 and abs(v) >= 0.10)
        out = {"agent": "aggregator", "symbol": ctx["symbol"], "direction": d,
               # v1.4: the consensus record carries the bar timestamp it was
               # computed on (None in backtest contexts that don't stamp one)
               # - the dashboard anchors the signal arrow to this exact bar.
               "bar_ts": ctx.get("bar_ts"),
               "signal_strength": round(signal_strength, 3),
               # UNCALIBRATED: mirrored legacy key. Do not read as probability.
               "confidence": round(signal_strength, 3),
               "fusion_score": round(score, 3),
               "conflict": conflict,
               "conflict_level": conflict_level,
               "families_agreeing": families_agreeing,
               "quorum_count": families_agreeing,
               "error_count": error_count,
               "abstain_count": len(abstained),
               "anomaly": anomaly, "regime": regime.get("regime", "unknown"),
               "families": families,
               "families_enabled": ("all" if self.enabled_families is None
                                    else sorted(self.enabled_families)),
               "n_voting": len(voting),
               "n_abstained": len(abstained),
               "abstained": abstained}
        self.by_symbol[ctx["symbol"]] = out
        ctx["signal"] = out  # consumed by the risk manager agent
        return out
