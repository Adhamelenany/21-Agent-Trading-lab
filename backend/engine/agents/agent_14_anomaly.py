"""Agent 14/21 - Anomaly Detection (analytical).

Flags abnormal one-bar returns (|z| > 3.5 vs rolling volatility).

v1.4 (review Table 4, agent 14's target responsibility - "distinguish a
data anomaly from a genuine market shock, and specify the event type,
severity and impact instead of mechanically halving confidence every
time"): the agent now separates a DATA anomaly (an impossible return for
the bar's own range - a feed problem) from a MARKET SHOCK (a huge return
with a matching candle range). Only a market shock halves the fusion
strength; a data anomaly is routed to the data-quality gate instead.
Abstains when the volatility history is too short.
"""
from ..base_agent import BaseAgent


class AnomalyAgent(BaseAgent):
    id = "anomaly"
    name = "Anomaly Detection"
    role = "analytical"
    description = "Data-vs-shock anomaly detection; dampens confidence on shocks only."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        if not val.get("vol20"):
            return {"agent": "anomaly", "direction": "abstain", "strength": 0.0,
                    "anomaly": False, "anomaly_type": "none",
                    "abstain_reason": "insufficient history for vol20",
                    "note": "cannot score anomaly without vol history",
                    "evidence": []}
        z1 = f["ret1"] / (f["vol20"] + 1e-12)
        anom = abs(z1) > 3.5
        if not anom:
            return {"agent": "anomaly", "direction": "abstain", "strength": 0.0,
                    "anomaly": False, "anomaly_type": "none",
                    "confidence_damp": False, "z": round(z1, 2),
                    "note": "no anomaly",
                    "evidence": [{"metric": "z1", "value": round(z1, 2)}]}
        # A shock that the bar structure itself contradicts (|z| huge but
        # the OHLC range is ordinary) is a DATA event, not a market one:
        # data problems are the data-quality gate's job, not a confidence cut.
        bar = ctx["bars"].iloc[-1]
        rng = (float(bar["high"]) - float(bar["low"])) / max(float(bar["close"]), 1e-9)
        evidence = [{"metric": "z1", "value": round(z1, 2)},
                    {"metric": "bar_range_pct", "value": round(rng, 6)},
                    {"metric": "vol20", "value": f["vol20"]}]
        if rng < 2.0 * f["vol20"]:
            a_type, note, damp = "data", \
                "impossible return for the bar's range - likely a data event (routed to the quality gate)", False
        else:
            a_type, note, damp = "market_shock", \
                "market shock flagged - confidence halved", True
        return {"agent": "anomaly", "direction": "neutral", "strength": 0.0,
                "anomaly": True, "anomaly_type": a_type,
                "confidence_damp": damp,
                "z": round(z1, 2), "note": note, "evidence": evidence}
