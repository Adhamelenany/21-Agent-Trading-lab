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

=====================================================================
v1.5.2-RC-03 (spec TIL-v1.5.2-RC03-EE-01) - EXECUTION ELIGIBILITY
=====================================================================

RC03-P0-01 (spec 3): THE STALE-DATA FILL BARRIER. A candle that Data
Quality finds stale/blocked/non-final can no longer reach Fill or Stop
Evaluation. The gate is the DQ eligibility contract's
`price_execution_eligible` / `stop_evaluation_eligible` facts - distinct
from `mark_eligible` (a mark permission is NOT an execution permission).
The contract is enforced here INTERNALLY (spec 3.6 position 2: defense
in depth against any caller or unexpected backtest path) and in the
Orchestrator (position 1). A missing contract in ANY mode is a loud
refusal, never a silent pass (spec 3.6).

Refusal behaviour (spec 3.7):
- the pending order is NOT consumed before a documented decision about
  its fate (no fill_seq consumption, no fill_id, no ledger record,
  no cash/position/stop change);
- a risk-reducing order (reduce/close) STAYS queued under the TTL
  policy and the refusal is recorded as `execution_data_unavailable`
  - the system never claims the position was closed;
- a NEW-exposure entry order whose permission cannot be proven at fill
  time is REVOKED (`pending_entry_revoked`, spec 4.4 default): a NEW
  signal on a NEW event is required; the old order_id/signal_ts are
  never reused;
- Stop evaluation on an ineligible candle is skipped with
  `stop_monitoring_unavailable` (protection state shown honestly;
  stop_price is never deleted because an evaluation was impossible).

RC03-P0-02 (spec 4): EVERY pending order is RE-VALIDATED AT FILL time,
not only at queue time: session state, execution_mode, entry_eligible,
the order's own validity, and the order's EFFECT are reclassified
against the CURRENT position (spec 4.2 rule 9: an old order may never
turn into an unauthorized position reversal because the position
changed since it was queued - T17).

RC03-P1-05 (spec 7): deferred-order expiry counts SESSION OPPORTUNITIES
(config.deferred_max_sessions), not a fixed 900s wall clock that would
end a deferred close during a weekend closure. An optional wall-clock
hard cap (config.deferred_order_ttl_sec) may be set additionally. An
expired order is dropped with `deferred_expired` + an explicit record
(order id, symbol, remaining qty, reason, time) and, for risk-reducing
orders, an ALERT - it is never recorded as a fill or a close, and the
position stays OPEN in the ledger. A session-calendar failure is never
interpreted as a session open.

RC03-P1-06 (spec 8): a missing `execution_mode` in the context is a
REFUSAL (fail-closed), never a default "replay"; an unknown value is a
refusal; only the DECLARED enum values pass.
"""
from ..base_agent import BaseAgent
from ..config import EXECUTION_MODES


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


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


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
        # v1.5.2-RC-03 (spec 16): execution observability - the refusal
        # counters are SEPARATE from the fill counters (a refused attempt
        # is never counted as a fill) and travel into Health.
        self.refusals_total = 0            # all execution refusals
        self.stale_refusals_total = 0      # refusals caused by staleness
        self.deferred_expired_total = 0    # expired deferred orders
        self.stop_unavailable = False      # last cycle's stop-monitor state
        self.stop_unavailable_since = None  # when the outage began (RC031)
        self.last_refusal = None           # last refusal record (audit)

    # ------------------------------------------------------------ helpers

    def _record_refusal(self, ctx, code, message, reason_codes=None,
                        stale=False):
        """RC03-P0-01/3.7 + spec 16: a refusal is a COUNTED, AUDITABLE
        fact - it never silently passes and never lands in the fill
        counters. Returns the refusal dict for the phase result."""
        self.refusals_total += 1
        if stale:
            self.stale_refusals_total += 1
        rec = {"code": code, "message": message,
               "reason_codes": list(reason_codes or []),
               "symbol": ctx.get("symbol"), "bar_ts": ctx.get("bar_ts"),
               "execution_mode": ctx.get("execution_mode"),
               "at": _now_iso()}
        self.last_refusal = rec
        return rec

    def _execution_gate(self, ctx):
        """RC03-P0-01 (spec 3.4/3.6) + RC031-P0-03: THE EXECUTION MODE AND
        CONTRACT GATE.

        Returns (contract, None) when the context carries a valid
        execution mode and a DQ eligibility contract, or (None,
        refusal_record) otherwise. The checks:
        1. execution_mode present and inside the declared enum
           (RC03-P1-06/RC031-P1-02: missing mode is NEVER a default
           replay);
        2. the DQ eligibility contract present (a missing contract in a
           mode that requires it is a LOUD refusal - spec 3.6).

        v1.5.2-RC-03.1 (spec RC031-P0-03): the two ELIGIBILITY FACTS are
        read INDEPENDENTLY by fill_phase from the contract -
        price_execution_eligible gates the pending-order fill path and
        stop_evaluation_eligible gates the OHLC stop evaluation - so a
        verdict change in one fact changes ONLY its own behaviour
        (5.5)."""
        mode = ctx.get("execution_mode")
        if mode is None:
            return None, self._record_refusal(
                ctx, "execution_mode_missing",
                "no execution_mode in the context - refusing execution "
                "(RC03-P1-06: a missing mode is never a default replay)")
        if mode not in EXECUTION_MODES:
            return None, self._record_refusal(
                ctx, "execution_mode_unknown",
                f"unknown execution_mode {mode!r} - refusing execution "
                f"(allowed: {', '.join(EXECUTION_MODES)})")
        contract = ctx.get("data_quality_contract")
        if not isinstance(contract, dict):
            return None, self._record_refusal(
                ctx, "execution_contract_missing",
                "no DQ eligibility contract in the context - refusing "
                "execution (RC03-P0-01: a missing contract is never a "
                "silent pass)")
        return contract, None

    def _price_refusal_record(self, ctx, contract):
        """RC031-P0-03: the refusal record for a
        price_execution_eligible != True contract (the fill-side fact)."""
        reasons = list(contract.get("execution_reason_codes")
                       or contract.get("reason_codes") or ["ineligible"])
        stale = any(("stale" in r) or ("freshness" in r) for r in reasons)
        return self._record_refusal(
            ctx, "price_execution_ineligible",
            "the DQ eligibility contract refuses price-dependent "
            "execution on this candle (RC03-P0-01)",
            reason_codes=reasons, stale=stale)

    def _session_closed_now(self, ctx, mode=None):
        """v1.5.2-RC-02 (spec P1-02) + RC03-P1-06 (spec 8.2): the session
        facts come ONLY from the DQ state (the Session Calendar Service
        is their single producer). A closed or unassessable session
        blocks ORDER EXECUTION in live/paper; simulator/replay run on
        the disclosed simulated/replayed timeline and are exempt.
        RC03-P1-06: the mode is NOT defaulted - the caller passes the
        context's mode; a missing mode never reaches this method (the
        execution gate refuses it first), and a session-calendar failure
        (unknown/unassessable state) is NEVER interpreted as open."""
        mode = mode if mode is not None else ctx.get("execution_mode")
        dqs = ctx.get("data_quality_state") \
            if isinstance(ctx.get("data_quality_state"), dict) else {}
        ss = dqs.get("session_state")
        return (mode in ("live", "paper")
                and (not isinstance(ss, str) or ss.startswith("closed")
                     or ss in ("unknown", "unknown_class")))

    def _deferred_expired(self, order):
        """RC03-P1-05 (spec 7.2/7.3): the deferred-order expiry policy.
        The wall-clock cap (when configured on the order) is an
        ADDITIONAL bound; the primary policy counts session
        opportunities. Returns (expired?, reason)."""
        import time as _time
        cap = order.get("expiry_ts")
        if cap and _time.time() > float(cap):
            return True, ("deferred order expired (wall-clock cap) without "
                          "a tradable session - dropped, never filled at a "
                          "stale price")
        return False, None

    def _expire_deferred(self, order, reason):
        """RC03-P1-05 (spec 7.2): expiry is an explicit, alerted record -
        the order is never recorded as a fill or a close, and the
        position it would have reduced STAYS OPEN."""
        self.deferred_expired_total += 1
        return {"filled": False,
                "deferred_expired": True,
                "reason": reason,
                "expired_order_id": order.get("order_id"),
                "expired_symbol": order.get("symbol"),
                "remaining_qty": order.get("qty"),
                "deferred_order_kind": order.get("kind"),
                "alert": ("risk_reducing_order_expired_without_fill"
                          if order.get("kind") == "close" else None)}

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

    def _manage_pending_on_refusal(self, ctx, sym, pf, refusal, result):
        """RC03-P0-01 (spec 3.7): the execution gate refused the candle.
        The pending order is NOT consumed before a DOCUMENTED decision:
        - risk-reducing orders STAY queued (TTL policy) and the refusal
          is recorded as execution_data_unavailable - the system never
          claims the position was closed;
        - NEW-exposure entries are REVOKED (spec 4.4 default: a stale
          permission is not resurrected by old approval)."""
        order = self.pending.get(sym)
        result["filled"] = False
        result["execution_refused"] = True
        result["refusal"] = refusal
        result["reason"] = refusal["message"]
        if order is None:
            return
        if self._is_risk_reducing(order, sym, pf):
            # RC03-P1-05: the wall-cap expiry still applies even on a
            # refused candle - an expired order is dropped, not parked.
            expired, why = self._deferred_expired(order)
            if expired and order.get("execution_deferred"):
                self.pending.pop(sym, None)
                result.update(self._expire_deferred(order, why))
            else:
                self.pending[sym] = order
                result["execution_data_unavailable"] = True
                result["pending_order_status"] = "held_unexecutable"
        else:
            self.pending.pop(sym, None)
            result["pending_entry_revoked"] = True
            result["revoked_order_id"] = order.get("order_id")
            result["revoked_reason"] = ("entry order revoked - the candle "
                                        f"cannot drive executions "
                                        f"({refusal['code']}); a NEW signal "
                                        "on a NEW event is required "
                                        "(RC03-P0-02 4.4)")

    def _execute_fill(self, pf, sym, side, qty, price, ts, stop_dist=None,
                      is_stop=False, note=None, ctx=None, order=None):
        ctx = ctx or {}
        order = order or {}
        # v1.6-dev2 (spec P0-04): the three cost channels are applied
        # SEPARATELY and exactly once each - the fill crosses HALF the
        # quoted spread (bars are LAST/mid, never bid/ask), pays slippage
        # on top (stops multiply the slippage component only), and the
        # commission is bps of the fill notional.
        cd = self.config.cost_detail_for(sym)
        commission_bps = cd["commission_bps"]
        spread_bps = cd["spread_bps"]
        slippage_bps = cd["slippage_bps"]
        if is_stop:
            slippage_bps = slippage_bps * float(
                getattr(self.config, "stop_slippage_mult", 2.0))
        half_spread = price * spread_bps / 2.0 / 10000.0
        slip = price * slippage_bps / 10000.0
        fill = price + half_spread + slip if side == "buy" \
            else price - half_spread - slip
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
               # v1.7 R4-03: the stop model evidence travels with the
               # fill into the ledger (order -> fill -> trade provenance)
               "stop_basis": order.get("stop_basis"),
               "stop_facts": order.get("stop_facts"),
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
               "spread_bps": round(spread_bps, 4),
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
                "spread_bps": round(spread_bps, 3),
                "slippage_bps": round(slippage_bps, 3),
                "stop_order": is_stop,
                "fill_evidence": "OHLC conservative proxy" if is_stop else "bar_open",
                "fill_bar": "next_open"}

    # ------------------------------------------------------------ phase 1

    def fill_phase(self, ctx):
        """Called before decisions: pending fills at this bar's open, then
        the conservative intrabar stop evaluation.

        v1.5.2-RC-03: EVERYTHING below the gate is reachable only with a
        proven execution-eligible candle (RC03-P0-01), every pending
        order is re-validated at fill time (RC03-P0-02) and deferred
        orders expire by SESSION policy (RC03-P1-05)."""
        sym = ctx["symbol"]
        pf = ctx["agents"]["portfolio"]
        result = {"agent": "execution"}
        bar_ts = ctx.get("bar_ts")
        bars = ctx.get("bars")

        # ---- RC03-P0-01: THE EXECUTION MODE + CONTRACT GATE -------------
        contract, refusal = self._execution_gate(ctx)
        if refusal is not None:
            # spec 3.7: no pending consumption, no financial change, no
            # stop evaluation on an ineligible candle. The pending fate
            # (keep/revoke/expire) is decided and RECORDED.
            self._manage_pending_on_refusal(ctx, sym, pf, refusal, result)
            result["stop_monitoring_unavailable"] = True
            result["stop_monitoring_reason"] = refusal["code"]
            self.stop_unavailable = True
            if "filled" not in result:
                result["filled"] = False
            return result
        # v1.5.2-RC-03.1 (spec RC031-P0-03 5.3): the TWO ELIGIBILITY FACTS
        # are read INDEPENDENTLY from the contract:
        # - price_execution_eligible gates the PENDING-ORDER FILL path;
        # - stop_evaluation_eligible gates the OHLC STOP EVALUATION.
        # A False in one fact NEVER silently disables or re-enables the
        # other (5.5 acceptance: changing one fact alone must change its
        # own behaviour observably).
        price_exec_ok = contract.get("price_execution_eligible") is True
        stop_eval_ok = contract.get("stop_evaluation_eligible") is True
        price_refusal = None if price_exec_ok \
            else self._price_refusal_record(ctx, contract)
        if not price_exec_ok:
            # spec 3.7: the pending order is not consumed before a
            # DOCUMENTED decision (keep/revoke/expire is RECORDED).
            self._manage_pending_on_refusal(ctx, sym, pf, price_refusal,
                                            result)
        if not stop_eval_ok:
            # RC031-P0-03 5.3 step 5: stop evaluation is not permitted on
            # this candle - the OHLC range is NOT read for a trigger, the
            # stop_price is NEVER deleted, and the unavailability is
            # RECORDED with its reason and duration (the protection state
            # is shown honestly, never claimed as monitored).
            import time as _time
            if self.stop_unavailable:
                self.stop_unavailable_since = getattr(
                    self, "stop_unavailable_since", None) or _time.time()
            else:
                self.stop_unavailable_since = _time.time()
            self.stop_unavailable = True
            result["stop_monitoring_unavailable"] = True
            result["stop_monitoring_reason"] = "stop_evaluation_ineligible"
            result["stop_monitoring_reason_codes"] = list(
                contract.get("stop_evaluation_reason_codes") or [])
            result["stop_monitoring_unavailable_since"] = (
                self.stop_unavailable_since)
        else:
            self.stop_unavailable = False
            self.stop_unavailable_since = None
        mode = ctx.get("execution_mode")

        # 1a) fill the order queued on a previous bar, at THIS bar's open.
        #     RC03-P0-02: the order is popped only AFTER the session and
        #     eligibility re-validation - a refusal below RESTORES it or
        #     revokes it explicitly, it never silently vanishes.
        #     RC031-P0-03 5.3 step 2: the pending order is drawn from the
        #     queue ONLY when price_execution_eligible is True - a refused
        #     candle's fate was already decided and recorded above
        #     (kept/revoke/expired); the queue is not consumed here.
        order = self.pending.pop(sym, None) if price_exec_ok else None
        if order and order.get("execution_deferred"):
            # v1.5.2-RC-02 (spec P1-02 7.2) + RC03-P1-05 (spec 7): a
            # deferred order is re-evaluated at the first tradable
            # moment - it fills at the CURRENT bar's fresh open, never
            # at the price it was queued at; it EXPIRES by the SESSION
            # policy (never a fixed wall clock alone) without one, and
            # is dropped with an explicit record + alert, never recorded
            # as a fill.
            expired, why = self._deferred_expired(order)
            if expired:
                result.update(self._expire_deferred(order, why))
                order = None
            elif self._session_closed_now(ctx, mode):
                self.pending[sym] = order        # keep waiting
                result.update({"filled": False,
                               "deferred_held": True,
                               "reason": "session still closed/unassessable - "
                                         "deferred order held (re-evaluated "
                                         "at session open)"})
                order = None
            else:
                # RC03-P1-05: this is a TRADABLE (session-open) evaluation.
                # The order may miss at most deferred_max_sessions of them;
                # missing one more expires it with an explicit record.
                seen = int(order.get("open_evaluations") or 0) + 1
                order["open_evaluations"] = seen
                max_sessions = int(getattr(self.config,
                                           "deferred_max_sessions", 1))
                if seen > max_sessions:
                    result.update(self._expire_deferred(
                        order,
                        "deferred order expired (session policy): it missed "
                        f"{seen - 1} tradable session open(s) beyond its "
                        f"policy of {max_sessions} - dropped, never filled "
                        "at a stale price"))
                    order = None
            # else: session open -> the order proceeds and fills at THIS
            # bar's open below (fresh price, re-evaluated by the guards).
        elif order:
            # RC03-P0-02 (spec 4.3): SESSION RE-CHECK AT FILL for EVERY
            # order - including orders queued in an open session. If the
            # market moved to a closed/unassessable state between queue
            # and fill, the order does NOT fill as if the session were
            # still open.
            if self._session_closed_now(ctx, mode):
                if self._is_risk_reducing(order, sym, pf):
                    # spec 3.5b: a risk-reducing order is DEFERRED per
                    # the session/TTL policy - never filled at a stale
                    # price, never dropped silently.
                    import time as _time
                    cap = getattr(self.config, "deferred_order_ttl_sec",
                                  None)
                    order["execution_deferred"] = True
                    order["defer_until_session_open"] = True
                    order["deferred_at_ts"] = _time.time()
                    order["expiry_ts"] = ((_time.time() + float(cap))
                                          if cap else None)
                    order["deferred_sessions_left"] = int(getattr(
                        self.config, "deferred_max_sessions", 1))
                    self.pending[sym] = order
                    result.update({"filled": False,
                                   "execution_deferred_at_fill": True,
                                   "deferred": True,
                                   "reason": "session closed at FILL time - "
                                             "risk-reducing order deferred "
                                             "per the session/TTL policy "
                                             "(RC03-P0-02 4.3)"})
                else:
                    # spec 3.5a + 4.3: a NEW-exposure order must not fill
                    # into a closed session - revoked with a reason.
                    result.update({"filled": False,
                                   "queued_refusal":
                                       "session_closed_entry_refused_at_fill",
                                   "pending_entry_revoked": True,
                                   "revoked_order_id": order.get("order_id"),
                                   "reason": "session closed at FILL time - "
                                             "no NEW-exposure fill (RC03-P0-02 "
                                             "4.3); a new signal is required"})
                order = None

        if order:
            # RC03-P0-02 (spec 4.2 rule 6 / 4.4): ENTRY PERMISSION
            # RE-VALIDATION. An order that would add exposure fills only
            # if the CURRENT cycle's entry gate still allows it - never
            # on the approval it carried when it was queued.
            if not self._is_risk_reducing(order, sym, pf) and \
                    contract.get("entry_eligible") is not True:
                result.update({"filled": False,
                               "pending_entry_revoked": True,
                               "revoked_order_id": order.get("order_id"),
                               "entry_eligible_at_fill": contract.get(
                                   "entry_eligible"),
                               "reason": "entry permission expired - "
                                         "entry_eligible=false at FILL time; "
                                         "the order is revoked and a NEW "
                                         "signal is required (RC03-P0-02 "
                                         "4.4)"})
                order = None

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
                    elif cur * delta < 0 and abs(delta) > abs(cur) + 1e-12:
                        # RC03-P0-02 (spec 4.2 rule 9 / T17): the position
                        # changed since the order was queued - filling the
                        # old target now would REVERSE the position. The
                        # effect is reclassified and the reversal refused:
                        # an old order may never open a new/opposite
                        # exposure because the current quantity moved.
                        result.update({"filled": False,
                                       "reverse_refused": True,
                                       "position_now": cur,
                                       "order_target": float(order["qty"]),
                                       "reason": "the queued order would REVERSE the current "
                                                 "position - reclassified and refused "
                                                 "(RC03-P0-02 4.2 rule 9 / T17)"})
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
        #     RC031-P0-03 5.3 step 4: the INDEPENDENT stop gate - OHLC is
        #     read for a trigger ONLY when stop_evaluation_eligible is
        #     True, regardless of the fill-side verdict. A stale,
        #     provisional or invalid bar can never trigger a stop here.
        pos = pf.positions.get(sym)
        if pos and pos.get("qty") and pos.get("stop_price") is not None \
                and stop_eval_ok:
            if bars is None or len(bars) == 0:
                # spec 3.5c: protection state shown HONESTLY - an
                # evaluation that cannot run is never silently skipped.
                result["stop_monitoring_unavailable"] = True
                result["stop_monitoring_reason"] = "no_price_data"
                self.stop_unavailable = True
            else:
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
                if hit and not price_exec_ok:
                    # RC031-P0-03 5.3 step 6: a trigger detected on a
                    # candle whose EXECUTION price is not eligible - the
                    # fill never runs on an untrusted price, the stop
                    # state is KEPT (never deleted, never claimed as
                    # closed), and the condition is a LOUD, auditable
                    # record with an explicit alert. No fill_id is
                    # created and fill_seq is not consumed.
                    import time as _time
                    trig, px = hit
                    result["stop_triggered_execution_unavailable"] = True
                    result["stop_trigger"] = trig
                    result["stop_trigger_price"] = round(px, 6)
                    result["stop_triggered_reason_codes"] = list(
                        contract.get("execution_reason_codes") or [])
                    result["stop_triggered_at"] = _time.time()
                    result["alert"] = ("stop_triggered_execution_unavailable:"
                                       " the protection stop WAS touched on "
                                       "an ineligible candle - the position "
                                       "stays OPEN and unmonitored until a "
                                       "tradable candle (RC031-P0-03 5.3.6)")
                    result["stop_price_retained"] = round(stop, 6)
                    result["filled"] = False
                elif hit:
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
        one auditable chain (T141).

        v1.5.2-RC-03 (spec P1-06): a missing or unknown execution_mode is
        a LOUD queue refusal - never a default replay, never a silent
        pass through the session gates.
        v1.5.2-RC-03 (spec P1-05): deferred orders carry the SESSION
        policy (deferred_max_sessions); the optional wall-clock cap is an
        additional bound only."""
        sym = ctx["symbol"]
        result = {"agent": "execution"}
        mode = ctx.get("execution_mode")
        if mode is None or mode not in EXECUTION_MODES:
            result.update({"queued": False,
                           "queued_refusal": "execution_mode_missing"
                           if mode is None else "execution_mode_unknown",
                           "reason": "no execution_mode in the context - "
                                     "refusing to queue (RC03-P1-06)"
                                     if mode is None else
                                     f"unknown execution_mode {mode!r} - "
                                     "refusing to queue (RC03-P1-06)"})
            return result
        res = ctx.get("order_result") or {}
        new_order = res.get("order")
        if new_order:
            # v1.5.2-RC-02 (spec P1-02 7.2): the session-closed policy is
            # applied at QUEUE time. A NEW-exposure order in a closed/
            # unassessable session is refused outright (the risk gates
            # already refuse the decision - this is defense in depth); a
            # risk-reducing order is queued as DEFERRED with a TTL, never
            # recorded as executable now and never filled at a stale price.
            session_closed = self._session_closed_now(ctx, mode)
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
                cap = getattr(self.config, "deferred_order_ttl_sec", None)
                queued["execution_deferred"] = True
                queued["defer_until_session_open"] = True
                queued["deferred_at_ts"] = _time.time()
                # RC03-P1-05: the optional wall-clock cap travels as an
                # ADDITIONAL bound; the PRIMARY policy is the session
                # opportunity count (deferred_max_sessions).
                queued["expiry_ts"] = ((_time.time() + float(cap))
                                       if cap else None)
                queued["deferred_sessions_left"] = int(getattr(
                    self.config, "deferred_max_sessions", 1))
                result["deferred"] = True
                result["deferred_order_expiry"] = queued["expiry_ts"]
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
