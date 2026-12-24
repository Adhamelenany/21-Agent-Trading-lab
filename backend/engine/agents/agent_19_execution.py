"""Agent 19/21 - Execution (executive).

Fills queued orders at the NEXT bar's open with slippage and commission,
then updates the portfolio agent. Filling at the same close that
produced the signal was lookahead-biased (v1.1); the strict signal_ts
guard (v1.3) refuses a fill on the signal bar itself.

v1.3: costs from the symbol's asset class; stop orders pay the spread
(config.stop_slippage_mult) - a triggered stop is a market order.

v1.5 (spec 4.7) - the per-bar timeline is explicit and separable so the
live engine and the backtester drive it identically:

1. fill_phase(ctx) - called BEFORE decisions at every bar:
   a. fills the order queued on a PREVIOUS bar at THIS bar's open,
      reconciled against the CURRENT position (stale by one fill by
      construction; the signal_ts guard keeps same-bar fills refused);
   b. evaluates the anchored stop INSIDE the current bar's range:
      long: open <= stop -> gap-through, fill at the open (the worst
      executable price); elif low <= stop -> fill AT the stop. Short:
      mirrored. Stop fills pay the stop slippage multiplier. A stop
      touched intrabar and rebounded fills AT the stop, never better
      (T12); a gap-through never fills at the fictive stop level.
      Same-bar stop evaluation replaces the v1.3 trigger-then-fill-
      next-open path, which left a full bar of extra exposure between
      the trigger and the fill.
2. queue_phase(ctx) - called AFTER decisions: queues the fresh order
   for the next bar's open (the newest order always wins).

Execution model note (spec 4.7 + P1-07): this is an OHLC approximation -
fills use bar opens and stop fills use the stop level / bar open; no tick
or lower-timeframe data is assumed. Every stop fill RECORDS its evidence
type (fill_evidence="OHLC conservative proxy") so the fill's provenance
is auditable: the intra-bar path is unknowable from OHLC, so a touch
fills AT the stop (never better) and a gap-through fills at the open
(worst executable price). If tick/sub-bar data is ever added, the
evidence type upgrades to tick / lower-timeframe.

process(ctx) = fill_phase + queue_phase for single-call callers.

v1.5.1 hardening (item 6, spec P1-03/6.3): every execution event gets a
UNIQUE, monotonic fill_id (F000001, F000002, ...) that travels into the
fill record and the portfolio ledger; the counter persists in the engine
state (fill_seq) so ids are never reused across restarts - signal,
order, fill and ledger stay four separately auditable events.
"""
from ..base_agent import BaseAgent


def _ts_later(a, b):
    """True when timestamp string `a` is provably strictly AFTER `b`
    (both parsed with pandas). If either side is unparseable the
    ordering cannot be PROVEN, so False is returned and the legacy
    behaviour stands - the strict same-bar equality check above already
    guarded the known refusal case. Real timestamps (engine, backtest,
    restored state) always parse and get the full lookahead guard."""
    try:
        import pandas as _pd
        return _pd.Timestamp(a) > _pd.Timestamp(b)
    except Exception:
        return False


class ExecutionAgent(BaseAgent):
    id = "execution"
    name = "Order Execution"
    role = "executive"
    description = "Next-NEW-candle open fills + conservative same-bar stop model."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.pending = {}  # symbol -> queued order (fills at next NEW bar open)
        # v1.5.1 hardening (item 6, spec P1-03): every execution event gets
        # a UNIQUE, monotonic fill_id - signal, order, fill and ledger are
        # four different events and each fill is individually auditable.
        # The counter is persisted in the engine state so ids never repeat
        # across restarts.
        self.fill_seq = 0
        # v1.5.2 (spec 8.2): signal / order / fill / ledger are SEPARATE
        # lifecycle stages with separate ids - every queued order gets a
        # stable order_id (persisted with the queue) that the fill and the
        # ledger records reference back to.
        self.order_seq = 0

    # ------------------------------------------------------------ helpers

    def _session_closed_now(self, ctx):
        """v1.5.2-RC-02 (spec P1-02): the session facts come ONLY from the
        DQ state (the Session Calendar Service is their single producer).
        A closed or unassessable session blocks ORDER EXECUTION in
        live/paper; simulator/replay run on the disclosed simulated/
        replayed timeline and are exempt (the mode travels in ctx)."""
        mode = ctx.get("execution_mode", "replay")
        dqs = ctx.get("data_quality_state") \
            if isinstance(ctx.get("data_quality_state"), dict) else {}
        ss = dqs.get("session_state")
        return (mode in ("live", "paper")
                and (not isinstance(ss, str) or ss.startswith("closed")
                     or ss in ("unknown", "unknown_class")))

    def _is_risk_reducing(self, order, sym, pf):
        """v1.5.2-RC-02 (spec P1-02 7.2): CLOSE orders and same-direction
        shrinks (target below the current position, or flat) are
        risk-reducing - they may be DEFERRED in a closed session; any
        order that would ADD exposure must never be queued then."""
        if order.get("kind") == "close":
            return True
        try:
            tgt = float(order.get("qty") or 0.0)
        except (TypeError, ValueError):
            return False
        cur = float(pf.positions.get(sym, {}).get("qty", 0.0))
        if abs(cur) < 1e-12:
            return False
        if abs(tgt) < 1e-12:
            return True
        return cur * tgt > 0 and abs(tgt) < abs(cur)

    def _execute_fill(self, pf, sym, side, qty, price, ts, stop_dist=None,
                      is_stop=False, note=None, ctx=None, order=None):
        ctx = ctx or {}
        order = order or {}
        commission_bps, slippage_bps = self.config.cost_for(sym)
        if is_stop:
            slippage_bps = slippage_bps * float(
                getattr(self.config, "stop_slippage_mult", 2.0))
        slip = price * slippage_bps / 10000.0
        fill = price + slip if side == "buy" else price - slip
        commission = fill * qty * commission_bps / 10000.0
        # v1.5.1 hardening (item 6): unique fill id, monotonic across
        # restarts (persisted via the engine state's fill_seq)
        self.fill_seq += 1
        fill_id = f"F{self.fill_seq:06d}"
        bar_ts = ctx.get("bar_ts")
        # v1.5.2 (spec 5.3): FILL PROVENANCE - every fill is auditable as
        # event -> order -> signal -> execution. fill_kind separates the
        # three legitimate execution causes so a protection stop is never
        # mistaken for a new-signal entry and a forced backtest
        # liquidation is never mistaken for an operational fill.
        fill_kind = "intrabar_stop" if is_stop else "next_open"
        rec = {"symbol": sym, "side": side, "qty": qty, "price": fill,
               "commission": commission, "time": ts,
               "cycle": ctx.get("cycle"), "bar_ts": bar_ts,
               "stop_dist": stop_dist,
               "fill_id": fill_id,
               "event_id": order.get("event_id") or ctx.get("event_id"),
               "order_id": order.get("order_id"),
               "signal_ts": order.get("signal_ts"),
               "fill_bar_ts": bar_ts,
               "fill_kind": fill_kind,
               # FIC-09 11.2: the fill carries the COMPUTATIONAL INPUTS of
               # its own price model - the reference price BEFORE slippage,
               # the slippage bps actually applied (incl. the stop
               # multiplier) and the commission bps - so the smoke run can
               # RECOMPUTE the fill price and the commission from these
               # inputs instead of trusting the declared evidence string.
               "ref_price": price,
               "slippage_bps": round(slippage_bps, 4),
               "commission_bps": round(commission_bps, 4),
               "cost_multiplier": float(getattr(self.config,
                                                "cost_multiplier", 1.0)),
               # v1.5.1 (spec P1-07): provenance of the fill price model -
               # OHLC bars cannot resolve the intra-bar path, so stop fills
               # declare their CONSERVATIVE PROXY evidence type explicitly.
               "fill_evidence": "OHLC conservative proxy" if is_stop
               else "bar_open"}
        if note:
            rec["note"] = note
        pf.apply_fill(rec)
        return {"filled": True, "symbol": sym, "side": side,
                "qty": round(qty, 6), "fill_price": round(fill, 6),
                "fill_id": fill_id,
                "event_id": rec["event_id"], "order_id": rec["order_id"],
                "signal_ts": rec["signal_ts"], "fill_bar_ts": bar_ts,
                "fill_kind": fill_kind,
                "commission": round(commission, 4),
                "commission_bps": round(commission_bps, 3),
                "slippage_bps": round(slippage_bps, 3),
                "stop_order": is_stop,
                "fill_evidence": "OHLC conservative proxy" if is_stop else "bar_open",
                "fill_bar": "next_open"}

    # ------------------------------------------------------------ phase 1

    def fill_phase(self, ctx):
        """Called before decisions: pending fills at this bar's open, then
        the conservative intrabar stop evaluation."""
        sym = ctx["symbol"]
        pf = ctx["agents"]["portfolio"]
        result = {"agent": "execution"}
        bar_ts = ctx.get("bar_ts")
        bars = ctx.get("bars")

        # 1a) fill the order queued on a previous bar, at THIS bar's open.
        order = self.pending.pop(sym, None)
        if order and order.get("execution_deferred"):
            # v1.5.2-RC-02 (spec P1-02 7.2): a deferred order is
            # re-evaluated at the first tradable moment - it fills at the
            # CURRENT bar's fresh open, never at the price it was queued
            # at; it EXPIRES (TTL) without a session open and is dropped
            # with an explicit record, never recorded as a fill.
            import time as _time
            if _time.time() > float(order.get("expiry_ts") or 0.0):
                result.update({"filled": False,
                               "deferred_expired": True,
                               "reason": "deferred order EXPIRED (TTL) without "
                                         "a tradable session - dropped, never "
                                         "filled at a stale price",
                               "expired_order_id": order.get("order_id")})
                order = None
            elif self._session_closed_now(ctx):
                self.pending[sym] = order        # keep waiting
                result.update({"filled": False,
                               "deferred_held": True,
                               "reason": "session still closed/unassessable - "
                                         "deferred order held (re-evaluated "
                                         "at session open)"})
                order = None
            # else: session open -> the order proceeds and fills at THIS
            # bar's open below (fresh price, re-evaluated by the guards).
        if order:
            sig_ts = order.get("signal_ts")
            if sig_ts is not None and bar_ts is not None and sig_ts == bar_ts:
                # The signal was produced on THIS bar: filling at this bar's
                # open would use a price that existed BEFORE the signal.
                self.pending[sym] = order
                result.update({"filled": False,
                               "reason": "signal bar == fill bar - awaiting a NEW candle"})
                order = None
            elif sig_ts is not None and bar_ts is not None and \
                    _ts_later(sig_ts, bar_ts):
                # v1.5.2 (spec P0-05 7.2b item 4 / 7.2d): the signal is
                # timestamped AFTER this bar - filling it here would be a
                # LOOKAHEAD (a "future" signal using this bar's open). The
                # order waits until the timeline reaches its signal bar.
                self.pending[sym] = order
                result.update({"filled": False,
                               "reason": "signal bar is ahead of the fill bar - "
                                         "refusing a future-signal fill"})
                order = None
        if order:
            if bars is None or len(bars) == 0:
                self.pending[sym] = order
                result.update({"filled": False,
                               "reason": "no price available - order stays queued"})
                order = None
            else:
                price = float(bars["open"].iloc[-1])
                cur = float(pf.positions.get(sym, {}).get("qty", 0.0))
                kind = order.get("kind", "target")
                is_stop_order = kind == "close" and bool(order.get("stop"))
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
                    result.update(self._execute_fill(
                        pf, sym, side, qty, price, ctx.get("time"),
                        stop_dist, is_stop=is_stop_order,
                        order=order,
                        note="stop filled after open gapped through the level"
                             if kind == "close" and order.get("stop_gap") else None,
                        ctx=ctx))

        # 1b) conservative intrabar stop evaluation on the current bar.
        pos = pf.positions.get(sym)
        if pos and pos.get("qty") and pos.get("stop_price") is not None \
                and bars is not None and len(bars) > 0:
            o = float(bars["open"].iloc[-1])
            h = float(bars["high"].iloc[-1])
            lo = float(bars["low"].iloc[-1])
            stop = float(pos["stop_price"])
            hit = None
            if pos["qty"] > 0:
                if o <= stop:
                    hit = ("gap_through", o)
                elif lo <= stop:
                    hit = ("stop", stop)
            else:
                if o >= stop:
                    hit = ("gap_through", o)
                elif h >= stop:
                    hit = ("stop", stop)
            if hit:
                trig, px = hit
                side = "sell" if pos["qty"] > 0 else "buy"
                out = self._execute_fill(pf, sym, side, abs(pos["qty"]), px,
                                         ctx.get("time"), None, is_stop=True,
                                         note=("stop gapped through at the open - "
                                               "filled at the open (worst executable price)"
                                               if trig == "gap_through" else
                                               "stop touched intrabar - filled at the stop level"),
                                         ctx=ctx)
                out["intrabar_stop"] = trig
                out["stop_price"] = round(stop, 6)
                result["intrabar_stop"] = out
                result["filled"] = True
        if "filled" not in result:
            result.update({"filled": False, "reason": "no pending order"})
        return result

    # ------------------------------------------------------------ phase 2

    def queue_phase(self, ctx):
        """Called after decisions: queue the fresh order from this bar's
        close for the next bar's open. The newest order always wins.

        v1.5.2 (spec 5.3/8.2): the queued order carries its ORDER id and
        the EVENT id of the market event that produced it - the fill and
        the ledger records reference both, so signal -> order -> fill is
        one auditable chain (T141)."""
        sym = ctx["symbol"]
        result = {"agent": "execution"}
        res = ctx.get("order_result") or {}
        new_order = res.get("order")
        if new_order:
            # v1.5.2-RC-02 (spec P1-02 7.2): the session-closed policy is
            # applied at QUEUE time. A NEW-exposure order in a closed/
            # unassessable session is refused outright (the risk gates
            # already refuse the decision - this is defense in depth); a
            # risk-reducing order is queued as DEFERRED with a TTL, never
            # recorded as executable now and never filled at a stale price.
            session_closed = self._session_closed_now(ctx)
            reducing = self._is_risk_reducing(new_order, sym,
                                              ctx["agents"]["portfolio"])
            if session_closed and not reducing:
                result.update({"queued": False,
                               "queued_refusal": "session_closed_entry_refused",
                               "reason": "no NEW-exposure order is queued while "
                                         "the session is closed/unassessable "
                                         "(spec P1-02)"})
                return result
            self.order_seq += 1
            queued = dict(new_order)
            queued["signal_ts"] = ctx.get("bar_ts")
            queued["order_id"] = f"O{self.order_seq:06d}"
            queued["event_id"] = ctx.get("event_id")
            if session_closed:
                import time as _time
                ttl = float(getattr(self.config, "deferred_order_ttl_sec",
                                    900.0))
                queued["execution_deferred"] = True
                queued["defer_until_session_open"] = True
                queued["deferred_at_ts"] = _time.time()
                queued["expiry_ts"] = _time.time() + ttl
                result["deferred"] = True
            self.pending[sym] = queued
            result["queued"] = True
            result["queued_order_id"] = queued["order_id"]
            result["queued_side"] = new_order.get("side")
        else:
            result["queued"] = False
        return result

    # ------------------------------------------------------------ compat

    def process(self, ctx):
        out1 = self.fill_phase(ctx)
        out2 = self.queue_phase(ctx)
        merged = dict(out1)
        merged.update({k: v for k, v in out2.items() if k != "agent"})
        return merged
