"""Agent 19/21 - Execution (executive).

Fills queued orders at the NEXT bar's open with slippage and commission,
then updates the portfolio agent (v1.1). Filling at the same close that
produced the signal was lookahead-biased: in reality you cannot trade the
close you just measured. The signal (risk-manager order) is queued at this
bar's close and executed at the open of the following bar.
"""
from ..base_agent import BaseAgent


class ExecutionAgent(BaseAgent):
    id = "execution"
    name = "Order Execution"
    role = "executive"
    description = "Next-bar-open fills with slippage + commission; updates the portfolio."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.pending = {}  # symbol -> queued order (fills at next bar open)

    def process(self, ctx):
        sym = ctx["symbol"]
        result = {"agent": "execution"}

        # 1) Fill the order queued on the previous bar, at THIS bar's open.
        order = self.pending.pop(sym, None)
        if order:
            qty = float(order["qty"])
            price = float(ctx["bars"]["open"].iloc[-1])
            slip = price * self.config.slippage_bps / 10000.0
            fill = price + slip if order["side"] == "buy" else price - slip
            commission = fill * qty * self.config.commission_bps / 10000.0
            rec = {"symbol": order["symbol"], "side": order["side"], "qty": qty,
                   "price": fill, "commission": commission, "time": ctx.get("time")}
            ctx["agents"]["portfolio"].apply_fill(rec)
            result.update({"filled": True, "symbol": order["symbol"],
                           "side": order["side"], "qty": round(qty, 6),
                           "fill_price": round(fill, 6),
                           "commission": round(commission, 4),
                           "fill_bar": "next_open"})
        else:
            result.update({"filled": False, "reason": "no pending order"})

        # 2) Queue (do not fill) the fresh order produced at this bar's close.
        #    If one is already pending for this symbol, keep it: the risk
        #    manager ran on stale positions this cycle and would double-issue.
        res = ctx.get("order_result") or {}
        new_order = res.get("order")
        if sym in self.pending:
            result["queued"] = "pending order kept (skip duplicate)"
        elif new_order:
            self.pending[sym] = new_order
            result["queued"] = True
            result["queued_side"] = new_order["side"]
        else:
            result["queued"] = False
        return result
