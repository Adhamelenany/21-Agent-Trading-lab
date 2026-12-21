"""Agent 14/21 - Anomaly Detection (analytical).

Flags abnormal one-bar returns (|z| > 3.5 vs rolling volatility). When
an anomaly is flagged the aggregator halves its confidence.
"""
from ..base_agent import BaseAgent


class AnomalyAgent(BaseAgent):
    id = "anomaly"
    name = "Anomaly Detection"
    role = "analytical"
    description = "Statistical anomaly detection on returns; dampens confidence."
    hypothesis = "Bars whose return exceeds 3.5 rolling-vol sigmas are data-quality/liquidity events, not tradeable edges - signals formed on them should be trusted half as much."

    def process(self, ctx):
        f = ctx["features"]
        z1 = f["ret1"] / (f["vol20"] + 1e-12)
        anom = abs(z1) > 3.5
        return {"agent": "anomaly", "direction": "neutral", "strength": 0.0,
                "anomaly": bool(anom), "z": round(z1, 2),
                "note": "abnormal return flagged - confidence halved" if anom else "no anomaly"}
