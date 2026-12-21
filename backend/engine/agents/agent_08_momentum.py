"""Agent 08/21 - Momentum (analytical).

Weighted vote of RSI, MACD histogram and Stochastic.
"""
from ..base_agent import BaseAgent


class MomentumAgent(BaseAgent):
    id = "momentum"
    name = "Momentum Analyst"
    role = "analytical"
    description = "Scores momentum via RSI, MACD histogram and Stochastic."
    hypothesis = "Recent-return persistence (MACD histogram sign, RSI vs 50) continues for a few bars before mean-reverting; stoch acts as a tie-breaker."

    def process(self, ctx):
        f = ctx["features"]
        score = 0.0
        score += 0.5 * (1 if f["macd_hist"] > 0 else -1 if f["macd_hist"] < 0 else 0)
        score += (f["rsi"] - 50) / 50.0 * 0.6
        score += (50 - f["stoch"]) / 50.0 * 0.3
        if score > 0.15:
            d = "long"
        elif score < -0.15:
            d = "short"
        else:
            d = "neutral"
        self.remember_vote(ctx, d, min(1.0, abs(score)))
        return {"agent": "momentum", "direction": d, "strength": round(min(1.0, abs(score)), 3),
                "note": f"RSI={f['rsi']:.1f}, MACD hist={f['macd_hist']:.5f}, Stoch={f['stoch']:.1f}"}
