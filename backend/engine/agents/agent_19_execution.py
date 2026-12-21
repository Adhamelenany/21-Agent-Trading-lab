"""Agent 19/21 - Execution (executive).

Fills the sized order against the latest bar with slippage and
commission, then updates the portfolio agent.
"""
from ..base_agent import BaseAgent


class ExecutionAgent(BaseAgent):
    id = "execution"
    name = "Order Execution"
    role = "executive"
    description = "Simulated fills with slippage + commission; updates the portfolio."

    def process(self, ctx):
        res = ctx.get("order_result") or {}
        order = res.get("order")
        if not order:
            return {"agent": "execution", "filled": False,
                    "reason": res.get("reason", "no order")}
        qty = float(order["qty"])
        price = float(ctx["bars"]["close"].iloc[-1])
        slip = price * self.config.slippage_bps / 10000.0
        fill = price + slip if order["side"] == "buy" else price - slip
        commission = fill * qty * self.config.commission_bps / 10000.0
        rec = {"symbol": order["symbol"], "side": order["side"], "qty": qty,
               "price": fill, "commission": commission, "time": ctx.get("time")}
        ctx["agents"]["portfolio"].apply_fill(rec)
        return {"agent": "execution", "filled": True, "symbol": order["symbol"],
                "side": order["side"], "qty": round(qty, 6),
                "fill_price": round(fill, 6), "commission": round(commission, 4)}
