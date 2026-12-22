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

v1.3 (Research Integrity Release):
- STRICT next-bar semantics: every queued order carries the timestamp of
  the bar that produced it (signal_ts) and the engine passes the current
  bar's timestamp (bar_ts). If both match, the fill is REFUSED and the
  order stays queued: the old engine ran ~40 cycles per 1-minute candle,
  so an order queued on candle N could be filled at candle N's own open -
  a price that existed BEFORE the signal. With the new-candle guard, a
  fill now only happens on a genuinely NEW candle's open.
- STOP ORDERS PAY THE SPREAD: a stop that triggered intrabar is executed
  as a market order; slippage is multiplied by config.stop_slippage_mult
  (default 2x). Flat slippage on stop fills flattered the risk model.
- Gap handling: when the position's bar OPENED through the stop level
  (stop_gap on the close order), the reason line records it - the fill
  happens at the (worse) next open, honestly reflecting slippage through
  the gap instead of pretending the stop filled at its level.

v1.4: fills carry the engine cycle + bar timestamp so the portfolio can
compute each trade's lifecycle (entry cycle -> exit cycle = duration).
"""
from ..base_agent import BaseAgent


class ExecutionAgent(BaseAgent):
    id = "execution"
    name = "Order Execution"
    role = "executive"
    description = "Next-NEW-candle open fills with slippage + commission; updates the portfolio."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.pending = {}  # symbol -> queued order (fills at next NEW bar open)

    def process(self, ctx):
        sym = ctx["symbol"]
        pf = ctx["agents"]["portfolio"]
        result = {"agent": "execution"}
        bar_ts = ctx.get("bar_ts")

        # 1) Fill the order queued on the previous bar, at THIS bar's open,
        #    reconciled against the CURRENT position (it may be stale by one
        #    fill - see the risk manager's target-order note).
        order = self.pending.pop(sym, None)
        if order:
            sig_ts = order.get("signal_ts")
            if sig_ts is not None and bar_ts is not None and sig_ts == bar_ts:
                # The signal was produced on THIS bar: filling at this bar's
                # open would use a price that existed BEFORE the signal
                # (lookahead). Keep it queued for the next NEW candle.
                self.pending[sym] = order
                result.update({"filled": False,
                               "reason": "signal bar == fill bar - awaiting a NEW candle"})
                order = None
        if order:
            price = float(ctx["bars"]["open"].iloc[-1])
            cur = float(pf.positions.get(sym, {}).get("qty", 0.0))
            kind = order.get("kind", "target")
            is_stop = kind == "close" and bool(order.get("stop"))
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
                if is_stop:
                    slippage_bps = slippage_bps * float(
                        getattr(self.config, "stop_slippage_mult", 2.0))
                slip = price * slippage_bps / 10000.0
                fill = price + slip if side == "buy" else price - slip
                commission = fill * qty * commission_bps / 10000.0
                rec = {"symbol": order["symbol"], "side": side, "qty": qty,
                       "price": fill, "commission": commission, "time": ctx.get("time"),
                       "cycle": ctx.get("cycle"), "bar_ts": ctx.get("bar_ts"),
                       "stop_dist": stop_dist}
                if is_stop and order.get("stop_gap"):
                    rec["note"] = "stop filled after open gapped through the level"
                pf.apply_fill(rec)
                result.update({"filled": True, "symbol": order["symbol"],
                               "side": side, "qty": round(qty, 6),
                               "fill_price": round(fill, 6),
                               "commission": round(commission, 4),
                               "commission_bps": commission_bps,
                               "slippage_bps": slippage_bps,
                               "stop_order": is_stop,
                               "order_kind": kind,
                               "fill_bar": "next_open"})
        elif sym not in self.pending:
            result.update({"filled": False, "reason": "no pending order"})

        # 2) Queue (do not fill) the fresh order produced at this bar's close.
        #    The newest order always wins: it reflects the freshest position
        #    state, and fill-time reconciliation makes any staleness harmless.
        res = ctx.get("order_result") or {}
        new_order = res.get("order")
        if new_order:
            queued = dict(new_order)
            queued["signal_ts"] = bar_ts
            self.pending[sym] = queued
            result["queued"] = True
            result["queued_side"] = new_order.get("side")
        else:
            result["queued"] = False
        return result
