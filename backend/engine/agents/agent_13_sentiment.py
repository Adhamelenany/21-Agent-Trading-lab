"""Agent 13/21 - Sentiment (analytical).

Risk-adjusted 20-bar momentum as a market-narrative proxy. This is a
deterministic offline fallback: plug a real news/social API inside
process() to feed live headlines.
"""
import math

from ..base_agent import BaseAgent


class SentimentAgent(BaseAgent):
    id = "sentiment"
    name = "Sentiment Analyst"
    role = "analytical"
    description = "Market-narrative sentiment (offline proxy; news API hook ready)."

    def process(self, ctx):
        f = ctx["features"]
        norm_ret = f["ret20"] / (f["vol20"] * math.sqrt(20) + 1e-12)
        score = math.tanh(norm_ret)
        if score > 0.2:
            d = "long"
        elif score < -0.2:
            d = "short"
        else:
            d = "neutral"
        return {"agent": "sentiment", "direction": d, "strength": round(min(1.0, abs(score)), 3),
                "score": round(score, 3),
                "note": "price-narrative fallback (connect a news API for live sentiment)"}
