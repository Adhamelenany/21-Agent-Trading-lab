"""Agent 17/21 - Risk Manager (executive).

Turns the consensus signal into a sized order or vetoes it (v1.1):
- per-trade risk sizing: notional = equity * risk_per_trade / (2*vol),
  i.e. a 2-sigma adverse move costs at most risk_per_trade of equity;
- signal-strength scaling, capped by max_position_pct per symbol;
- GROSS exposure cap across all symbols (config.gross_exposure_cap);
- drawdown circuit breaker (config.max_drawdown_pct) via the portfolio;
- one-period VaR proxy and minimum signal-strength threshold.

v1.2: the 2-sigma promise is ENFORCED - every entry order carries
stop_dist = 2*vol; the portfolio anchors a stop_price at the fill, and
this agent emits a full close order when price crosses it.

Orders are TARGETS, not deltas (v1.2): the risk manager runs BEFORE the
same cycle's pending fill, so a delta order computed here is stale by one
fill by the time it executes. Target orders (signed desired qty) and
close orders (re-derived from the CURRENT position at fill time) are
self-correcting.

v1.3 (Research Integrity Release):
- STOP TRIGGER IS INTRABAR: the stop is checked against the bar's
  high/low AND open, not just its close. The close-only check missed
  every candle that spiked through the stop and closed back above it,
  and never caught opens that gapped straight through the stop. The
  close order now records whether the open gapped through the level
  (worse fill) or the wick triggered it - execution fills it at the
  next bar's open with extra stop slippage (a triggered stop is a
  market order and pays the spread).
- THE EXPOSURE CAP CAN NO LONGER BLOCK DE-RISKING: the old code computed
  room = cap - gross and refused ANY order when room <= threshold - even
  an order that REDUCED exposure, locking losses in precisely when the
  portfolio was over its limit and most needed to shrink. Now the
  expected gross exposure AFTER the order is computed; only orders that
  INCREASE exposure are capped (scaled to the remaining room), while
  risk-reducing orders always pass.
- Mark-to-market happens in run_cycle BEFORE this stage (portfolio
  agent), so equity/cap/VaR/breaker all see the current bar's prices.

v1.4 (review acceptance #2 + Section 6.3):
- DATA-QUALITY GATE: degraded/empty data blocks NEW exposure. The
  risk-reducing paths (breaker flatten, stop-loss) run BEFORE the gate
  and always pass - a gate that locks a losing position in is worse
  than no gate.
- The fusion score is read as signal_strength (abs(score) is agreement
  strength, NOT a probability); the legacy confidence key is accepted
  for compatibility. An "abstain" consensus cannot open anything.
"""
from ..base_agent import BaseAgent


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = "Sizes/vetoes orders, enforces intrabar stops, flattens on breaker, gates on data quality."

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

        # Enforced stop-loss: INTRABAR trigger via the bar's open/low/high.
        pos = pf.positions.get(sym)
        if pos and pos.get("qty") and pos.get("stop_price"):
            o = float(bar["open"])
            lo = float(bar["low"])
            hi = float(bar["high"])
            stop = float(pos["stop_price"])
            long_hit = pos["qty"] > 0 and (lo <= stop or o <= stop)
            short_hit = pos["qty"] < 0 and (hi >= stop or o >= stop)
            if long_hit or short_hit:
                gap = (pos["qty"] > 0 and o <= stop) or (pos["qty"] < 0 and o >= stop)
                trig = "open gapped through stop" if gap else "intrabar high/low"
                out = {"agent": "risk_manager",
                       "order": {"kind": "close", "symbol": sym,
                                 "side": "sell" if pos["qty"] > 0 else "buy",
                                 "qty": round(abs(pos["qty"]), 6),
                                 "ref_price": price,
                                 "stop": True, "stop_gap": bool(gap)},
                       "reason": (f"stop-loss triggered ({trig}) @ {stop:.6f} "
                                  f"[O {o:.6f} L {lo:.6f} H {hi:.6f}] - "
                                  "fills at next bar open with stop slippage"),
                       "var_1d": round(var_1d, 2), "breaker": False, "stop": True}
                ctx["order_result"] = out
                return out

        if direction in ("neutral", "abstain") or conf < 0.2:
            out = {"agent": "risk_manager", "order": None,
                   "reason": f"consensus {direction} strength={conf:.2f} below threshold",
                   "var_1d": round(var_1d, 2), "breaker": False}
            ctx["order_result"] = out
            return out

        # v1.4 DATA-QUALITY GATE (review acceptance #2): degraded, empty or
        # stale data blocks NEW exposure. Risk-REDUCING orders were already
        # handled above (breaker flatten, stop-loss) and still pass - the
        # gate must never lock a losing position in.
        dq = ctx.get("data_quality") or {}
        if dq.get("status") in ("degraded", "empty"):
            out = {"agent": "risk_manager", "order": None,
                   "reason": (f"data-quality gate: {dq.get('status')} - "
                              "new orders blocked"),
                   "var_1d": round(var_1d, 2), "breaker": False,
                   "gate": "data_quality"}
            ctx["order_result"] = out
            return out

        # Sizing: risk budget / stop distance (2 sigma), scaled by signal strength,
        # never exceeding max_position_pct of equity per symbol.
        stop_dist = max(2.0 * vol, 1e-9)
        notional = min(pf.equity * self.config.risk_per_trade / stop_dist,
                       pf.equity * self.config.max_position_pct) * conf
        sign = 1.0 if direction == "long" else -1.0
        desired = sign * notional / price
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        if abs(desired - current) * price < pf.equity * 0.005:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "position within tolerance", "var_1d": round(var_1d, 2),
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
                           "var_1d": round(var_1d, 2), "breaker": False}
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
                   "var_1d": round(var_1d, 2), "breaker": False}
        ctx["order_result"] = out
        return out
