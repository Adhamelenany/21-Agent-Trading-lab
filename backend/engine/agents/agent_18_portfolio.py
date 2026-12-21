"""Agent 18/21 - Portfolio (executive).

Tracks cash, signed positions, realized/unrealized PnL, trade ledger
and the equity curve.

v1.2: positions carry a stop_price anchored at entry (fill price ± the
risk manager's 2-sigma stop_dist). Without an enforced exit the per-trade
risk budget was a sizing fiction: nothing stopped a position from losing
5 sigma after being sized as if 2 sigma were the worst case.
"""
from datetime import datetime, timezone

from ..base_agent import BaseAgent


class PortfolioAgent(BaseAgent):
    id = "portfolio"
    name = "Portfolio"
    role = "executive"
    description = "Cash, positions, PnL, trade ledger and equity curve."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.cash = float(config.initial_capital)
        self.positions = {}     # symbol -> {"qty": signed, "avg": entry price}
        self.trades = []
        self.equity_curve = []
        self.last_price = {}
        self.peak_equity = float(config.initial_capital)
        self.breaker_tripped = False   # drawdown circuit breaker latch

    @property
    def breaker_active(self):
        """True while the drawdown circuit breaker blocks new orders.

        Trips when equity falls config.max_drawdown_pct below its peak;
        releases only after equity recovers half of that drawdown
        (hysteresis, so one bad tick cannot re-arm trading).
        """
        max_dd = float(getattr(self.config, "max_drawdown_pct", 0.10))
        eq = self.equity_value()
        dd = eq / self.peak_equity - 1.0 if self.peak_equity > 0 else 0.0
        if not self.breaker_tripped and dd <= -max_dd:
            self.breaker_tripped = True
        elif self.breaker_tripped and dd >= -max_dd / 2.0:
            self.breaker_tripped = False
        return self.breaker_tripped

    def apply_fill(self, fill):
        sym, side = fill["symbol"], fill["side"]
        qty, price = float(fill["qty"]), float(fill["price"])
        signed = qty if side == "buy" else -qty
        pos = self.positions.setdefault(sym, {"qty": 0.0, "avg": 0.0})
        realized = 0.0
        if pos["qty"] * signed < 0:  # reducing / closing
            closed = min(abs(signed), abs(pos["qty"]))
            realized = (price - pos["avg"]) * closed * (1 if pos["qty"] > 0 else -1)
        stop_dist = float(fill.get("stop_dist") or 0.0)
        new_qty = pos["qty"] + signed
        if pos["qty"] == 0 or pos["qty"] * signed > 0:  # opening / adding
            total = abs(pos["qty"]) + abs(signed)
            pos["avg"] = (pos["avg"] * abs(pos["qty"]) + price * abs(signed)) / total if total else price
            # re-anchor the stop when exposure grows in the same direction
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if signed > 0 else price * (1 + stop_dist)
        elif new_qty != 0 and (new_qty > 0) != (pos["qty"] > 0):  # flipped side
            pos["avg"] = price
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if new_qty > 0 else price * (1 + stop_dist)
            else:
                pos.pop("stop_price", None)
        if abs(new_qty) < 1e-12:
            self.positions.pop(sym, None)
        else:
            pos["qty"] = new_qty
        fee = float(fill.get("commission", 0.0))
        self.cash -= signed * price + fee
        self.trades.append({"symbol": sym, "side": side, "qty": qty,
                            "price": round(price, 6), "commission": round(fee, 4),
                            "realized_pnl": round(realized, 4),
                            "time": fill.get("time")})

    def equity_value(self):
        total = self.cash
        for sym, pos in self.positions.items():
            total += pos["qty"] * self.last_price.get(sym, pos["avg"])
        return total

    @property
    def equity(self):
        return self.equity_value()

    def process(self, ctx):
        sym = ctx["symbol"]
        self.last_price[sym] = float(ctx["bars"]["close"].iloc[-1])
        eq = self.equity_value()
        if eq > self.peak_equity:
            self.peak_equity = eq
        self.equity_curve.append({"t": ctx.get("time"), "equity": round(eq, 2)})
        if len(self.equity_curve) > 3000:
            self.equity_curve = self.equity_curve[-2000:]
        unreal = sum(p["qty"] * (self.last_price.get(s, p["avg"]) - p["avg"])
                     for s, p in self.positions.items())
        return {"agent": "portfolio", "cash": round(self.cash, 2),
                "equity": round(eq, 2), "unrealized_pnl": round(unreal, 2),
                "n_trades": len(self.trades)}

    def positions_list(self):
        out = []
        for s, p in self.positions.items():
            lp = self.last_price.get(s, p["avg"])
            out.append({"symbol": s, "qty": round(p["qty"], 6),
                        "avg_price": round(p["avg"], 6),
                        "stop_price": round(p["stop_price"], 6) if p.get("stop_price") else None,
                        "market_value": round(p["qty"] * lp, 2),
                        "unrealized_pnl": round(p["qty"] * (lp - p["avg"]), 2)})
        return out

    def snapshot_portfolio(self):
        eq = self.equity_value()
        return {"cash": round(self.cash, 2), "equity": round(eq, 2),
                "pnl": round(eq - self.config.initial_capital, 2),
                "positions": self.positions_list(), "trades": self.trades[-50:],
                "equity_curve": self.equity_curve[-400:]}
