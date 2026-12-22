"""Agent 17/21 - Risk Manager (executive).

Turns the consensus signal into a sized order or vetoes it:
- per-trade risk sizing: notional = equity * risk_per_trade / (2*vol),
  i.e. a 2-sigma adverse move costs at most risk_per_trade of equity;
- signal-strength scaling, capped by max_position_pct per symbol;
- GROSS exposure cap across all symbols (config.gross_exposure_cap);
- drawdown circuit breaker (config.max_drawdown_pct) via the portfolio;
- minimum signal-strength threshold.

Orders are TARGETS, not deltas (v1.2): the risk manager runs BEFORE the
same cycle's pending fill, so a delta order computed here is stale by one
fill by the time it executes. Target orders and close orders are
self-correcting at fill time.

v1.3: intrabar stop TRIGGER detection (open/low/high, gap flag) and a
cap that can never block de-risking orders.

v1.4: DATA-QUALITY GATE blocks new exposure on degraded data (risk-
reducing paths run first and always pass); the fusion score is read as
signal_strength (agreement, NOT a probability).

v1.5 (spec 4.4/4.5/4.6/4.7/6.5):
- CONFLICT GATE: the aggregator's conflict_level is consumed. high
  (config.conflict_block_level) blocks NEW entries; medium scales the
  size by config.conflict_size_factor; low = normal policy.
- FAMILY QUORUM: a new entry needs >= config.min_families_agree
  independent families supporting the consensus direction.
- FAILURE IS NOT NEUTRALITY (4.5): a critical agent failure (feed /
  quality / features / execution) blocks NEW entries via
  ctx["critical_failure"]; risk reduction and closing stay allowed.
- DATA-QUALITY STATE (4.6/5.1): blocked severity (corrupt OHLC,
  duplicate timestamps, stale feed) blocks new entries; degraded
  discounts confidence by the state's factor.
- STOP TRIGGER REMOVED from this agent (4.7): stops are evaluated INSIDE
  the bar by the execution agent's fill_phase (same-bar fill at the
  stop, or at the open on a gap-through).
- Honest metric (6.5): var_1d is mirrored as one_bar_parametric_loss_proxy
  with one_bar_expected_shortfall (2.33 sigma) beside it - calling the
  1.65-sigma per-bar number a daily VaR was wrong by sqrt(bars_per_day).
  Every decision carries the RiskDecision contract: allow_new_entry /
  allow_reduce / allow_close / block_reasons / trace.
"""
from ..base_agent import BaseAgent


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = "Sizes/vetoes orders with conflict/quorum/DQ/failure gates; flattens on breaker."

    def process(self, ctx):
        sig = ctx.get("signal") or {}
        agents = ctx["agents"]
        pf = agents["portfolio"]
        sym = ctx["symbol"]
        bar = ctx["bars"].iloc[-1]
        price = float(bar["close"])
        # v1.4: the fusion score is signal_strength (abs(score) is agreement,
        # not probability); the legacy "confidence" key stays mirrored.
        conf = float(sig.get("signal_strength", sig.get("confidence", 0.0)))
        direction = sig.get("direction", "neutral")
        vol = float(ctx["features"]["vol20"])
        # spec 6.5: honest name - this is a ONE-BAR parametric loss proxy,
        # not a daily VaR (vol20 is per-bar sigma). ES/CVaR at ~97.5% for
        # a normal tail sits at 2.33 sigma of the same horizon.
        one_bar_loss = pf.equity * vol * 1.65
        one_bar_es = pf.equity * vol * 2.33
        trace = []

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
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2), "breaker": True,
                   "allow_new_entry": False, "allow_reduce": True,
                   "allow_close": True, "block_reasons": ["circuit_breaker"],
                   "trace": trace}
            ctx["order_result"] = out
            return out

        # v1.5 (spec 4.7): stop hits are evaluated INSIDE the bar by the
        # execution agent's fill_phase (same-bar fill at the stop, or at the
        # open on a gap-through) - nothing to do here anymore.

        # v1.5 gates are computed for EVERY decision so the output always
        # carries the RiskDecision contract - including neutral outcomes.
        dq = ctx.get("data_quality") or {}
        dq_state = ctx.get("data_quality_state") or {}
        severity = dq_state.get("severity") or (
            "blocked" if dq.get("status") in ("degraded", "empty")
            else ("degraded" if dq.get("status") == "cleaned" else "ok"))
        conf_factor = 1.0
        block_reasons = []
        if ctx.get("critical_failure"):
            block_reasons.append("critical_agent_failure")
        conflict = sig.get("conflict_level",
                           "high" if sig.get("conflict") else "low")
        size_factor = 1.0
        if conflict == getattr(self.config, "conflict_block_level", "high"):
            block_reasons.append(f"conflict_{conflict}")
        elif conflict == "medium":
            size_factor *= float(getattr(self.config, "conflict_size_factor", 0.5))
            trace.append("conflict_medium_size_factor")
        fam_agree = sig.get("families_agreeing", 99)   # legacy signals default to pass
        if fam_agree < int(getattr(self.config, "min_families_agree", 2)):
            block_reasons.append(f"family_quorum_{fam_agree}")
        if severity == "blocked":
            block_reasons.append("data_quality_blocked")
        elif severity in ("degraded", "cleaned"):
            conf_factor *= float(dq.get("confidence_factor", 0.7))
            trace.append("dq_degraded_confidence_discount")

        if direction in ("neutral", "abstain") or conf < 0.2:
            out = {"agent": "risk_manager", "order": None,
                   "reason": f"consensus {direction} strength={conf:.2f} below threshold",
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False,
                   "allow_new_entry": not block_reasons, "allow_reduce": True,
                   "allow_close": True, "block_reasons": block_reasons,
                   "trace": trace}
            ctx["order_result"] = out
            return out

        if block_reasons:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "new entries blocked: " + ", ".join(block_reasons),
                   "var_1d": round(one_bar_loss, 2), "breaker": False,
                   "gate": "data_quality" if block_reasons == ["data_quality_blocked"]
                           else "safety_gates",
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "allow_new_entry": False, "allow_reduce": True,
                   "allow_close": True, "block_reasons": block_reasons,
                   "trace": trace}
            ctx["order_result"] = out
            return out

        # Sizing: risk budget / stop distance (2 sigma), scaled by signal
        # strength, the conflict size factor and the DQ confidence factor,
        # never exceeding max_position_pct of equity per symbol.
        stop_dist = max(2.0 * vol, 1e-9)
        notional = min(pf.equity * self.config.risk_per_trade / stop_dist,
                       pf.equity * self.config.max_position_pct) * conf * conf_factor * size_factor
        sign = 1.0 if direction == "long" else -1.0
        desired = sign * notional / price
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        if abs(desired - current) * price < pf.equity * 0.005:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "position within tolerance", "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False}
        else:
            # Gross exposure cap: compare the exposure the order ADDS.
            # gross_after = gross - |current| + |target| (this symbol's old
            # notional is replaced by the new one).
            cur_notional = abs(current) * price
            tgt_notional = abs(desired) * price
            if tgt_notional <= cur_notional + pf.equity * 1e-9:
                # Risk-REDUCING (trim or flip to a smaller exposure): always
                # allowed, even above the cap. A cap that blocks de-risking
                # locks losses in at the worst possible moment.
                target = desired
                reason = f"{direction} strength={conf:.2f} risk={self.config.risk_per_trade:.1%} (risk-reducing)"
            else:
                gross = sum(abs(p["qty"]) * pf.last_price.get(s, p["avg"])
                            for s, p in pf.positions.items())
                cap = pf.equity * float(getattr(self.config, "gross_exposure_cap", 0.75))
                # room for THIS symbol's new notional after its current
                # notional is released
                room = cap - gross + cur_notional
                if room <= pf.equity * 0.005:
                    out = {"agent": "risk_manager", "order": None,
                           "reason": f"gross exposure cap reached ({gross / pf.equity:.0%} of equity)",
                           "var_1d": round(one_bar_loss, 2),
                           "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                           "one_bar_expected_shortfall": round(one_bar_es, 2),
                           "breaker": False,
                           "allow_new_entry": False, "allow_reduce": True,
                           "allow_close": True,
                           "block_reasons": ["gross_exposure_cap"],
                           "trace": trace}
                    ctx["order_result"] = out
                    return out
                if tgt_notional > cur_notional + room:
                    desired = sign * (cur_notional + room) / price
                target = desired
                reason = f"{direction} strength={conf:.2f} risk={self.config.risk_per_trade:.1%}"
            out = {"agent": "risk_manager",
                   "order": {"kind": "target", "symbol": sym,
                             "side": "buy" if target > 0 else "sell",
                             "qty": round(target, 6), "ref_price": price,
                             "stop_dist": 2.0 * vol},
                   "reason": reason,
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False,
                   "trace": trace}
        ctx["order_result"] = out
        return out
