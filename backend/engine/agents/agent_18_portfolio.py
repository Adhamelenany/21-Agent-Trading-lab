"""Agent 18/21 - Portfolio (executive).

Tracks cash, signed positions, realized/unrealized PnL, trade ledger
and the equity curve.

v1.2: positions carry a stop_price anchored at entry (fill price +/- the
risk manager's stop_dist). Without an enforced exit the per-trade risk
budget was a sizing fiction: nothing stopped a position from losing
5 sigma after being sized as if 2 sigma were the worst case.

v1.3 (P2 #6 - completed-trade metrics): the fill ledger alone cannot
answer "what fraction of COMPLETED trades won, net of costs?" - wins
were counted per reducing fill and entry commissions were never charged
against them. Positions now accumulate commissions and realized PnL from
open to full close, and every full close emits a ROUND TRIP
(entry/closed cycle, bars held, gross PnL, commissions, NET PnL) into
`round_trips`. Reporting uses round trips for win rate / profit factor.
Each full close also publishes `trade.closed` on the bus so every
analytical agent grades its own vote against the outcome (research
memory). Positions additionally track entry_cycle (min-holding veto).
"""
from datetime import datetime, timezone

from ..base_agent import BaseAgent


class PortfolioAgent(BaseAgent):
    id = "portfolio"
    name = "Portfolio"
    role = "executive"
    description = "Cash, positions, PnL, trade ledger, round trips, equity curve."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.cash = float(config.initial_capital)
        self.positions = {}     # symbol -> {"qty": signed, "avg": entry price, ...}
        self.trades = []        # per-fill ledger (backward compatible)
        self.round_trips = []   # v1.3: completed trades, net of costs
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
        fee = float(fill.get("commission", 0.0))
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
            if pos["qty"] == 0:   # fresh open: reset the round-trip accumulators
                pos["realized_acc"] = 0.0
                pos["commissions_acc"] = 0.0
                pos["entry_cycle"] = fill.get("cycle")
            # re-anchor the stop when exposure grows in the same direction
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if signed > 0 else price * (1 + stop_dist)
        elif new_qty != 0 and (new_qty > 0) != (pos["qty"] > 0):  # flipped side
            pos["avg"] = price
            pos["realized_acc"] = pos.get("realized_acc", 0.0)
            pos["commissions_acc"] = pos.get("commissions_acc", 0.0)
            pos["entry_cycle"] = fill.get("cycle")
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if new_qty > 0 else price * (1 + stop_dist)
            else:
                pos.pop("stop_price", None)
        # accumulate round-trip economics over the whole life of the position
        pos["realized_acc"] = pos.get("realized_acc", 0.0) + realized
        pos["commissions_acc"] = pos.get("commissions_acc", 0.0) + fee
        if abs(new_qty) < 1e-12:
            self._emit_round_trip(sym, pos, fill)
            self.positions.pop(sym, None)
        else:
            pos["qty"] = new_qty
        self.cash -= signed * price + fee
        self.trades.append({"symbol": sym, "side": side, "qty": qty,
                            "price": round(price, 6), "commission": round(fee, 4),
                            "realized_pnl": round(realized, 4),
                            "time": fill.get("time")})

    def _emit_round_trip(self, sym, pos, fill):
        """v1.3: a position fully closed -> one completed trade, net of ALL
        commissions paid over its life (entries + adds + exits)."""
        gross = pos.get("realized_acc", 0.0)
        commissions = pos.get("commissions_acc", 0.0)
        entry_cycle = pos.get("entry_cycle")
        closed_cycle = fill.get("cycle")
        rt = {"symbol": sym,
              "opened_cycle": entry_cycle,
              "closed_cycle": closed_cycle,
              "bars_held": (closed_cycle - entry_cycle) if (entry_cycle is not None
                                                            and closed_cycle is not None) else None,
              "gross_pnl": round(gross, 4),
              "commissions": round(commissions, 4),
              "net_pnl": round(gross - commissions, 4),
              "time": fill.get("time")}
        self.round_trips.append(rt)
        if len(self.round_trips) > 1000:
            self.round_trips = self.round_trips[-500:]
        if self.bus is not None:
            self.bus.publish("trade.closed", rt)   # agents grade their own votes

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
                "n_trades": len(self.trades),
                "n_round_trips": len(self.round_trips)}

    def positions_list(self):
        out = []
        for s, p in self.positions.items():
            lp = self.last_price.get(s, p["avg"])
            out.append({"symbol": s, "qty": round(p["qty"], 6),
                        "avg_price": round(p["avg"], 6),
                        "stop_price": round(p["stop_price"], 6) if p.get("stop_price") else None,
                        "entry_cycle": p.get("entry_cycle"),
                        "market_value": round(p["qty"] * lp, 2),
                        "unrealized_pnl": round(p["qty"] * (lp - p["avg"]), 2)})
        return out

    def snapshot_portfolio(self):
        eq = self.equity_value()
        return {"cash": round(self.cash, 2), "equity": round(eq, 2),
                "pnl": round(eq - self.config.initial_capital, 2),
                "positions": self.positions_list(), "trades": self.trades[-50:],
                "round_trips": self.round_trips[-50:],
                "equity_curve": self.equity_curve[-400:]}
