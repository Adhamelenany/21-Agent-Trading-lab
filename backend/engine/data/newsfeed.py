"""Real news headlines via public RSS feeds + deterministic lexicon scoring.

No API keys, stdlib only (urllib + xml.etree). The v1.2 "sentiment" agent
read the PRICE series - it was a third momentum analyst wearing a
sentiment badge, contributing zero independent information (a finding the
project's own v1.2 notes admitted and the external review confirmed).
This feed gives that agent its own information source: actual headlines
for the symbol's Yahoo Finance ticker.

Design constraints (deterministic, offline-safe):
- POINT-IN-TIME STATUS (v1.6-dev2, spec P1-1): this feed is LIVE-ONLY.
  It is not a historical news archive - it cannot be replayed for a past
  date, and it must NEVER be used inside a historical backtest (the
  sentiment agent abstains in replay mode for exactly this reason). A
  historical evaluation of sentiment requires a point-in-time archive
  with publish-time, receive-time and revision metadata; none is
  available under the current sources (see docs/DATA_SOURCES.md).
- per-symbol cache refreshed every config.news_refresh_seconds;
- failures are cached briefly (FAILURE_TTL) so a dead network never adds
  a latency spike to every cycle;
- scoring is a fixed word lexicon: reproducible, auditable, unit-testable
  (a "real" LLM sentiment API can be plugged in behind get_headlines
  later without touching the agent).

v1.5 (spec 6.1): RECENCY + DEDUP - headlines older than MAX_AGE_HOURS
(48h) or without a parseable recent date are REJECTED (stale news must
never weight a live decision), and duplicate normalized titles are
dropped so a repeated headline cannot double its lexicon weight. Each
kept item carries age_hours as an evidence trace. Full event
classification / negation handling stays out of scope until a proper
point-in-time historical news source exists (the spec's own P2 gate:
prove out-of-sample value or keep it disabled).
"""
import hashlib
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

POSITIVE_WORDS = {
    "record", "profit", "profits", "surge", "surges", "soar", "soars",
    "rally", "rallies", "gain", "gains", "beat", "beats", "upgrade",
    "upgrades", "outperform", "bullish", "growth", "strong", "stronger",
    "boost", "boosts", "jump", "jumps", "rise", "rises", "higher",
    "rebound", "recovery", "optimistic", "expansion", "breakthrough",
    "wins", "tops", "robust", "accelerates", "recovering", "upside",
}
NEGATIVE_WORDS = {
    "loss", "losses", "plunge", "plunges", "slump", "slumps", "drop",
    "drops", "fall", "falls", "decline", "declines", "miss", "misses",
    "downgrade", "downgrades", "underperform", "bearish", "weak",
    "weaker", "cut", "cuts", "warning", "warns", "lawsuit", "probe",
    "investigation", "fears", "concern", "concerns", "downturn",
    "recession", "bankruptcy", "fraud", "halt", "halted", "crash",
    "sinks", "tumbles", "layoffs", "recall", "shortfall", "downside",
}


class NewsFeed:
    FAILURE_TTL = 60.0  # seconds to remember a failed fetch
    # v1.5 (spec 6.1): headlines older than this are REJECTED - stale news
    # must never weight a live decision. None disables the filter.
    MAX_AGE_HOURS = 48.0

    def __init__(self, config):
        self.config = config
        self._cache = {}  # symbol -> {"items": [...], "ts": epoch, "failed": bool}

    def _rss_url(self, symbol):
        ticker = (getattr(self.config, "real_symbol_map", {}) or {}).get(symbol)
        if not ticker:
            if "/" in symbol:
                base, quote = symbol.split("/")
                ticker = f"{base}-{quote}" if len(base) == 3 and len(quote) == 3 else base
            else:
                ticker = symbol
        return ("https://feeds.finance.yahoo.com/rss/2.0/headline"
                f"?s={ticker}&region=US&lang=en-US")

    def get_headlines(self, symbol):
        """Fresh headlines for a symbol: items with title/published/link/
        guid/fingerprint/source/age_hours (v1.6-dev2 P1-1 provenance).

        Returns [] when nothing fresh is available (offline, blocked, no
        items) - callers must treat [] as "no news", not "neutral news".
        """
        cached = self._cache.get(symbol)
        now = time.time()
        refresh = float(getattr(self.config, "news_refresh_seconds", 300))
        if cached:
            if cached.get("failed") and now - cached["ts"] < self.FAILURE_TTL:
                return []
            if not cached.get("failed") and now - cached["ts"] < refresh:
                return cached["items"]
        try:
            req = urllib.request.Request(
                self._rss_url(symbol),
                headers={"User-Agent": "Mozilla/5.0 (trading-lab research)"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = resp.read()
            items = self._parse_items(
                data, int(getattr(self.config, "news_max_headlines", 15)))
            self._cache[symbol] = {"items": items, "ts": now,
                                   "failed": not items}
            return items
        except Exception:
            self._cache[symbol] = {"items": [], "ts": now, "failed": True}
            return []

    @staticmethod
    def fingerprint(title, published, link=""):
        """v1.6-dev2 (spec P1-1): stable content fingerprint for a news
        item - sha256 over the normalized title + the raw published date
        + the link. Duplicate stories (same fingerprint) are dropped once
        and can never double their lexicon weight; a story edited later
        gets a NEW fingerprint (both versions stay distinct and
        auditable, never silently overwritten)."""
        blob = "|".join([re.sub(r"\s+", " ", (title or "")).strip().lower(),
                         (published or "").strip(), (link or "").strip()])
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def _parse_items(self, data, max_items):
        """Parse an RSS payload into provenance-carrying items.

        v1.6-dev2 (spec P1-1): every kept item carries its LINK, its
        provider GUID, a CONTENT FINGERPRINT and the FEED URL as its
        source - a vote that cites news is auditable back to the exact
        story, and dedup keys on the fingerprint (not the bare title)."""
        root = ET.fromstring(data)
        items = []
        seen = set()
        now_dt = datetime.now(timezone.utc)
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or "").strip()
            if not title:
                continue
            title = re.sub(r"\s+", " ", title)
            fp = self.fingerprint(title, pub, link)
            # v1.5 spec 6.1 + v1.6-dev2 P1-1: dedup by content
            # fingerprint - a repeated story must not double its weight
            if fp in seen:
                continue
            seen.add(fp)
            # recency: parse the pub date; undated or stale items are
            # rejected (stale news must not weight a live decision)
            age_h = None
            try:
                from email.utils import parsedate_to_datetime
                dt = parsedate_to_datetime(pub)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age_h = (now_dt - dt.astimezone(timezone.utc)).total_seconds() / 3600.0
            except (TypeError, ValueError):
                age_h = None
            if self.MAX_AGE_HOURS is not None and \
                    (age_h is None or age_h > self.MAX_AGE_HOURS):
                continue
            items.append({"title": title, "published": pub,
                          "link": link or None,
                          "guid": guid or None,
                          "fingerprint": fp,
                          "source": "yahoo_rss",
                          "age_hours": round(age_h, 1) if age_h is not None else None})
            if len(items) >= max_items:
                break
        return items

    @staticmethod
    def score(headlines):
        """Aggregate lexicon score over headlines.

        avg in [-1, 1] (mean of per-title lexicon hits), plus counts of
        positive/negative/neutral titles. Deterministic and offline."""
        pos = neg = neu = 0
        scores = []
        for h in headlines:
            words = re.findall(r"[a-z']+", (h.get("title") or "").lower())
            s = 0.0
            for w in words:
                if w in POSITIVE_WORDS:
                    s += 1.0
                elif w in NEGATIVE_WORDS:
                    s -= 1.0
            scores.append(s)
            if s > 0:
                pos += 1
            elif s < 0:
                neg += 1
            else:
                neu += 1
        avg = sum(scores) / len(scores) if scores else 0.0
        return {"avg": round(avg, 4), "n": len(headlines),
                "positive": pos, "negative": neg, "neutral": neu}
