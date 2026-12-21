"""Agent 17/21 - Risk Manager (executive).

Turns the consensus signal into a sized order or vetoes it (v1.1):
- per-trade risk sizing: notional = equity * risk_per_trade / stop_dist,
  i.e. a stop-touch adverse move costs at most risk_per_trade of equity;
- confidence scaling, capped by max_position_pct per symbol;
- GROSS exposure cap across all symbols (config.gross_exposure_cap);
- drawdown circuit breaker (config.max_drawdown_pct) via the portfolio;
- one-period VaR proxy and minimum confidence threshold.

v1.3 (R4 - stop horizon): the stop distance is no longer a single-bar
2-sigma. It is now max(sigma*sqrt(H), atr_stop_mult*ATR%) with
H = config.stop_horizon_bars, so the "risk_per_trade lost at the stop"
promise holds over the whole expected HOLD, not one bar - and sizing
automatically shrinks to respect it. Plus MIN HOLDING PERIOD: consensus
flips/reductions cannot churn a position younger than
config.min_holding_bars (stops and the breaker still act immediately).

v1.3 (P2 #5 fix): the gross exposure cap no longer blocks REDUCTIONS.
The old veto refused ANY order when the cap was reached - including the
risk-reducing close/flip the book actually needed, which could trap
exposure at the cap. Reductions (delta opposes the current position)
always pass; only exposure-ADDING orders are clamped/blocked.

Orders are TARGETS, not deltas (v1.2): the risk manager runs BEFORE the
same cycle's pending fill, so a delta order computed here is stale by one
fill by the time it executes. Target orders (signed desired qty) and
close orders (re-derived from the CURRENT position at fill time) are
self-correcting.
"""
import math

from ..base_agent import BaseAgent


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = "Sizes/vetoes orders, enforces horizon stops, flattens on breaker."

    def process(self, ctx):
        sig = ctx.get("signal") or {}
        agents = ctx["agents"]
        pf = agents["portfolio"]
        sym = ctx["symbol"]
        price = float(ctx["bars"]["close"].iloc[-1])
        conf = float(sig.get("confidence", 0.0))
        direction = sig.get("direction", "neutral")
        vol = float(ctx["features"]["vol20"])
        atr_pct = float(ctx["features"].get("atr_pct", 0.0) or 0.0)
        var_1d = pf.equity * vol * 1.65  # ~95% one-period VaR proxy

        if pf.breaker_active:
            # Flatten, don't just gate: a breaker that leaves exposure on is
            # not a breaker. Close this symbol's position (next-bar open).
            pos = pf.positions.get(sym)
            close = None
            if pos and pos.get("qty", 0.0):
                close = {"kind": "close", "symbol": sym,
                         "side": "sell" if pos["qty"] > 0 else "buy",
                         "qty": round(abs(pos["qty"]), 6), "ref_price": price}
            out = {"agent": "risk_manager", "order": close,
                   "reason": "drawdown circuit breaker - flattening position",
                   "var_1d": round(var_1d, 2), "breaker": True}
            ctx["order_result"] = out
            return out

        # Enforced stop-loss: price crossed the stop anchored at entry.
        # (Checked BEFORE the min-holding veto: stops always act.)
        pos = pf.positions.get(sym)
        if pos and pos.get("qty") and pos.get("stop_price"):
            long_hit = pos["qty"] > 0 and price <= pos["stop_price"]
            short_hit = pos["qty"] < 0 and price >= pos["stop_price"]
            if long_hit or short_hit:
                out = {"agent": "risk_manager",
                       "order": {"kind": "close", "symbol": sym,
                                 "side": "sell" if pos["qty"] > 0 else "buy",
                                 "qty": round(abs(pos["qty"]), 6), "ref_price": price},
                       "reason": f"stop-loss hit @ {pos['stop_price']:.6f} (price {price:.6f})",
                       "var_1d": round(var_1d, 2), "breaker": False, "stop": True}
                ctx["order_result"] = out
                return out

        if direction == "neutral" or conf < 0.2:
            out = {"agent": "risk_manager", "order": None,
                   "reason": f"consensus {direction} conf={conf:.2f} below threshold",
                   "var_1d": round(var_1d, 2), "breaker": False}
            ctx["order_result"] = out
            return out

        # Sizing (v1.3): risk budget / HORIZON stop distance (sigma*sqrt(H)
        # with an ATR floor), scaled by confidence, capped per symbol.
        stop_dist = self.config.stop_distance(vol, atr_pct)
        notional = min(pf.equity * self.config.risk_per_trade / stop_dist,
                       pf.equity * self.config.max_position_pct) * conf
        sign = 1.0 if direction == "long" else -1.0
        desired = sign * notional / price
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        delta = desired - current

        # Min holding period (R4): consensus-driven flips/reductions of a
        # position younger than min_holding_bars are vetoed. Stops and the
        # breaker already returned above - they act immediately.
        min_hold = max(int(getattr(self.config, "min_holding_bars", 0)), 0)
        entry_cycle = pf.positions.get(sym, {}).get("entry_cycle")
        if current != 0.0 and entry_cycle is not None and min_hold > 0 \
                and delta * current < 0 \
                and (ctx.get("cycle", 0) - entry_cycle) < min_hold:
            out = {"agent": "risk_manager", "order": None,
                   "reason": f"min holding period: held {ctx.get('cycle', 0) - entry_cycle}"
                             f"/{min_hold} bars - flip/reduce vetoed",
                   "var_1d": round(var_1d, 2), "breaker": False,
                   "min_hold": True}
            ctx["order_result"] = out
            return out

        if abs(delta) * price < pf.equity * 0.005:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "position within tolerance", "var_1d": round(var_1d, 2),
                   "breaker": False}
            ctx["order_result"] = out
            return out

        reducing = delta * current < 0   # v1.3: frees gross exposure
        if not reducing:
            # Gross exposure cap across all symbols (mark at last price).
            gross = sum(abs(p["qty"]) * pf.last_price.get(s, p["avg"])
                        for s, p in pf.positions.items())
            cap = pf.equity * float(getattr(self.config, "gross_exposure_cap", 0.75))
            room = cap - gross
            if room <= pf.equity * 0.005:
                out = {"agent": "risk_manager", "order": None,
                       "reason": f"gross exposure cap reached ({gross / pf.equity:.0%} of equity)",
                       "var_1d": round(var_1d, 2), "breaker": False}
                ctx["order_result"] = out
                return out
            if abs(delta) * price > room:
                delta = (room / (abs(delta) * price)) * delta
        target = current + delta   # signed TARGET position, not a delta
        out = {"agent": "risk_manager",
               "order": {"kind": "target", "symbol": sym,
                         "side": "buy" if delta > 0 else "sell",
                         "qty": round(target, 6), "ref_price": price,
                         "stop_dist": stop_dist},
               "reason": f"{direction} conf={conf:.2f} "
                         f"stop={stop_dist:.2%} (sigma*sqrt(H), H="
                         f"{getattr(self.config, 'stop_horizon_bars', 1)})",
               "var_1d": round(var_1d, 2), "breaker": False}
        ctx["order_result"] = out
        return out
