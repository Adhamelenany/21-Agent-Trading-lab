"""Agent 08/21 - Momentum (analytical).

v1.3: Stochastic no longer injects a CONTRARIAN direction into the vote.
The old score added (50 - stoch) * 0.3: an overbought reading PUSHED the
score toward short INSIDE a momentum agent - mixing trend-following and
mean-reversion logic in one untested weight (review finding). Now RSI and
the MACD histogram carry the direction; Stochastic only TRIMS strength
when the move is statistically extended (overbought long / oversold
short), and says so explicitly in the note.
"""
from ..base_agent import BaseAgent


class MomentumAgent(BaseAgent):
    id = "momentum"
    name = "Momentum Analyst"
    role = "analytical"
    description = "Scores momentum via RSI and MACD; Stochastic only trims extension."

    def process(self, ctx):
        f = ctx["features"]
        score = 0.0
        score += 0.5 * (1 if f["macd_hist"] > 0 else -1 if f["macd_hist"] < 0 else 0)
        score += (f["rsi"] - 50) / 50.0 * 0.6
        strength = min(1.0, abs(score))
        note = f"RSI={f['rsi']:.1f}, MACD hist={f['macd_hist']:.5f}"
        if score > 0.15:
            d = "long"
            if f["stoch"] > 80:  # extended, not a reversal signal: trim only
                strength *= 0.7
                note += f", Stoch={f['stoch']:.1f} overbought - strength trimmed"
        elif score < -0.15:
            d = "short"
            if f["stoch"] < 20:
                strength *= 0.7
                note += f", Stoch={f['stoch']:.1f} oversold - strength trimmed"
        else:
            d = "neutral"
        return {"agent": "momentum", "direction": d,
                "strength": round(strength, 3), "note": note}
