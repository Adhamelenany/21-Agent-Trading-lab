"""Agent 13/21 - Sentiment (analytical).

v1.3: REAL news sentiment. The old agent read the 20-bar risk-adjusted
price return - it was a third momentum analyst with a misleading name,
contributing no independent information (the project's own v1.2 notes
admitted this and the external review flagged it as the worst offender
among the seven analysts).

Now it reads ACTUAL headlines for the symbol (public Yahoo Finance RSS
via engine/data/newsfeed.py: cached, deterministic lexicon scoring, no
API keys).

Replay/backtest safety: news is not point-in-time historical - scoring
TODAY'S headlines against 5-day-old bars would leak future information.
In replay mode (bars_override) the agent ABSTAINS.

v1.4 (review Section 5 + Section 12): without a real, timestamped news
source the agent ABSTAINS with an explicit abstain_reason instead of
dressing a price return up as market narrative - the review's own
recommendation (Table 4, agent 13: "otherwise it abstains from voting").
"""
import math

from ..base_agent import BaseAgent
from ..data.newsfeed import NewsFeed


class SentimentAgent(BaseAgent):
    id = "sentiment"
    name = "Sentiment Analyst"
    role = "analytical"
    horizon = "event"
    invalidation = "The headline mix flips against the vote, or the event proves stale"
    description = "News-headline sentiment (real RSS headlines; explicit abstention)."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.news = NewsFeed(config)

    def process(self, ctx):
        # Replay/backtest: using today's headlines on historical bars would
        # leak future information into the test.
        if ctx.get("bars_override"):
            return self._abstain("replay mode - news is not point-in-time historical")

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
                        "note": f"{sc['n']} live headlines (Yahoo RSS)",
                        "evidence": [{"metric": "n_headlines", "value": sc["n"]},
                                     {"metric": "avg_sentiment", "value": sc["avg"]},
                                     {"metric": "headline_mix",
                                      "value": f"+{sc['positive']}/-{sc['negative']}"},
                                     # v1.6-dev2 (P1-1): auditable
                                     # provenance - the exact story
                                     # fingerprints behind the vote
                                     {"metric": "headline_fingerprints",
                                      "value": [h.get("fingerprint") for h in heads]}]}
            return self._abstain(f"news too thin to score ({sc['n']} headlines)")
        return self._abstain("no fresh news available")

    def _abstain(self, why):
        """The review's own recommendation: without a real, timestamped
        information source the agent must NOT vote - and must NOT dress a
        price return up as market narrative either."""
        return {"agent": "sentiment", "direction": "abstain", "strength": 0.0,
                "abstain_reason": why,
                "source": "none",
                "note": f"NOT sentiment - abstaining ({why})",
                "evidence": []}
