"""Agent 13/21 - Sentiment (analytical).

v1.3 (P2 #4): REAL news analysis first - the data feed attaches cached
RSS headlines (Yahoo Finance) and this agent scores them with a finance
lexicon. The old behaviour (20-bar price momentum as a "narrative
proxy") is kept ONLY as a deterministic offline fallback when no
headlines are available, and the output states clearly which path ran -
the dashboard note no longer pretends price momentum is sentiment.
"""
from ..base_agent import BaseAgent


class SentimentAgent(BaseAgent):
    id = "sentiment"
    name = "Sentiment Analyst"
    role = "analytical"
    description = "News-headline sentiment (real RSS feed) with price-proxy fallback."
    hypothesis = "News tone (lexicon score over fresh headlines) leads intraday price direction; when no headlines exist, risk-adjusted 20-bar price momentum is a weak proxy."

    def process(self, ctx):
        news = ctx.get("news")
        if news and news.get("available") and news.get("n", 0) > 0 \
                and news.get("score") is not None:
            score = float(news["score"])
            d = news.get("direction", "neutral")
            self.remember_vote(ctx, d, min(1.0, abs(score)))
            return {"agent": "sentiment", "direction": d,
                    "strength": round(min(1.0, abs(score)), 3),
                    "score": round(score, 3),
                    "note": f"news: {news['n']} headlines, lexicon score {score:+.2f} "
                            f"({news.get('hits', 0)} keyword hits)",
                    "headlines": news.get("headlines", [])[:3]}

        # offline fallback: risk-adjusted 20-bar momentum (NOT real sentiment)
        import math
        f = ctx["features"]
        norm_ret = f["ret20"] / (f["vol20"] * math.sqrt(20) + 1e-12)
        score = math.tanh(norm_ret)
        if score > 0.2:
            d = "long"
        elif score < -0.2:
            d = "short"
        else:
            d = "neutral"
        self.remember_vote(ctx, d, min(1.0, abs(score)))
        return {"agent": "sentiment", "direction": d, "strength": round(min(1.0, abs(score)), 3),
                "score": round(score, 3),
                "note": "price-momentum FALLBACK (no news available: "
                        f"{(news or {}).get('reason', 'news feed disabled')})"}
