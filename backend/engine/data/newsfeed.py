"""Real news headlines for the sentiment agent (v1.3, P2 data sources).

Fetches public RSS headlines per symbol (Yahoo Finance RSS by default)
with urllib + xml.etree only - no new dependency, graceful offline
failure. Headlines are cached for config.news_refresh_seconds and scored
with a small finance lexicon: score in [-1, 1], direction thresholds
+/-0.15. When headlines are unavailable (offline, rate-limited) the feed
reports available=False and the sentiment agent falls back to its
deterministic price proxy instead of failing.
"""
import math
import re
import time
import urllib.request
import xml.etree.ElementTree as ET

POSITIVE = ("beat", "beats", "surge", "surges", "upgrade", "upgrades", "record",
            "growth", "profit", "rally", "strong", "gains", "buy", "outperform",
            "soar", "soars", "jump", "jumps", "raise", "raised", "top estimate",
            "bullish", "dividend", "expands", "approval")
NEGATIVE = ("miss", "misses", "plunge", "plunges", "downgrade", "downgrades",
            "lawsuit", "recall", "weak", "loss", "losses", "sell", "selloff",
            "cut", "cuts", "warn", "warns", "probe", "fraud", "bearish",
            "layoff", "layoffs", "tumbles", "slides", "drop", "drops", "slump",
            "halt", "investigation", "default", "bankruptcy")

_WORD = re.compile(r"[a-z]+")


def score_headlines(titles):
    """Lexicon sentiment score in [-1, 1] for a list of headline strings."""
    pos = neg = 0
    for title in titles:
        words = set(_WORD.findall(str(title).lower()))
        pos += sum(1 for w in POSITIVE if w in words)
        neg += sum(1 for w in NEGATIVE if w in words)
    total = pos + neg
    if total == 0:
        return 0.0, 0
    return (pos - neg) / total, total


class NewsFeed:
    def __init__(self, config):
        self.config = config
        self.refresh = float(getattr(config, "news_refresh_seconds", 300.0))
        self._cache = {}   # symbol -> {"titles": [...], "ts": epoch}

    def _url(self, symbol):
        ticker = self.config.real_symbol_map.get(symbol, symbol.replace("/", ""))
        return ("https://feeds.finance.yahoo.com/rss/2.0/headline"
                f"?s={ticker}&region=US&lang=en-US")

    def _fetch(self, symbol):
        req = urllib.request.Request(
            self._url(symbol),
            headers={"User-Agent": "Mozilla/5.0 (quant-lab; research)"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read()
        root = ET.fromstring(data)
        titles = []
        for item in root.iter("item"):
            title = item.findtext("title")
            if title:
                titles.append(title.strip())
        return titles

    def headlines(self, symbol, limit=10):
        """Public API: dict with available/n/score/direction/headlines.

        Never raises: any network/parse problem returns available=False so
        the sentiment agent can fall back to the price proxy.
        """
        try:
            cached = self._cache.get(symbol)
            now = time.time()
            if cached is None or now - cached["ts"] > self.refresh:
                titles = self._fetch(symbol)[:20]
                cached = {"titles": titles, "ts": now}
                self._cache[symbol] = cached
            titles = cached["titles"][:limit]
            if not titles:
                return {"available": False, "reason": "no headlines returned",
                        "n": 0, "score": None, "direction": "neutral", "headlines": []}
            score, hits = score_headlines(titles)
            if score > 0.15:
                d = "long"
            elif score < -0.15:
                d = "short"
            else:
                d = "neutral"
            return {"available": True, "n": len(titles), "hits": hits,
                    "score": round(score, 3), "direction": d,
                    "headlines": titles}
        except Exception as exc:   # offline / blocked / parse error -> fallback
            return {"available": False, "reason": f"{type(exc).__name__}: {exc}",
                    "n": 0, "score": None, "direction": "neutral", "headlines": []}
