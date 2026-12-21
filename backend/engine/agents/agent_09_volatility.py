"""Agent 09/21 - Volatility (analytical).

Bollinger squeeze/breakout logic + ATR-based risk note.
"""
from ..base_agent import BaseAgent


class VolatilityAgent(BaseAgent):
    id = "volatility"
    name = "Volatility Analyst"
    role = "analytical"
    description = "Bollinger squeeze and band-stretch signals with ATR context."
    hypothesis = "Bollinger width is mean-reverting: compressions resolve in breakouts (direction = side of mid), extreme band stretches snap back."

    def process(self, ctx):
        f = ctx["features"]
        if f["bb_width_pct"] < 0.15:
            d, s, note = ("long" if f["close"] > f["bb_mid"] else "short"), 0.5, \
                "Bollinger squeeze - breakout setup"
        elif f["close"] < f["bb_lower"]:
            d, s, note = "long", 0.6, "Price below lower band (stretch)"
        elif f["close"] > f["bb_upper"]:
            d, s, note = "short", 0.6, "Price above upper band (stretch)"
        else:
            d, s, note = "neutral", 0.0, "Price inside bands"
        if f["atr_pct"] > 0.02:
            note += f"; high ATR {f['atr_pct']:.2%} - reduce size"
        self.remember_vote(ctx, d, s)
        return {"agent": "volatility", "direction": d, "strength": round(s, 3), "note": note}
