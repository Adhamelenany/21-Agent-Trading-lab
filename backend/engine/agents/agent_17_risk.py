"""Agent 17/21 - Risk Manager (executive).

Turns the consensus signal into a sized order or vetoes it (v1.1):
- per-trade risk sizing: notional = equity * risk_per_trade / (2*vol),
  i.e. a 2-sigma adverse move costs at most risk_per_trade of equity;
- confidence scaling, capped by max_position_pct per symbol;
- GROSS exposure cap across all symbols (config.gross_exposure_cap);
- drawdown circuit breaker (config.max_drawdown_pct) via the portfolio;
- one-period VaR proxy and minimum confidence threshold.

v1.2: the 2-sigma promise is now ENFORCED -
- every entry order carries stop_dist = 2*vol; the portfolio anchors a
  stop_price at the fill, and this agent emits a full close order when
  price crosses it (the old system sized for a stop it never had);
- when the drawdown breaker trips it no longer just blocks new orders
  while old positions bleed: it queues a full close for this symbol's
  position (all symbols flatten over one cycle).

Orders are TARGETS, not deltas (v1.2): the risk manager runs BEFORE the
same cycle's pending fill, so a delta order computed here is stale by one
fill by the time it executes - a stale stop-close for a position that
flipped meanwhile would open an unintended doubled position on the wrong
side (found by tracing the live ledger). Target orders (signed desired
qty) and close orders (re-derived from the CURRENT position at fill time)
are self-correcting.
"""
from ..base_agent import BaseAgent


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = "Sizes/vetoes orders, enforces stops, flattens on breaker."

    def process(self, ctx):
        sig = ctx.get("signal") or {}
        agents = ctx["agents"]
        pf = agents["portfolio"]
        sym = ctx["symbol"]
        price = float(ctx["bars"]["close"].iloc[-1])
        conf = float(sig.get("confidence", 0.0))
        direction = sig.get("direction", "neutral")
        vol = float(ctx["features"]["vol20"])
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

        # Sizing: risk budget / stop distance (2 sigma), scaled by confidence,
        # never exceeding max_position_pct of equity per symbol.
        stop_dist = max(2.0 * vol, 1e-9)
        notional = min(pf.equity * self.config.risk_per_trade / stop_dist,
                       pf.equity * self.config.max_position_pct) * conf
        sign = 1.0 if direction == "long" else -1.0
        desired = sign * notional / price
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        delta = desired - current
        if abs(delta) * price < pf.equity * 0.005:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "position within tolerance", "var_1d": round(var_1d, 2),
                   "breaker": False}
        else:
            # Gross exposure cap across all symbols (mark at last price).
            gross = sum(abs(p["qty"]) * pf.last_price.get(s, p["avg"])
                        for s, p in pf.positions.items())
            cap = pf.equity * float(getattr(self.config, "gross_exposure_cap", 0.75))
            room = cap - gross
            if room <= pf.equity * 0.005:
                out = {"agent": "risk_manager", "order": None,
                       "reason": f"gross exposure cap reached ({gross / pf.equity:.0%} of equity)",
                       "var_1d": round(var_1d, 2), "breaker": False}
            else:
                if abs(delta) * price > room:
                    delta = (room / (abs(delta) * price)) * delta
                target = current + delta   # signed TARGET position, not a delta
                out = {"agent": "risk_manager",
                       "order": {"kind": "target", "symbol": sym,
                                 "side": "buy" if delta > 0 else "sell",
                                 "qty": round(target, 6), "ref_price": price,
                                 "stop_dist": 2.0 * vol},
                       "reason": f"{direction} conf={conf:.2f} risk={self.config.risk_per_trade:.1%}",
                       "var_1d": round(var_1d, 2), "breaker": False}
        ctx["order_result"] = out
        return out
