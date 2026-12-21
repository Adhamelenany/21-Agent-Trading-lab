"""Agent 09/21 - Volatility (analytical).

v1.3: breakout-ONLY logic. The old version mixed two OPPOSITE strategies
in one agent (review finding): at a squeeze it bet on a direction from
the price's side of the mid band (a breakout bet with NO confirmation),
and outside the bands it bet on a rebound (mean reversion - duplicating
agent_12's job). Now:
- squeeze (compressed width percentile): NEUTRAL, explicit "awaiting a
  confirmed breakout" note - a compressed band says nothing about
  direction;
- a directional signal requires price to CLOSE outside a band WHILE the
  width percentile is expanding (confirmed breakout), in the breakout's
  direction;
- ATR context note unchanged.

v1.4 (review Section 5 + Table 4 agent 09): the agent reports the
volatility LEVEL and its risk implication as evidence ("present its
effect on risk, not a default direction"); abstains when Bollinger
history is too short.
"""
from ..base_agent import BaseAgent


class VolatilityAgent(BaseAgent):
    id = "volatility"
    name = "Volatility Analyst"
    role = "analytical"
    horizon = "intraday"
    invalidation = "Close back inside the bands, or width percentile stops expanding"
    description = "Confirmed Bollinger breakouts with ATR risk context (breakout-only)."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not val.get("bb"):
            return {"agent": "volatility", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": "insufficient history for Bollinger bands",
                    "evidence": []}
        evidence = [{"metric": "bb_width_pct", "value": f["bb_width_pct"]},
                    {"metric": "atr_pct", "value": f["atr_pct"]}]
        if f["bb_width_pct"] < 0.15:
            d, s, note = "neutral", 0.0, \
                "Bollinger squeeze - volatility setup, awaiting a CONFIRMED breakout (no direction bet)"
        elif f["close"] > f["bb_upper"] and f["bb_width_pct"] > 0.6:
            d, s = "long", min(1.0, 0.4 + f["bb_width_pct"] * 0.4)
            note = (f"Confirmed upside breakout (close {f['close']:.4f} > upper band, "
                    f"width pct {f['bb_width_pct']:.2f})")
        elif f["close"] < f["bb_lower"] and f["bb_width_pct"] > 0.6:
            d, s = "short", min(1.0, 0.4 + f["bb_width_pct"] * 0.4)
            note = (f"Confirmed downside breakout (close {f['close']:.4f} < lower band, "
                    f"width pct {f['bb_width_pct']:.2f})")
        else:
            d, s, note = "neutral", 0.0, "Inside bands - no confirmed breakout"
        if f["atr_pct"] > 0.02:
            note += f"; high ATR {f['atr_pct']:.2%} - reduce size"
        return {"agent": "volatility", "direction": d, "strength": round(s, 3),
                "note": note, "evidence": evidence}
