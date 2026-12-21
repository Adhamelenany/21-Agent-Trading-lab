"""Agent 19/21 - Execution (executive).

Fills queued orders at the NEXT bar's open with slippage and commission,
then updates the portfolio agent (v1.1). Filling at the same close that
produced the signal was lookahead-biased: in reality you cannot trade the
close you just measured. The signal (risk-manager order) is queued at this
bar's close and executed at the open of the following bar.

v1.2: costs come from the symbol's asset class (crypto/equity/fx) via
config.cost_for instead of one global pair, and the risk manager's
stop_dist travels with the fill so the portfolio can anchor a stop_price.

Orders are reconciled at fill time (v1.2): close orders are re-derived
from the CURRENT position (skip if flat, clamp to its size, side from its
sign) and target orders recompute delta = target - current. Queued orders
are stale by one fill by construction (the risk manager runs before the
same cycle's fill), so filling them blindly once turned a stale stop-close
into an unintended doubled position on the wrong side.

v1.3: fills carry `cycle` (queued cycle + 1 in live) so the portfolio can
track bars-held per round trip (min-holding veto + completed-trade stats).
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
        pf = ctx["agents"]["portfolio"]
        result = {"agent": "execution"}

        # 1) Fill the order queued on the previous bar, at THIS bar's open,
        #    reconciled against the CURRENT position (it may be stale by one
        #    fill - see the risk manager's target-order note).
        order = self.pending.pop(sym, None)
        if order:
            price = float(ctx["bars"]["open"].iloc[-1])
            cur = float(pf.positions.get(sym, {}).get("qty", 0.0))
            kind = order.get("kind", "target")
            if kind == "close":
                if abs(cur) < 1e-12:
                    result.update({"filled": False,
                                   "reason": "stale close order skipped - position already flat"})
                    order = None
                else:
                    side = "sell" if cur > 0 else "buy"
                    qty = abs(cur)
                    stop_dist = None
            else:
                # target order: signed desired position -> delta vs current
                delta = float(order["qty"]) - cur
                if abs(delta) * price < pf.equity * 0.005:
                    result.update({"filled": False,
                                   "reason": "stale target order skipped - position already at target"})
                    order = None
                else:
                    side = "buy" if delta > 0 else "sell"
                    qty = abs(delta)
                    stop_dist = order.get("stop_dist")
            if order:
                commission_bps, slippage_bps = self.config.cost_for(sym)
                slip = price * slippage_bps / 10000.0
                fill = price + slip if side == "buy" else price - slip
                commission = fill * qty * commission_bps / 10000.0
                rec = {"symbol": order["symbol"], "side": side, "qty": qty,
                       "price": fill, "commission": commission, "time": ctx.get("time"),
                       "cycle": ctx.get("cycle"),
                       "stop_dist": stop_dist}
                pf.apply_fill(rec)
                result.update({"filled": True, "symbol": order["symbol"],
                               "side": side, "qty": round(qty, 6),
                               "fill_price": round(fill, 6),
                               "commission": round(commission, 4),
                               "commission_bps": commission_bps,
                               "slippage_bps": slippage_bps,
                               "order_kind": kind,
                               "fill_bar": "next_open"})
        else:
            result.update({"filled": False, "reason": "no pending order"})

        # 2) Queue (do not fill) the fresh order produced at this bar's close.
        #    The newest order always wins: it reflects the freshest position
        #    state, and fill-time reconciliation makes any staleness harmless.
        res = ctx.get("order_result") or {}
        new_order = res.get("order")
        if new_order:
            self.pending[sym] = new_order
            result["queued"] = True
            result["queued_side"] = new_order.get("side")
        else:
            result["queued"] = False
        return result
