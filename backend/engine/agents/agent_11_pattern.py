"""Agent 11/21 - Candlestick Pattern (analytical).

Detects engulfing / hammer patterns on the last two candles and
60-bar breakout of highs/lows.

v1.4 (review Section 5): every detected pattern is listed as evidence
(all candidates, not just the strongest), with explicit invalidation.

v1.5 (spec 6.9/T25): the strongest bullish and bearish patterns TYING at
the same strength is a documented tie - the agent ABSTAINS instead of
letting list order pick a winner.
"""
from ..base_agent import BaseAgent


class PatternAgent(BaseAgent):
    id = "pattern"
    name = "Pattern Analyst"
    role = "analytical"
    horizon = "intraday"
    invalidation = "The pattern's candle low/high is broken before follow-through"
    description = "Candlestick patterns and support/resistance breakouts."

    def process(self, ctx):
        df = ctx["bars"]
        c1, o1 = float(df["close"].iloc[-1]), float(df["open"].iloc[-1])
        c2, o2 = float(df["close"].iloc[-2]), float(df["open"].iloc[-2])
        body1 = abs(c1 - o1)
        found = []
        if c1 > o1 and c2 < o2 and c1 > o2 and o1 < c2:
            found.append(("long", 0.7, "Bullish engulfing"))
        if c1 < o1 and c2 > o2 and c1 < o2 and o1 > c2:
            found.append(("short", 0.7, "Bearish engulfing"))
        lower_wick = min(o1, c1) - float(df["low"].iloc[-1])
        if c1 > o1 and lower_wick > 2 * body1:
            found.append(("long", 0.5, "Hammer"))
        hi60 = float(df["high"].iloc[-61:-1].max()) if len(df) > 61 else None
        lo60 = float(df["low"].iloc[-61:-1].min()) if len(df) > 61 else None
        if hi60 is not None and c1 > hi60:
            found.append(("long", 0.6, "Breakout above 60-bar high"))
        if lo60 is not None and c1 < lo60:
            found.append(("short", 0.6, "Breakdown below 60-bar low"))
        if not found:
            return {"agent": "pattern", "direction": "neutral", "strength": 0.0,
                    "note": "No pattern detected", "evidence": []}
        # v1.5 (spec 6.9/T25): the strongest bullish and bearish patterns
        # tying at the same strength is a documented TIE - abstain instead
        # of letting list order pick a winner.
        best_long = max([w for dd, w, _ in found if dd == "long"], default=0.0)
        best_short = max([w for dd, w, _ in found if dd == "short"], default=0.0)
        if best_long > 0 and best_short > 0 and best_long == best_short:
            return {"agent": "pattern", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": f"pattern tie at strength {best_long:.2f} - "
                                      "list order must not decide",
                    "evidence": [{"metric": "pattern", "value": name, "strength": w}
                                 for _, w, name in found]}
        d, s, note = max(found, key=lambda x: x[1])
        evidence = [{"metric": "pattern", "value": name, "strength": weight}
                    for _, weight, name in found]
        return {"agent": "pattern", "direction": d, "strength": s,
                "note": note, "evidence": evidence}
