"""Agent 18/21 - Portfolio (executive).

Tracks cash, signed positions, realized/unrealized PnL, trade ledger
and the equity curve.

v1.2: positions carry a stop_price anchored at entry (fill price ± the
risk manager's 2-sigma stop_dist). Without an enforced exit the per-trade
risk budget was a sizing fiction: nothing stopped a position from losing
5 sigma after being sized as if 2 sigma were the worst case.

v1.3 (Research Integrity Release):
- mark_to_market(): run_cycle re-prices EVERY position at the freshest
  closes BEFORE the risk stage runs. The old execution order
  (risk -> execution -> portfolio) let the risk manager compute equity,
  VaR, the exposure cap and the drawdown breaker against cycle-N-1
  prices: a sharp drop in the current bar went undetected while new
  exposure was being added.
- ONE equity point per cycle: process() deduplicates on the cycle key.
  The old code appended a point per SYMBOL per cycle - three
  duplicate-timestamped points per bar - and compute_metrics treated
  them as evenly spaced returns, corrupting Sharpe/volatility.

v1.4 (review Sections 7.2 + 8.1 - trade lifecycle):
- UNIFIED TRADE ID: every position carries trade_id, entry_time and
  entry_cycle; the closing fill's ledger record carries the whole round
  trip (entry price/time, exit time, duration in bars, MAE/MFE, closed
  flag). Win rate / expectancy can now be measured on COMPLETED trades
  (review acceptance #5), not on individual fills.
- MAE/MFE are tracked per position against the average entry price,
  from the bar's high/low (worst adverse / best favourable excursion) -
  so "planned vs realised risk" is measurable.
- The equity point records the portfolio's GROSS exposure, so
  exposure_time (%) is computable from the curve.
"""
from datetime import datetime, timezone

from ..base_agent import BaseAgent


class PortfolioAgent(BaseAgent):
    id = "portfolio"
    name = "Portfolio"
    role = "executive"
    description = "Cash, positions, PnL, trade lifecycle ledger and equity curve."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.cash = float(config.initial_capital)
        self.positions = {}     # symbol -> {"qty": signed, "avg": entry price, ...}
        self.trades = []
        self.equity_curve = []
        self.last_price = {}
        self.peak_equity = float(config.initial_capital)
        self.breaker_tripped = False   # drawdown circuit breaker latch
        self._last_eq_key = None       # one equity point per cycle guard
        self._trade_seq = 0            # unified Trade ID counter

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

    def mark_to_market(self, prices):
        """Refresh last_price for ALL symbols and the peak-equity watermark.

        Called by run_cycle ONCE per cycle, BEFORE any pipeline stage:
        risk sizing, the gross exposure cap, VaR and the drawdown breaker
        must all see the current bar's prices, not the previous cycle's."""
        for s, p in prices.items():
            self.last_price[s] = float(p)
        eq = self.equity_value()
        if eq > self.peak_equity:
            self.peak_equity = eq
        return eq

    def _new_trade_id(self):
        self._trade_seq += 1
        return f"T{self._trade_seq:04d}"

    def apply_fill(self, fill):
        sym, side = fill["symbol"], fill["side"]
        qty, price = float(fill["qty"]), float(fill["price"])
        signed = qty if side == "buy" else -qty
        pos = self.positions.setdefault(sym, {"qty": 0.0, "avg": 0.0})
        realized = 0.0
        if pos["qty"] * signed < 0:  # reducing / closing
            closed = min(abs(signed), abs(pos["qty"]))
            realized = (price - pos["avg"]) * closed * (1 if pos["qty"] > 0 else -1)
        opening_or_adding = pos["qty"] == 0 or pos["qty"] * signed > 0
        if opening_or_adding:
            total = abs(pos["qty"]) + abs(signed)
            pos["avg"] = (pos["avg"] * abs(pos["qty"]) + price * abs(signed)) / total if total else price
            if pos.get("trade_id") is None:  # fresh round trip
                pos["trade_id"] = self._new_trade_id()
                pos["entry_time"] = fill.get("time")
                pos["entry_cycle"] = fill.get("cycle")
                pos["mae"] = 0.0
                pos["mfe"] = 0.0
            # re-anchor the stop when exposure grows in the same direction
            stop_dist = float(fill.get("stop_dist") or 0.0)
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if signed > 0 else price * (1 + stop_dist)
        elif new_qty := pos["qty"] + signed:
            if (new_qty > 0) != (pos["qty"] > 0):  # flipped side
                pos["avg"] = price
                pos["trade_id"] = self._new_trade_id()
                pos["entry_time"] = fill.get("time")
                pos["entry_cycle"] = fill.get("cycle")
                pos["mae"] = 0.0
                pos["mfe"] = 0.0
                stop_dist = float(fill.get("stop_dist") or 0.0)
                if stop_dist > 0:
                    pos["stop_price"] = price * (1 - stop_dist) if new_qty > 0 else price * (1 + stop_dist)
                else:
                    pos.pop("stop_price", None)
        new_qty = pos["qty"] + signed
        trade_meta = {}
        if abs(new_qty) < 1e-12:
            # full close: attach the round-trip lifecycle to the ledger
            trade_meta = {"trade_id": pos.get("trade_id"),
                          "entry_time": pos.get("entry_time"),
                          "entry_cycle": pos.get("entry_cycle"),
                          "entry_price": round(float(pos.get("avg", 0.0)), 6),
                          "exit_time": fill.get("time"),
                          "exit_cycle": fill.get("cycle"),
                          "duration_bars": (None if fill.get("cycle") is None
                                            or pos.get("entry_cycle") is None
                                            else int(fill["cycle"] - pos["entry_cycle"])),
                          "mae_pct": round(float(pos.get("mae", 0.0)), 6),
                          "mfe_pct": round(float(pos.get("mfe", 0.0)), 6),
                          "closed": True}
            self.positions.pop(sym, None)
        else:
            pos["qty"] = new_qty
            trade_meta = {"trade_id": pos.get("trade_id"), "closed": False}
        fee = float(fill.get("commission", 0.0))
        self.cash -= signed * price + fee
        self.trades.append({"symbol": sym, "side": side, "qty": qty,
                            "price": round(price, 6), "commission": round(fee, 4),
                            "realized_pnl": round(realized, 4),
                            "time": fill.get("time"),
                            "cycle": fill.get("cycle"),
                            "note": fill.get("note"),
                            **trade_meta})

    def _update_excursions(self, sym, bar):
        """Track MAE/MFE of the open position against its average entry,
        from the bar's high/low (close-based windows would miss the wicks)."""
        pos = self.positions.get(sym)
        if not pos or abs(pos.get("qty", 0.0)) < 1e-12 or not pos.get("avg"):
            return
        hi, lo, avg = float(bar["high"]), float(bar["low"]), float(pos["avg"])
        if avg <= 0:
            return
        if pos["qty"] > 0:
            fav, adv = hi / avg - 1.0, lo / avg - 1.0
        else:
            fav, adv = 1.0 - lo / avg, 1.0 - hi / avg
        pos["mfe"] = max(float(pos.get("mfe", 0.0)), fav)
        pos["mae"] = min(float(pos.get("mae", 0.0)), adv)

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
        bar = ctx["bars"].iloc[-1]
        self.last_price[sym] = float(bar["close"])
        self._update_excursions(sym, bar)
        eq = self.equity_value()
        if eq > self.peak_equity:
            self.peak_equity = eq
        # ONE equity point per cycle: with 3 symbols the old code recorded
        # 3 points carrying the same timestamp per cycle, and the metrics
        # agent treated them as evenly spaced returns.
        key = ctx.get("cycle", ctx.get("time"))
        if key is None or key != self._last_eq_key:
            self._last_eq_key = key
            gross = sum(abs(p["qty"]) * self.last_price.get(s, p["avg"])
                        for s, p in self.positions.items())
            self.equity_curve.append({"t": ctx.get("time"), "cycle": ctx.get("cycle"),
                                      "equity": round(eq, 2),
                                      "gross": round(gross, 2)})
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
                        "trade_id": p.get("trade_id"),
                        "entry_time": p.get("entry_time"),
                        "mae_pct": round(float(p.get("mae", 0.0)), 6),
                        "mfe_pct": round(float(p.get("mfe", 0.0)), 6),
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
