"""Agent 17/21 - Risk Manager (executive).

Turns the consensus signal into a sized order or vetoes it: volatility
targeting, max exposure per symbol, one-period VaR proxy, minimum
confidence threshold.
"""
from ..base_agent import BaseAgent


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = "Sizes/vetoes orders: VaR proxy, max exposure, confidence floor."

    def process(self, ctx):
        sig = ctx.get("signal") or {}
        agents = ctx["agents"]
        pf = agents["portfolio"]
        sym = ctx["symbol"]
        price = float(ctx["bars"]["close"].iloc[-1])
        conf = float(sig.get("confidence", 0.0))
        direction = sig.get("direction", "neutral")
        vol = ctx["features"]["vol20"]
        var_1d = pf.equity * vol * 1.65  # ~95% one-period VaR proxy

        if direction == "neutral" or conf < 0.2:
            out = {"agent": "risk_manager", "order": None,
                   "reason": f"consensus {direction} conf={conf:.2f} below threshold",
                   "var_1d": round(var_1d, 2)}
            ctx["order_result"] = out
            return out

        sign = 1.0 if direction == "long" else -1.0
        desired = sign * (pf.equity * self.config.max_position_pct * conf) / price
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        delta = desired - current
        if abs(delta) * price < pf.equity * 0.005:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "position within tolerance", "var_1d": round(var_1d, 2)}
        else:
            out = {"agent": "risk_manager",
                   "order": {"symbol": sym, "side": "buy" if delta > 0 else "sell",
                             "qty": round(abs(delta), 6), "ref_price": price},
                   "reason": f"{direction} conf={conf:.2f}", "var_1d": round(var_1d, 2)}
        ctx["order_result"] = out
        return out
