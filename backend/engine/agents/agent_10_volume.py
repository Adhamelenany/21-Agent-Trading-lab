"""Agent 10/21 - Volume (analytical).

Confirms (or rejects) price moves with OBV slope and VWAP deviation.
"""
from ..base_agent import BaseAgent


class VolumeAgent(BaseAgent):
    id = "volume"
    name = "Volume Analyst"
    role = "analytical"
    description = "Volume/price confirmation via OBV slope and VWAP deviation."

    def process(self, ctx):
        f = ctx["features"]
        if f["vwap"] <= 0:
            return {"agent": "volume", "direction": "neutral", "strength": 0.0,
                    "note": "VWAP unavailable"}
        dev = f["close"] / f["vwap"] - 1.0
        obv_up = f["obv_slope"] > 0
        above = dev > 0
        if obv_up and above:
            d, s = "long", min(1.0, abs(dev) * 40)
        elif (not obv_up) and (not above):
            d, s = "short", min(1.0, abs(dev) * 40)
        else:
            d, s = "neutral", 0.0
        return {"agent": "volume", "direction": d, "strength": round(s, 3),
                "note": f"OBV slope {f['obv_slope']:.0f}, VWAP dev {dev:.2%}"}
