"""Agent 18/21 - Portfolio (executive).

Tracks cash, signed positions, realized/unrealized PnL, trade ledger
and the equity curve.

v1.2: positions carry a stop_price anchored at entry (fill price +/- the
risk manager's 2-sigma stop_dist).

v1.3: mark_to_market() re-prices EVERY position before the risk stage;
ONE equity point per cycle (dedup on the cycle key).

v1.4: UNIFIED TRADE ID - every position carries trade_id, entry_time and
entry_cycle; MAE/MFE tracked per position from the bar's high/low; the
equity point records gross exposure.

v1.5 (spec 4.3): the zero-crossing FILL is SPLIT into two ledger records -
a "close" record for min(|position|, |fill|) units against the CURRENT
trade id (realized P&L, allocated fees, full round-trip lifecycle,
MAE/MFE, duration), then an "open" record for the overflow under a NEW
trade id with the remaining fees allocated pro rata. The old single-record
flip overwrote the trade id BEFORE writing the ledger record, attributing
the old trade's realized P&L to the new trade id and corrupting win rate /
expectancy / profit factor. Partial closes keep the SAME trade id; only
an overflow past zero opens a new trade. Cash moves once per fill; only
the ledger is split.

v1.5.1 (spec P0-07) - LEG vs TRADE lifecycle: a partial close record now
carries leg_closed=True but trade_closed=False - the EXECUTION LEG is
closed, the TRADE LIFECYCLE is not (the position still holds quantity
under the same trade id). trade_closed=True ONLY when the net position
reaches zero (full close, or the closing leg of a flip). Metrics derive
completed trades from trade_closed, never from a leg record.

v1.5.1 hardening (item 6, spec P1-03): every ledger record carries the
fill_id of the execution event that produced it - the split legs of one
flip both carry the SAME fill id (one execution event, two ledger
records), so cash movement vs ledger reconciles 1:1.

v1.5.2-RC-03.1 (spec RC031-P0-04): PATH A accounting - _mult() is LOUD
(never a silent 1.0 fallback) and unrealized PnL consumes the same
qty * price * multiplier model as the valuation.

v1.7 R4-01: the entry is bound to the MARKET EVENT it filled on
(entry_bar_ts), so the holding age is counted in processed BARS, never
wall-clock minutes. v1.7 R4-03: the stop evidence (stop_facts,
stop_dist, stop_basis) travels into the ledger with the fill.
"""
from ..base_agent import BaseAgent


class PortfolioAgent(BaseAgent):
    id = "portfolio"
    name = "Portfolio"
    role = "executive"
    description = "Cash, positions, split-flip trade lifecycle ledger, equity curve."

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
        self._trade_seq = 0            # unified Trade ID counter (persisted)
        # v1.5.2-RC-02 (spec 5.4/13.1): the timestamp of the last ACCEPTED
        # mark per symbol - "held_last_valid" price ages are health facts,
        # never silently refreshed by a rejected candle.
        self.last_mark_ts = {}

    @property
    def breaker_active(self):
        """True while the drawdown circuit breaker blocks new orders.

        Trips when equity falls config.max_drawdown_pct below its peak;
        releases only after equity recovers half of that drawdown
        (hysteresis, so one bad tick cannot re-arm trading)."""
        max_dd = float(getattr(self.config, "max_drawdown_pct", 0.10))
        eq = self.equity_value()
        dd = eq / self.peak_equity - 1.0 if self.peak_equity > 0 else 0.0
        if not self.breaker_tripped and dd <= -max_dd:
            self.breaker_tripped = True
        elif self.breaker_tripped and dd >= -max_dd / 2.0:
            self.breaker_tripped = False
        return self.breaker_tripped

    def mark_to_market(self, prices, ts=None):
        """Refresh last_price for the given symbols + the peak watermark.

        Called by run_cycle/backtest ONCE per step, AFTER all fills and
        BEFORE any decision stage: risk sizing, the gross exposure cap,
        VaR and the drawdown breaker must all see the current bar's
        prices for every symbol - a synchronized portfolio (spec 4.1).

        v1.5.2-RC-02 (spec 5.3 Phase F / 5.4): the engine passes ONLY the
        symbols that passed the mark barrier (mark_eligible). `ts` is the
        cycle's commit-boundary timestamp; per-symbol last_mark_ts makes
        the age of every mark auditable (mark_age_sec in health).
        """
        for s, p in prices.items():
            self.last_price[s] = float(p)
            if ts:
                self.last_mark_ts[s] = ts
        eq = self.equity_value()
        if eq > self.peak_equity:
            self.peak_equity = eq
        return eq

    def _new_trade_id(self):
        self._trade_seq += 1
        return f"T{self._trade_seq:04d}"

    def apply_fill(self, fill):
        """Apply one execution event. v1.5 (spec 4.3): a zero-crossing fill
        is split into TWO ledger records - (a) a "close" record for
        min(|position|, |fill|) units against the CURRENT trade id with its
        realized P&L, allocated fees and full round-trip lifecycle, then
        (b) an "open" record for the overflow under a NEW trade id with the
        remaining fees. The old single-record flip attributed the old trade's
        realized P&L to the NEW trade id (the id was overwritten before the
        record was written), corrupting win rate / expectancy / profit
        factor. Fees are allocated pro rata to each leg's quantity; cash
        moves once for the whole fill. Partial closes keep the SAME trade
        id - only an overflow past zero opens a new trade.

        v1.5.1 (spec P0-07): leg_closed vs trade_closed are DIFFERENT
        events - trade_closed=True only when the OLD trade is fully closed.

        Cases:
        1. flat            -> single "open" record, new trade id.
        2. same direction  -> "add" record under the existing trade id.
        3. opposite direction:
           a. "close" record for the closing leg (old trade id);
           b. full close ends there; partial close keeps the same id;
              flip overflow opens a new trade under a new id.
        """
        sym, side = fill["symbol"], fill["side"]
        qty, price = float(fill["qty"]), float(fill["price"])
        signed = qty if side == "buy" else -qty
        pos = self.positions.setdefault(sym, {"qty": 0.0, "avg": 0.0})
        fee_total = float(fill.get("commission", 0.0))
        stop_dist = float(fill.get("stop_dist") or 0.0)
        # v1.5.1 hardening (item 6, spec P1-03): every ledger record carries
        # the fill_id of the execution event that produced it - the split
        # legs of one flip both carry the SAME fill id (one execution event,
        # two ledger records), so cash movement vs ledger reconciles 1:1.
        fill_id = fill.get("fill_id")
        # v1.5.2 (spec 5.3/8.2): the FULL provenance chain travels into the
        # ledger - event_id, order_id, signal_ts, fill_bar_ts, fill_kind
        # and fill_evidence. The ledger is not the only home of signal
        # details (8.2), but every record is traceable back to its event.
        provenance = {k: fill.get(k) for k in
                      ("event_id", "order_id", "signal_ts", "fill_bar_ts",
                       "fill_kind", "fill_evidence", "side",
                       # v1.7 R4-03: the stop evidence travels into the
                       # ledger with the fill.
                       "stop_facts", "stop_dist", "stop_basis",
                       # FIC-09 11.2: the price-model inputs travel into
                       # the ledger so the smoke run recomputes the fill
                       # price and the commission from INDEPENDENT inputs.
                       "ref_price", "slippage_bps", "spread_bps",
                       "commission_bps",
                       "cost_multiplier")}
        cur = pos["qty"]
        fill_ts = fill.get("time")
        fill_cycle = fill.get("cycle")

        def _lifecycle(trade_id, entry_time, entry_cycle, trade_closed):
            """v1.5.1 (spec P0-07): leg_closed vs trade_closed are DIFFERENT
            events. Every closing leg record has leg_closed=True;
            trade_closed=True only when the net position reached zero.
            "closed" mirrors trade_closed for legacy readers."""
            return {"trade_id": trade_id,
                    "entry_time": entry_time,
                    "entry_cycle": entry_cycle,
                    "exit_time": fill_ts,
                    "exit_cycle": fill_cycle,
                    "duration_bars": (None if fill_cycle is None or entry_cycle is None
                                      else int(fill_cycle - entry_cycle)),
                    "leg_closed": True,
                    "trade_closed": trade_closed,
                    "closed": trade_closed}

        if cur * signed < 0:
            # ---- closing leg ----
            closed = min(abs(signed), abs(cur))
            frac_closed = closed / abs(signed) if abs(signed) > 0 else 1.0
            realized = (price - pos["avg"]) * closed * (1 if cur > 0 else -1)
            tid = pos.get("trade_id")
            new_qty = cur + signed
            # v1.5.1 (spec P0-07): trade_closed when the OLD trade is fully
            # closed - the closing leg covers the whole old position (full
            # close or the closing leg of a flip). A partial close (leg <
            # old position) leaves the trade lifecycle OPEN.
            trade_closed = abs(closed - abs(cur)) < 1e-12
            rec = {"kind": "close", "symbol": sym,
                   "side": "sell" if cur > 0 else "buy",
                   "qty": round(closed, 6), "price": round(price, 6),
                   "commission": round(fee_total * frac_closed, 6),
                   "realized_pnl": round(realized, 4),
                   "time": fill_ts, "cycle": fill_cycle,
                   "note": fill.get("note"),
                   "fill_id": fill_id,
                   **provenance,
                   "entry_price": round(float(pos.get("avg", 0.0)), 6),
                   "mae_pct": round(float(pos.get("mae", 0.0)), 6),
                   "mfe_pct": round(float(pos.get("mfe", 0.0)), 6),
                   "remaining_qty": round(abs(new_qty), 6) if not trade_closed else 0.0,
                   **_lifecycle(tid, pos.get("entry_time"),
                                pos.get("entry_cycle"), trade_closed)}
            self.trades.append(rec)
            if trade_closed and abs(new_qty) < 1e-12:
                # full close: net position zero
                self.positions.pop(sym, None)
                self.cash -= signed * price + fee_total
                return {"closed": True, "opened": False, "realized_pnl": realized,
                        "trade_closed": True, "trade_id": tid}
            if abs(signed) > abs(cur):
                # ---- flip: the overflow opens a NEW trade ----
                pos["qty"] = 0.0
                pos["avg"] = price
                tid2 = self._new_trade_id()
                pos["trade_id"] = tid2
                pos["entry_time"] = fill_ts
                pos["entry_cycle"] = fill_cycle
                pos["entry_bar_ts"] = fill.get("fill_bar_ts") or fill_ts
                pos["mae"] = 0.0
                pos["mfe"] = 0.0
                self.trades.append({
                    "kind": "open", "symbol": sym, "side": side,
                    "qty": round(abs(new_qty), 6), "price": round(price, 6),
                    "commission": round(fee_total * (1.0 - frac_closed), 6),
                    "realized_pnl": 0.0, "time": fill_ts, "cycle": fill_cycle,
                    "note": fill.get("note"),
                    "fill_id": fill_id,
                    **provenance,
                    **_lifecycle(tid2, fill_ts, fill_cycle, False)})
                pos["qty"] = new_qty
                if stop_dist > 0:
                    pos["stop_price"] = price * (1 - stop_dist) if signed > 0 else price * (1 + stop_dist)
                else:
                    pos.pop("stop_price", None)
                self.cash -= signed * price + fee_total
                return {"closed": True, "opened": True, "realized_pnl": realized,
                        "trade_closed": True, "new_trade_id": tid2}
            # ---- partial close: the position stays under the SAME trade id
            # (leg closed, trade lifecycle still OPEN - spec P0-07)
            pos["qty"] = new_qty
            self.cash -= signed * price + fee_total
            return {"closed": True, "opened": False, "realized_pnl": realized,
                    "trade_closed": False, "trade_id": tid}

        if cur == 0 or cur * signed > 0:
            # ---- opening / adding in the same direction ----
            if cur == 0:
                tid = self._new_trade_id()
                pos["trade_id"] = tid
                pos["entry_time"] = fill_ts
                pos["entry_cycle"] = fill_cycle
                # v1.7 R4-01: the entry is bound to the MARKET EVENT it
                # filled on (the bar timestamp), so the holding age is
                # counted in processed BARS, never wall-clock minutes.
                pos["entry_bar_ts"] = fill.get("fill_bar_ts") or fill_ts
                pos["mae"] = 0.0
                pos["mfe"] = 0.0
                kind = "open"
            else:
                tid = pos.get("trade_id")
                kind = "add"
            total = abs(cur) + abs(signed)
            pos["avg"] = (pos["avg"] * abs(cur) + price * abs(signed)) / total if total else price
            pos["qty"] = cur + signed
            self.trades.append({
                "kind": kind, "symbol": sym, "side": side,
                "qty": round(abs(signed), 6), "price": round(price, 6),
                "commission": round(fee_total, 6), "realized_pnl": 0.0,
                "time": fill_ts, "cycle": fill_cycle, "note": fill.get("note"),
                "fill_id": fill_id,
                **provenance,
                "closed": False, "leg_closed": False, "trade_closed": False,
                "trade_id": tid,
                **({"entry_time": fill_ts, "entry_cycle": fill_cycle} if cur == 0 else {})})
            # re-anchor the stop when exposure grows in the same direction
            if stop_dist > 0:
                pos["stop_price"] = price * (1 - stop_dist) if signed > 0 else price * (1 + stop_dist)
            self.cash -= signed * price + fee_total
            return {"closed": False, "opened": cur == 0}

        raise ValueError(f"unhandled fill state: cur={cur} signed={signed}")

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

    def _mult(self, sym):
        """v1.5.2-RC-03.1 (spec RC031-P0-04 6.2/6.4): the contract multiplier
        under the DECLARED PATH A accounting decision - every shipped
        instrument is cash-spot with multiplier 1.0, and the config REFUSES
        any declared non-1 multiplier at load. This accessor is LOUD: an
        invalid/unreadable multiplier raises, it never falls back to 1.0
        silently (T41 - a hidden fallback would mask an invalid instrument
        definition). A symbol WITHOUT an instrument definition keeps the
        documented spot default 1.0 (config.contract_multiplier_for)."""
        f = getattr(self.config, "contract_multiplier_for", None)
        if not f:
            return 1.0
        return float(f(sym))   # raises loudly on an invalid definition

    def equity_value(self):
        total = self.cash
        for sym, pos in self.positions.items():
            total += pos["qty"] * self.last_price.get(sym, pos["avg"]) \
                * self._mult(sym)
        return total

    @property
    def equity(self):
        return self.equity_value()

    def process(self, ctx):
        sym = ctx["symbol"]
        bar = ctx["bars"].iloc[-1]
        # v1.5.2-RC-03 (spec RC03-P0-01 3.2/3.3): the decide-phase price
        # refresh is a MARK usage - it may never bypass the mark barrier.
        # When the DQ contract refuses the candle (stale/blocked/non-final
        # ...), last_price holds the last accepted mark; a rejected candle
        # moves neither the valuation nor the excursion measures.
        # (A context WITHOUT a contract keeps the legacy behaviour - the
        # direct-unit-test path; the engine always provides a contract.)
        contract = ctx.get("data_quality_contract")
        mark_allowed = True if not isinstance(contract, dict) \
            else contract.get("mark_eligible") is True
        if mark_allowed:
            self.last_price[sym] = float(bar["close"])
            self._update_excursions(sym, bar)
        eq = self.equity_value()
        if eq > self.peak_equity:
            self.peak_equity = eq
        # ONE equity point per cycle (dedup on the cycle key): with 3 symbols
        # the old code recorded 3 duplicate-timestamped points per bar, and
        # compute_metrics treated them as evenly spaced returns.
        key = ctx.get("cycle", ctx.get("time"))
        if key is None or key != self._last_eq_key:
            self._last_eq_key = key
            gross = sum(abs(p["qty"]) * self.last_price.get(s, p["avg"])
                        * self._mult(s)
                        for s, p in self.positions.items())
            self.equity_curve.append({"t": ctx.get("time"), "cycle": ctx.get("cycle"),
                                      "equity": round(eq, 2),
                                      "gross": round(gross, 2)})
            if len(self.equity_curve) > 3000:
                self.equity_curve = self.equity_curve[-2000:]
        # v1.5.2-RC-03.1 (spec RC031-P0-04 6.3): unrealized PnL uses the
        # SAME accounting model as the valuation (qty * price * multiplier,
        # minus the entry cost basis) - under PATH A every multiplier is
        # 1.0, and the formula is kept consistent so the two can never
        # diverge when the model changes (T39).
        unreal = sum(p["qty"] * (self.last_price.get(s, p["avg"]) - p["avg"])
                     * self._mult(s)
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
                        "market_value": round(p["qty"] * lp * self._mult(s), 2),
                        "unrealized_pnl": round(p["qty"] * (lp - p["avg"]) * self._mult(s), 2)})
        return out

    def snapshot_portfolio(self):
        eq = self.equity_value()
        return {"cash": round(self.cash, 2), "equity": round(eq, 2),
                "pnl": round(eq - self.config.initial_capital, 2),
                "positions": self.positions_list(), "trades": self.trades[-50:],
                "equity_curve": self.equity_curve[-400:]}
