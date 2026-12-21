"""Agent 13/21 - Sentiment (analytical).

v1.3: REAL news sentiment. The old agent read the 20-bar risk-adjusted
price return - it was a third momentum analyst with a misleading name,
contributing no independent information (the project's own v1.2 notes
admitted this and the external review flagged it as the worst offender
among the seven analysts).

Now it reads ACTUAL headlines for the symbol (public Yahoo Finance RSS
via engine/data/newsfeed.py: cached, deterministic lexicon scoring, no
API keys) and only falls back to the price proxy when no fresh news is
available. The fallback is EXPLICIT in the output ("source":
"price_fallback", note says NOT real sentiment) so dashboards and
research cannot mistake a momentum reading for market narrative.

Replay/backtest safety: news is not point-in-time historical - scoring
TODAY'S headlines against 5-day-old bars would leak future information.
In replay mode (bars_override) the agent uses the price fallback with an
explicit note instead.
"""
import math

from ..base_agent import BaseAgent
from ..data.newsfeed import NewsFeed


class SentimentAgent(BaseAgent):
    id = "sentiment"
    name = "Sentiment Analyst"
    role = "analytical"
    description = "News-headline sentiment (real RSS headlines; explicit price fallback)."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.news = NewsFeed(config)

    def process(self, ctx):
        # Replay/backtest: using today's headlines on historical bars would
        # leak future information into the test.
        if ctx.get("bars_override"):
            return self._price_fallback(ctx, "replay mode - news excluded to avoid look-ahead")

        heads = self.news.get_headlines(ctx["symbol"])
        if heads:
            sc = NewsFeed.score(heads)
            if sc["n"] >= 3 and (sc["positive"] + sc["negative"]) > 0:
                # Confidence grows with scored headline count (capped) so
                # one lucky word in a single title never dominates the vote.
                conf = min(1.0, sc["n"] / 10.0)
                score = math.tanh(2.5 * sc["avg"]) * conf
                if score > 0.15:
                    d = "long"
                elif score < -0.15:
                    d = "short"
                else:
                    d = "neutral"
                return {"agent": "sentiment", "direction": d,
                        "strength": round(min(1.0, abs(score)), 3),
                        "score": round(score, 3),
                        "source": "news_rss",
                        "n_headlines": sc["n"],
                        "headline_mix": {"positive": sc["positive"],
                                         "negative": sc["negative"],
                                         "neutral": sc["neutral"]},
                        "note": f"{sc['n']} live headlines (Yahoo RSS)"}
            return self._price_fallback(
                ctx, f"news too thin to score ({sc['n']} headlines)")
        return self._price_fallback(ctx, "no fresh news available")

    def _price_fallback(self, ctx, why):
        """Risk-adjusted 20-bar momentum - explicitly labelled as a
        fallback, never presented as market narrative."""
        f = ctx["features"]
        norm_ret = f["ret20"] / (f["vol20"] * math.sqrt(20) + 1e-12)
        score = math.tanh(norm_ret)
        if score > 0.2:
            d = "long"
        elif score < -0.2:
            d = "short"
        else:
            d = "neutral"
        return {"agent": "sentiment", "direction": d,
                "strength": round(min(1.0, abs(score)), 3),
                "score": round(score, 3),
                "source": "price_fallback",
                "note": f"NOT real sentiment ({why}) - risk-adjusted 20-bar momentum"}
