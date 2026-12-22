"""Agent 10/21 - Volume (analytical).

Confirms (or rejects) price moves with OBV slope and VWAP deviation.

v1.4 (review Section 5 + Section 9.1): abstains when the session-anchored
VWAP is unavailable or OBV history is too short, and reports the volume
type so tick volume is never read as base volume.

v1.5 (spec 6.6 / T26): the quality gate's volume_missing flag and a zero
session VWAP both force an explicit ABSTAIN - the old code ZeroDivision-
Errored on missing volume (a silent crash the review flagged) and treated
tick volume like traded volume. Tick activity stays a relative,
source-period-specific activity measure - never real traded flow.
"""
from ..base_agent import BaseAgent


class VolumeAgent(BaseAgent):
    id = "volume"
    name = "Volume Analyst"
    role = "analytical"
    horizon = "intraday"
    invalidation = "OBV slope flips sign against the vote"
    description = "Volume/price confirmation via OBV slope and session VWAP deviation."

    def process(self, ctx):
        f = ctx["features"]
        val = ctx.get("feature_validity", {})
        vtype = self.config.volume_type_for(ctx["symbol"])
        dq = ctx.get("data_quality") or {}
        volume_degraded = "volume_missing" in (dq.get("reason_codes") or [])
        # T26/spec 6.9: zero/missing volume drives the session VWAP to 0 -
        # a structurally invalid value that used to ZeroDivisionError here.
        if not (val.get("vwap") and val.get("obv_slope")) or volume_degraded \
                or f.get("vwap", 0.0) <= 0:
            why = "VWAP/OBV unavailable for this session" if not (
                val.get("vwap") and val.get("obv_slope")) else \
                "volume data missing/corrupted (quality gate) - flow vote abstains"
            return {"agent": "volume", "direction": "abstain", "strength": 0.0,
                    "abstain_reason": why,
                    "volume_type": vtype, "evidence": []}
        dev = f["close"] / f["vwap"] - 1.0
        obv_up = f["obv_slope"] > 0
        above = dev > 0
        evidence = [{"metric": "obv_slope", "value": f["obv_slope"]},
                    {"metric": "vwap_dev", "value": round(dev, 6)},
                    {"metric": "volume_type", "value": vtype}]
        if obv_up and above:
            d, s = "long", min(1.0, abs(dev) * 40)
        elif (not obv_up) and (not above):
            d, s = "short", min(1.0, abs(dev) * 40)
        else:
            d, s = "neutral", 0.0
        return {"agent": "volume", "direction": d, "strength": round(s, 3),
                "note": f"OBV slope {f['obv_slope']:.0f}, VWAP dev {dev:.2%}, volume={vtype}",
                "volume_type": vtype, "evidence": evidence}
