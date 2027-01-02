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

v1.5 (spec 4.4/4.5/4.6/4.7/6.5): conflict gate, family quorum, failure-
is-not-neutrality, DQ state, intrabar stops moved to execution fill_phase,
honest one_bar_parametric_loss_proxy metric.

v1.5.1 (spec P0-02/P0-03/P0-06) - STAGED DECISION REDESIGN:
- STAGE 1 computes the current position and the proposed target.
- STAGE 2 classifies the ORDER IMPACT: OPEN / INCREASE / REDUCE / CLOSE /
  REVERSE (the RiskDecision contract fields allow_new_entry /
  allow_increase / allow_reduce / allow_close / allow_reverse,
  requested_target / approved_target).
- STAGE 3 applies the entry gates (critical agent failure, conflict
  quorum ordinal, family quorum fail-closed, DQ blocked, unsafe restore)
  to OPEN / INCREASE / REVERSE ONLY. A blocked gate can NEVER prevent a
  REDUCE or CLOSE: reducing from an existing position toward a smaller
  same-direction target, to flat, or to zero always passes. A REVERSE
  under an active block is CLAMPED to flat (no opposite position opens
  while any entry gate is blocked).
- CONFLICT LEVELS ARE ORDINAL (P0-03): low=0, medium=1, high=2; an entry
  is blocked when the cycle's conflict level is >= the configured block
  level (block=medium blocks medium AND high; block=high lets low/medium
  through with the medium size factor). String-equality comparison used
  to let a configured "medium" block pass "high".
- QUORUM IS FAIL-CLOSED (P0-03): a missing/invalid families_agreeing is
  a block reason ("family_quorum_missing"), never the legacy 99-pass.
- RESTORATION GATE (P0-06): when the engine restored state unsafely
  (ctx["startup_state_ok"] is False) every entry is blocked with
  "state_restore_failed" until an explicit, logged override; reduce and
  close still pass.
- A MANUAL CLOSE (ctx["manual_close"]) passes every entry gate.
"""
from datetime import datetime, timedelta, timezone

import hashlib
import json
import math

import pandas as pd

from ..base_agent import BaseAgent
from ..contracts import CONFLICT_ORDER


def _dt_now_iso():
    """v1.8 exec-spec P0-04: the stop model's calculation timestamp."""
    return datetime.now(timezone.utc).isoformat()


def _canon_float(value):
    """v1.8 exec-spec P0-04: canonical float text for the input identity
    (NaN/Inf carry their names; finite values use 12 significant digits
    so 1.0 and 1.0000000000001 never collide, and -0.0 normalizes)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "none"
    if math.isnan(v):
        return "nan"
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    s = f"{v:.12g}"
    return "0" if s in ("-0", "-0.0") else s


def _parse_utc_instant(value):
    """Canonical UTC-aware instant parser (v1.7 R4-01).

    Accepts ISO-8601 strings (Z / explicit offsets / naive = UTC), pandas
    Timestamps and datetimes; returns an aware UTC datetime or None.
    Comparison is always between INSTANTS, never raw strings."""
    if value is None:
        return None
    try:
        if isinstance(value, pd.Timestamp):
            dt = value.to_pydatetime()
        elif isinstance(value, datetime):
            dt = value
        else:
            s = str(value).strip()
            if not s:
                return None
            if s.endswith(("Z", "z")):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


class RiskManagerAgent(BaseAgent):
    id = "risk_manager"
    name = "Risk Manager"
    role = "executive"
    description = ("Staged risk decision: gates classify entry/increase vs "
                   "reduce/close; close and trim always pass; breaker flattens.")

    # v1.7 R4-02/R4-03: the stop model version stamped on every stop fact.
    STOP_MODEL_VERSION = "v1.7-stop-model"

    # ------------------------------------------------------------
    # v1.6 (Handoff P1-02 / R4): THE horizon-aware stop distance.
    # v1.7 R4-02: fail-closed term states (valid/invalid/unavailable)
    # and explicit facts; no silent 1e-9 floor.
    # ------------------------------------------------------------
    def _horizon_stop_ratio(self, ctx, bars, price, vol):
        """The single stop distance used by BOTH position sizing AND the
        order handed to Execution - one mechanism, one unit.

        Every term is a PRICE RATIO (a fraction of the entry price). The
        CONSERVATIVE maximum of the available measures wins:
        - indep_scaled_vol: stop_vol_mult * sigma_1 * sqrt(H). The
          independence assumption is DECLARED in stop_basis, never silent -
          GARCH-clustering makes the realized measure the honest one
          whenever history allows it.
        - realized_horizon_vol: stop_vol_mult * std of H-bar returns over
          the served history - NO independence assumption.
        - atr_pct: atr_stop_mult * ATR(price units) / price - the ATR is
          converted to a ratio before comparison (0 disables the term).

        v1.7 R4-02 (fail-closed): each term carries an EXPLICIT state.
        An unavailable/invalid term is recorded as a fact, never replaced
        by a tiny synthetic floor. When NO term is available the model
        returns (None, "stop_model_unavailable", facts) and the Risk
        Manager refuses NEW exposure (reduce/close stay possible).

        v1.8 exec-spec P0-04: the result is a STRUCTURED, auditable
        object - available / stop_ratio / basis / horizon_bars / terms /
        unavailable_terms / validation_errors / model_version /
        calculation_timestamp / input_data_identity. ``input_data_identity``
        is a deterministic SHA-256 over the model's INPUTS (symbol, last
        bar instant, bar count, sigma, price and the term parameters), so
        two decisions over identical inputs are provably identical and a
        changed input is visible as a changed identity.

        A stop is NEVER a promise that the loss is bounded: gaps,
        slippage and liquidity can make the realized loss larger (the
        execution side fills a gap-through at the OPEN - the worst
        executable price - and applies the stop slippage multiplier).
        Returns (stop_ratio_or_None, basis, facts)."""
        import math
        cfg = self.config
        h = int(getattr(cfg, "stop_horizon_bars", 1) or 1)
        mult = float(getattr(cfg, "stop_vol_mult", 2.0))
        atr_mult = float(getattr(cfg, "atr_stop_mult", 0.0))
        facts = {
            "stop_unit": "price_ratio",
            "model_version": self.STOP_MODEL_VERSION,
            "stop_horizon_bars": h,
            "stop_vol_mult": mult,
            "atr_stop_mult": atr_mult,
            "terms": {},
            "indep_scaled_vol_state": "unavailable",
            "realized_horizon_vol_state": "unavailable",
            "atr_state": "atr_unavailable",
        }
        terms = []
        unavailable_terms = []
        validation_errors = []
        # ---- term 1: independence-scaled sigma_1 -------------------
        try:
            sigma = float(vol)
        except Exception:
            sigma = float("nan")
        if math.isfinite(sigma) and sigma > 0:
            facts["indep_scaled_vol_state"] = "valid"
            terms.append(("indep_scaled_vol", mult * sigma * math.sqrt(h)))
        else:
            facts["indep_scaled_vol_state"] = "invalid"
            unavailable_terms.append("indep_scaled_vol")
            if sigma != sigma:
                validation_errors.append(
                    "indep_scaled_vol: sigma is NaN")
            elif sigma in (float("inf"), float("-inf")):
                validation_errors.append(
                    "indep_scaled_vol: sigma is not finite")
            else:
                validation_errors.append(
                    f"indep_scaled_vol: sigma {sigma:g} is not > 0")
        # ---- term 2: realized horizon volatility -------------------
        if bars is not None and len(bars) > h + 1:
            try:
                hret = bars["close"].pct_change(h).dropna()
                if len(hret) >= 2:
                    realized = float(hret.std())
                    if math.isfinite(realized) and realized > 0:
                        facts["realized_horizon_vol_state"] = "valid"
                        terms.append(("realized_horizon_vol",
                                       mult * realized))
                    else:
                        facts["realized_horizon_vol_state"] = "invalid"
                        unavailable_terms.append("realized_horizon_vol")
                        validation_errors.append(
                            "realized_horizon_vol: realized std over the "
                            f"served history is {realized:g} (not > 0)")
                else:
                    facts["realized_horizon_vol_state"] = "invalid"
                    unavailable_terms.append("realized_horizon_vol")
                    validation_errors.append(
                        "realized_horizon_vol: fewer than 2 complete "
                        f"{h}-bar returns in the served history")
            except Exception:
                facts["realized_horizon_vol_state"] = "unavailable"
                unavailable_terms.append("realized_horizon_vol")
                validation_errors.append(
                    "realized_horizon_vol: history unusable")
        else:
            facts["realized_horizon_vol_state"] = "unavailable"
            unavailable_terms.append("realized_horizon_vol")
            validation_errors.append(
                f"realized_horizon_vol: served history needs more than "
                f"{h + 1} bars")
        # ---- term 3: ATR(14) converted to a price ratio ------------
        if atr_mult <= 0:
            facts["atr_state"] = "atr_disabled"
        elif bars is None or len(bars) < 14:
            facts["atr_state"] = "atr_unavailable"
            unavailable_terms.append("atr_pct")
            validation_errors.append(
                "atr_pct: ATR(14) needs at least 14 bars of history")
        elif price is None or not math.isfinite(float(price)) \
                or float(price) <= 0:
            facts["atr_state"] = "atr_invalid"
            unavailable_terms.append("atr_pct")
            validation_errors.append(
                "atr_pct: reference price is not finite positive")
        else:
            try:
                from ..indicators import atr as _atr
                a = float(_atr(bars, n=14).iloc[-1])
                if math.isfinite(a) and a > 0:
                    facts["atr_state"] = "valid"
                    terms.append(("atr_pct", atr_mult * a / float(price)))
                else:
                    facts["atr_state"] = "atr_invalid"
                    unavailable_terms.append("atr_pct")
                    validation_errors.append(
                        f"atr_pct: ATR(14) value {a:g} is not finite > 0")
            except Exception:
                facts["atr_state"] = "atr_invalid"
                unavailable_terms.append("atr_pct")
                validation_errors.append("atr_pct: ATR(14) failed")
        for name, val in terms:
            facts["terms"][name] = float(val)
        if not terms:
            # every measure unavailable/invalid -> fail CLOSED (v1.7)
            facts["stop_basis"] = "stop_model_unavailable"
            facts["unavailable_terms"] = unavailable_terms
            facts["validation_errors"] = validation_errors
            self._finalize_stop_facts(ctx, facts, bars, price, vol,
                                      available=False)
            return None, "stop_model_unavailable", facts
        basis, ratio = max(terms, key=lambda t: t[1])
        facts["stop_basis"] = basis
        facts["unavailable_terms"] = unavailable_terms
        facts["validation_errors"] = validation_errors
        self._finalize_stop_facts(ctx, facts, bars, price, vol,
                                  available=True)
        return float(ratio), basis, facts

    def _finalize_stop_facts(self, ctx, facts, bars, price, vol,
                             available):
        """v1.8 exec-spec P0-04: stamp the structured-result envelope
        (spec-carrying names + the deterministic input identity)."""
        facts["available"] = bool(available)
        # spec letter: the same fact under the spec's own names
        facts["basis"] = facts["stop_basis"]
        facts["horizon_bars"] = int(facts["stop_horizon_bars"])
        facts["calculation_timestamp"] = _dt_now_iso()
        # deterministic identity over the model's INPUTS - two decisions
        # over identical inputs share an identity, any changed input
        # (symbol, last bar instant, history length, sigma, price or a
        # term parameter) changes it.
        try:
            last_ts = str(bars.index[-1]) if bars is not None \
                and len(bars) else None
        except Exception:
            last_ts = None
        identity_body = {
            "symbol": ctx.get("symbol") if isinstance(ctx, dict) else None,
            "last_bar_ts": last_ts,
            "bars": int(len(bars)) if bars is not None else 0,
            "sigma": _canon_float(vol),
            "price": _canon_float(price),
            "stop_horizon_bars": facts["stop_horizon_bars"],
            "stop_vol_mult": _canon_float(facts["stop_vol_mult"]),
            "atr_stop_mult": _canon_float(facts["atr_stop_mult"]),
            "stop_ratio_max": _canon_float(
                getattr(self.config, "stop_ratio_max", 0.5)),
            "model_version": self.STOP_MODEL_VERSION,
        }
        blob = json.dumps(identity_body, sort_keys=True,
                          separators=(",", ":"))
        facts["input_data_identity"] = hashlib.sha256(
            blob.encode()).hexdigest()[:32]

    def _bars_held(self, ctx, pf, sym):
        """v1.6 R4 / v1.7 R4-01: the position's age in COMMITTED bars.

        Counts the bars in the served history STRICTLY AFTER the entry
        bar's timestamp (an instant comparison: gaps, weekends and
        mixed timezone offsets are handled honestly). When the entry
        bar predates the served window the count is a LOWER BOUND over
        the window. Legacy states without entry_bar_ts fall back to the
        wall-clock estimate from entry_time. None = age unprovable
        (the discretionary exit is then allowed - never trapped)."""
        try:
            pos = pf.positions.get(sym) or {}
        except Exception:
            pos = {}
        bars = ctx.get("bars")
        entry_bar_ts = pos.get("entry_bar_ts")
        if entry_bar_ts is not None and bars is not None and len(bars) > 0:
            try:
                entry_dt = _parse_utc_instant(entry_bar_ts)
                if entry_dt is None:
                    return None
                count = 0
                for ix in bars.index:
                    dt = _parse_utc_instant(ix)
                    if dt is not None and dt > entry_dt:
                        count += 1
                return float(count)
            except Exception:
                return None
        # legacy fallback (no committed-bar identity on the position)
        try:
            entry_ts = pos.get("entry_time")
            cur_ts = (ctx.get("bar_ts") or ctx.get("time")
                      or (bars.index[-1] if bars is not None and len(bars)
                          else None))
            if not entry_ts or not cur_ts:
                return None
            delta = (pd.Timestamp(cur_ts) - pd.Timestamp(entry_ts))
            return float(delta / pd.Timedelta(
                minutes=float(self.config.bar_minutes)))
        except Exception:
            return None

    def process(self, ctx):
        sig = ctx.get("signal") or {}
        agents = ctx["agents"]
        pf = agents["portfolio"]
        sym = ctx["symbol"]
        bars_in = ctx.get("bars")
        if bars_in is None or len(bars_in) == 0:
            # v1.7 P0-04: an empty history is a LOUD refusal (fail-closed),
            # never a crash and never a silently sized position.
            code = "bars_empty"
            out = {"agent": "risk_manager",
                   "decision_refused": True,
                   "refusal_code": code,
                   "order": None,
                   "action": "REFUSED",
                   "reason": "empty bar history - refusing the decision "
                             "(fail-closed stop model, no price evidence)",
                   "allow_new_entry": False, "allow_increase": False,
                   "allow_reduce": False, "allow_close": False,
                   "allow_reverse": False,
                   "requested_target": None, "approved_target": None,
                   "block_reasons": [code], "trace": []}
            ctx["order_result"] = out
            return out
        bar = bars_in.iloc[-1]
        price = float(bar["close"])
        # v1.4: the fusion score is signal_strength (abs(score) is agreement,
        # not probability); the legacy "confidence" key stays mirrored.
        conf = float(sig.get("signal_strength", sig.get("confidence", 0.0)))
        direction = sig.get("direction", "neutral")
        vol = float(ctx["features"]["vol20"])
        # v1.6 R4 / v1.7 P0-04+R4-02+R4-04: the horizon-aware stop distance.
        # A failed stop model NEVER produces a synthetic 1e-9 floor: the
        # ratio is None and a block reason is declared.
        stop_ratio, stop_basis, stop_model_facts = self._horizon_stop_ratio(
            ctx, bars_in, price, vol)
        stop_facts = dict(stop_model_facts)
        stop_facts["terms"] = dict(stop_model_facts.get("terms", {}))
        stop_facts["stop_ratio"] = stop_ratio
        stop_facts["stop_basis"] = stop_basis
        stop_model_ok = stop_ratio is not None
        stop_dist = float(stop_ratio) if stop_model_ok else 0.0
        stop_ratio_max = float(getattr(self.config, "stop_ratio_max", 0.5))
        stop_ratio_too_wide = bool(
            stop_model_ok and stop_dist > stop_ratio_max)
        # spec 6.5: honest name - this is a ONE-BAR parametric loss proxy,
        # not a daily VaR (vol20 is per-bar sigma). ES/CVaR at ~97.5% for
        # a normal tail sits at 2.33 sigma of the same horizon.
        one_bar_loss = pf.equity * vol * 1.65
        one_bar_es = pf.equity * vol * 2.33
        trace = []
        # v1.5.2 (spec P0-09): the calendar trust is read ONCE, before any
        # return path - every RiskDecision carries it (3.5).
        # FIC-03 5.5 (fail-closed): the trust default depends on the
        # EXPLICIT execution mode (5.4.1) - never on a permissive
        # constant:
        # - LIVE: a missing/non-dict DQ state, a missing trust field or
        #   an unsupported trust value is "unknown" -> entry refused
        #   (5.5.3). not_applicable in live comes ONLY from a successful
        #   assessment of an exempt class (crypto) - freshness/DQ checks
        #   still apply.
        # - REPLAY/BACKTEST: the documented exemption (5.4.8) - the
        #   historical timestamps are not calendar-gated.
        # v1.5.2-RC-03.1 (spec RC031-P1-02 9.2): NO default replay. A
        # missing execution_mode (or an unknown one) is a LOUD refusal -
        # the decision is refused, no order is produced, and nothing
        # downstream may treat the refusal as an analytical result. A
        # standalone call without a mode can never produce an
        # executable artifact (T29).
        from ..config import EXECUTION_MODES as _MODES
        mode = ctx.get("execution_mode")
        if mode is None or mode not in _MODES:
            code = ("execution_mode_missing" if mode is None
                    else "execution_mode_unknown")
            out = {"agent": "risk_manager",
                   "decision_refused": True,
                   "refusal_code": code,
                   "order": None,
                   "action": "REFUSED",
                   "reason": ("no execution_mode in the context - refusing "
                              "the decision (RC031-P1-02: a missing mode is "
                              "never a default replay)" if mode is None else
                              f"unknown execution_mode {mode!r} - refusing "
                              f"the decision (allowed: "
                              f"{', '.join(_MODES)})"),
                   "allow_new_entry": False, "allow_increase": False,
                   "allow_reduce": False, "allow_close": False,
                   "allow_reverse": False,
                   "requested_target": None, "approved_target": None,
                   "block_reasons": [code],
                   "trace": []}
            ctx["order_result"] = out
            return out
        dq_early = ctx.get("data_quality_state") \
            if isinstance(ctx.get("data_quality_state"), dict) else {}
        cal_trust = dq_early.get("calendar_trust")
        if cal_trust not in ("verified", "partial", "unknown", "not_applicable"):
            cal_trust = "unknown" if mode == "live" else "not_applicable"
        session_state = dq_early.get("session_state")
        calendar_coverage = dq_early.get("calendar_coverage")
        # v1.5.2-RC-02 (spec P1-02 7.2/7.3): the DECISION and the EXECUTION
        # are separate facts. The session evidence comes ONLY from the DQ
        # state (the Session Calendar Service is its single producer - the
        # risk manager never re-computes the calendar). A closed or
        # unassessable session in LIVE/PAPER forbids NEW exposure and
        # defers (never fakes) the execution of risk-reducing orders; in
        # SIMULATOR/REPLAY the timeline is the disclosed simulated/replayed
        # clock (agent_04 time-acceleration contract), so the session facts
        # travel with the decision WITHOUT gating it.
        session_checked_at = datetime.now(timezone.utc).isoformat()
        session_closed_now = (
            mode in ("live", "paper")
            and (not isinstance(session_state, str)
                 or session_state.startswith("closed")
                 or session_state in ("unknown", "unknown_class")))
        # v1.5.2-RC-03 (spec P1-05): the optional wall-clock cap - None
        # means the SESSION policy governs (deferred_max_sessions); the
        # informational defer_expiry_ts is only computed when a cap is set.
        _ttl = getattr(self.config, "deferred_order_ttl_sec", None)

        def _exec_facts(has_order, reducing):
            """P1-02 7.3 execution facts: order_executable_now /
            execution_deferred / defer_until_session_open / expiry."""
            if not has_order:
                return {"execution_deferred": False,
                        "order_executable_now": False,
                        "defer_until_session_open": False}
            if session_closed_now and reducing:
                facts = {"execution_deferred": True,
                         "order_executable_now": False,
                         "defer_until_session_open": True,
                         "defer_policy": (
                             f"max_{int(getattr(self.config, 'deferred_max_sessions', 1))}"
                             "_session_opens"
                             + (f"+{float(_ttl):g}s_cap" if _ttl else ""))}
                if _ttl:
                    facts["defer_expiry_ts"] = (
                        datetime.now(timezone.utc)
                        + timedelta(seconds=float(_ttl))).isoformat()
                return facts
            return {"execution_deferred": False,
                    "order_executable_now": not session_closed_now,
                    "defer_until_session_open": False}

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
                   "calendar_trust": cal_trust, "session_state": session_state,
                   "calendar_coverage": calendar_coverage,
                   "decision_mode": mode,
                   "session_checked_at": session_checked_at,
                   "entry_block_reason": "circuit_breaker",
                   **_exec_facts(close is not None, True),
                   "action": "CLOSE" if close else "HOLD",
                   "allow_new_entry": False, "allow_increase": False,
                   "allow_reduce": True, "allow_close": True,
                   "allow_reverse": False,
                   "requested_target": None, "approved_target": 0.0 if close else None,
                   "block_reasons": ["circuit_breaker"], "trace": trace,
                   "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
                   "stop_basis": stop_basis, "stop_facts": stop_facts}
            ctx["order_result"] = out
            return out

        # ------------------------------------------------ v1.5.1 STAGE 1:
        # entry gates are computed for EVERY decision so the output always
        # carries the RiskDecision contract - including neutral outcomes.
        dq = ctx.get("data_quality") or {}
        dq_state = ctx.get("data_quality_state") or {}
        severity = dq_state.get("severity") or (
            "blocked" if dq.get("status") in ("degraded", "empty")
            else ("degraded" if dq.get("status") == "cleaned" else "ok"))
        conf_factor = 1.0
        block_reasons = []
        # v1.7 P0-04/R4-04: the stop model gates NEW exposure only
        # (allow_reduce / allow_close are NEVER affected).
        if not stop_model_ok:
            block_reasons.append("stop_model_unavailable")
            trace.append("stop_model_unavailable:no_valid_term")
        elif stop_ratio_too_wide:
            block_reasons.append("stop_ratio_out_of_range")
            trace.append(
                f"stop_ratio_out_of_range:{stop_dist:.6g}>{stop_ratio_max:g}")
        if ctx.get("critical_failure"):
            block_reasons.append("critical_agent_failure")
        conflict = sig.get("conflict_level",
                           "high" if sig.get("conflict") else "low")
        size_factor = 1.0
        # v1.5.1 (P0-03): ORDINAL comparison - the configured block level
        # blocks that level and any STRONGER level. An unknown level is
        # treated as high (fail-closed).
        block_lvl = getattr(self.config, "conflict_block_level", "high")
        conflict_rank = CONFLICT_ORDER.get(conflict, CONFLICT_ORDER["high"])
        block_rank = CONFLICT_ORDER.get(block_lvl, CONFLICT_ORDER["high"])
        if conflict_rank >= block_rank:
            block_reasons.append(f"conflict_{conflict}")
            trace.append(f"conflict_ordinal:{conflict_rank}>={block_rank}")
        elif conflict_rank == CONFLICT_ORDER["medium"]:
            size_factor *= float(getattr(self.config, "conflict_size_factor", 0.5))
            trace.append("conflict_medium_size_factor")
        # v1.5.1 (P0-03): FAIL-CLOSED quorum. A missing / non-numeric
        # families_agreeing is BLOCKING - the legacy 99 default let a
        # signal without quorum evidence pass.
        fam_agree = sig.get("families_agreeing")
        if fam_agree is None or not isinstance(fam_agree, (int, float)):
            block_reasons.append("family_quorum_missing")
            trace.append("family_quorum_field_missing")
        elif int(fam_agree) < int(getattr(self.config, "min_families_agree", 2)):
            block_reasons.append(f"family_quorum_{int(fam_agree)}")
        if severity == "blocked":
            block_reasons.append("data_quality_blocked")
        elif severity in ("degraded", "cleaned"):
            conf_factor *= float(dq.get("confidence_factor", 0.7))
            trace.append("dq_degraded_confidence_discount")
        # v1.5.2 (spec P0-09): CALENDAR/SESSION EVIDENCE GATE. partial/unknown
        # trust means the engine CANNOT PROVE the day is a trading day (or
        # has no template at all) - OPEN/INCREASE/REVERSE are refused with
        # an auditable reason. Reduce/close pass (3.3: never weaken the
        # de-risking path because of missing calendar evidence). The trust
        # grade comes from the DQ state's own field (the Session Calendar
        # Service is its only producer) - the risk manager never guesses
        # and never re-calls the calendar itself. FIC-03 5.5.3: ANY value
        # outside the known enum has already been mapped to "unknown"
        # above, so an unverifiable calendar can never slip through.
        if cal_trust in ("partial", "unknown"):
            block_reasons.append("calendar_unproven")
            trace.append(f"calendar_trust:{cal_trust}")
        # v1.5.1 (P0-06): restoration gate - an engine that could not
        # safely restore its state must not trade until an explicit,
        # logged override (engine.clear_safe_mode). Reduce/close pass.
        if not ctx.get("startup_state_ok", True):
            block_reasons.append("state_restore_failed")
        # v1.5.2-RC-02 (spec P1-02 7.2): SESSION POLICY on entries. In
        # live/paper a closed session (or an unassessable one) can never
        # produce a NEW executable order; REDUCE/CLOSE are never gated by
        # this (their execution is deferred by the queue policy, not
        # refused). Crypto's not_applicable calendar does NOT exempt the
        # session check itself - a crypto session is always "open" by its
        # own template, and every other quality/freshness check still
        # applies (spec 7.2 not_applicable clause).
        if mode in ("live", "paper"):
            if isinstance(session_state, str) and session_state.startswith("closed"):
                block_reasons.append("session_closed")
            if not isinstance(session_state, str) or session_state in (
                    "unknown", "unknown_class"):
                block_reasons.append("session_unknown")
        # v1.5.2-RC-02 (spec 5.3 Phase G): entry_eligible is an INDEPENDENT
        # contract fact produced by DQ - when present it can only REFUSE a
        # new exposure, never grant one that the gates above refused.
        dq_contract = ctx.get("data_quality_contract") or {}
        if dq_contract and not dq_contract.get("entry_eligible", True):
            block_reasons.append("entry_not_eligible")

        allow_new_entry = not block_reasons
        allow_reduce = allow_close = True          # gates NEVER block de-risking
        allow_increase = allow_new_entry
        allow_reverse = allow_new_entry            # a reverse opens NEW exposure

        # ------------------------------------------------ v1.5.1 STAGE 2:
        # classify the order impact BEFORE any gate is applied.
        current = pf.positions.get(sym, {}).get("qty", 0.0)
        desired = current                          # default: no change
        requested = None
        if direction in ("long", "short") and conf >= 0.2:
            if stop_model_ok and not stop_ratio_too_wide:
                notional = min(
                    pf.equity * self.config.risk_per_trade / stop_dist,
                    pf.equity * self.config.max_position_pct) \
                    * conf * conf_factor * size_factor
            else:
                # the entry is REFUSED by the stop gate; still compute a
                # bounded requested target for classification/audit (never
                # divide by a zero/huge stop ratio)
                notional = (pf.equity * self.config.max_position_pct
                            * conf * conf_factor * size_factor)
            sign = 1.0 if direction == "long" else -1.0
            requested = sign * notional / price
        manual_close = bool(ctx.get("manual_close"))

        def _classify(target):
            """Impact classification for a proposed target vs current."""
            if abs(target - current) * price < pf.equity * 0.005:
                return "HOLD"
            if manual_close and abs(current) > 0:
                return "CLOSE"
            if abs(current) < 1e-12:
                return "OPEN" if abs(target) > 0 else "HOLD"
            if current * target > 0 or abs(target) < 1e-12:
                # same direction, or clamped to flat
                return "REDUCE" if abs(target) < abs(current) else "INCREASE"
            return "REVERSE"                       # opposite sign target

        action = "HOLD"
        if requested is not None:
            desired = requested
            action = _classify(desired)
            # a REVERSE under an active entry block is clamped to FLAT:
            # no opposite position may open while gates are blocked.
            if action == "REVERSE" and not allow_reverse:
                desired = 0.0
                action = "CLOSE"
                trace.append("reverse_clamped_to_flat")
        if manual_close and abs(current) > 0:
            action = "CLOSE"
            desired = 0.0
            requested = 0.0

        # ------------------------------------------------ v1.6 R4:
        # MINIMUM HOLDING - applies ONLY to the discretionary
        # strategy-consensus exit/reversal: a REVERSE, or a REDUCE all
        # the way to ZERO (the consensus saying "get out"), born under
        # CLEAN entry gates. It NEVER blocks a stop-loss (execution
        # side, not routed through this gate), the circuit breaker /
        # kill switch (portfolio/engine level), a manual close, a forced
        # liquidation, the de-risking REDUCE path, the
        # reverse-clamped-to-flat de-risk conversion, or an exit while
        # entry gates are blocked (a blocked-gate exit is de-risking).
        min_hold = int(getattr(self.config, "min_holding_bars", 0) or 0)
        full_discretionary_exit = (
            action == "REVERSE"
            or (action == "REDUCE" and abs(desired) < 1e-12))
        if min_hold > 0 and full_discretionary_exit \
                and not manual_close and allow_new_entry:
            held = self._bars_held(ctx, pf, sym)
            if held is not None and held < float(min_hold):
                trace.append(
                    f"min_holding_bars:{held:.0f}<{min_hold}")
                out = {"agent": "risk_manager", "order": None,
                       "reason": ("strategy-consensus exit deferred by "
                                  f"min_holding_bars ({held:.0f} < "
                                  f"{min_hold}) - safety exits are "
                                  "NEVER blocked by this policy"),
                       "var_1d": round(one_bar_loss, 2),
                       "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                       "one_bar_expected_shortfall": round(one_bar_es, 2),
                       "breaker": False, "calendar_trust": cal_trust,
                       "session_state": session_state,
                       "calendar_coverage": calendar_coverage,
                       "decision_mode": mode,
                       "session_checked_at": session_checked_at,
                       "entry_block_reason": None,
                       **_exec_facts(False, False),
                       "action": "HOLD",
                       "allow_new_entry": allow_new_entry,
                       "allow_increase": allow_increase,
                       "allow_reduce": True, "allow_close": True,
                       "allow_reverse": allow_reverse,
                       "requested_target": requested,
                       "approved_target": current,
                       "block_reasons": ["min_holding_bars"],
                       "trace": trace,
                       "stop_dist": (round(stop_dist, 8)
                                     if stop_model_ok else None),
                       "stop_basis": stop_basis, "stop_facts": stop_facts}
                ctx["order_result"] = out
                return out

        # ------------------------------------------------ v1.5.1 STAGE 3:
        # apply the gates to OPEN / INCREASE / REVERSE only.
        if action in ("OPEN", "INCREASE") and not allow_new_entry:
            out = {"agent": "risk_manager", "order": None,
                   "reason": "new entries blocked: " + ", ".join(block_reasons),
                   "var_1d": round(one_bar_loss, 2), "breaker": False,
                   "gate": "data_quality" if block_reasons == ["data_quality_blocked"]
                           else "safety_gates",
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "calendar_trust": cal_trust, "session_state": session_state,
                   "calendar_coverage": calendar_coverage,
                   "decision_mode": mode,
                   "session_checked_at": session_checked_at,
                   "entry_block_reason": block_reasons[0] if block_reasons else None,
                   **_exec_facts(False, False),
                   "action": action,
                   "allow_new_entry": False, "allow_increase": False,
                   "allow_reduce": True, "allow_close": True,
                   "allow_reverse": False,
                   "requested_target": requested,
                   "approved_target": None,
                   "block_reasons": block_reasons, "trace": trace,
                   "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
                   "stop_basis": stop_basis, "stop_facts": stop_facts}
            ctx["order_result"] = out
            return out

        if action in ("REDUCE", "CLOSE"):
            # risk-reducing: ALWAYS allowed, even when every entry gate is
            # blocked (P0-02: a gate that prevents closing locks the loss
            # in). Note the sizing still uses the gated confidence factor,
            # so a blocked consensus reduces toward a smaller, safer target.
            if action == "CLOSE":
                # an explicit CLOSE emits a close order for the WHOLE
                # position (self-correcting at fill), never a zero-qty target
                target = 0.0
                order = {"kind": "close", "symbol": sym,
                         "side": "sell" if current > 0 else "buy",
                         "qty": round(abs(current), 6), "ref_price": price}
            else:
                target = desired
                order = {"kind": "target", "symbol": sym,
                         "side": "buy" if target > 0 else "sell",
                         "qty": round(target, 6), "ref_price": price}
                if stop_model_ok:
                    order["stop_dist"] = stop_dist
                    order["stop_basis"] = stop_basis
                    order["stop_facts"] = stop_facts
            out = {"agent": "risk_manager",
                   "order": order,
                   "reason": (f"manual close under active gates"
                              if manual_close else
                              f"{direction} strength={conf:.2f} "
                              f"risk={self.config.risk_per_trade:.1%} (risk-reducing)"),
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
                   "calendar_coverage": calendar_coverage,
                   "decision_mode": mode,
                   "session_checked_at": session_checked_at,
                   "entry_block_reason": block_reasons[0] if block_reasons else None,
                   **_exec_facts(True, True),
                   "action": action,
                   "allow_new_entry": allow_new_entry,
                   "allow_increase": allow_increase,
                   "allow_reduce": True, "allow_close": True,
                   "allow_reverse": allow_reverse,
                   "requested_target": requested,
                   "approved_target": target,
                   "block_reasons": block_reasons, "trace": trace,
                   "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
                   "stop_basis": stop_basis, "stop_facts": stop_facts}
            ctx["order_result"] = out
            return out

        if action == "REVERSE":
            # full reverse with clean gates: sizing cap check first
            cur_notional = abs(current) * price
            tgt_notional = abs(desired) * price
            gross = sum(abs(p["qty"]) * pf.last_price.get(s, p["avg"])
                        for s, p in pf.positions.items())
            cap = pf.equity * float(getattr(self.config, "gross_exposure_cap", 0.75))
            # v1.9.2 (review P1-3): room is the ADDABLE headroom
            # (cap - gross). The old formula (cap - gross + cur_notional)
            # counted the symbol's open position twice and approved
            # targets cur_notional ABOVE the account's cap - the
            # broker's own independent check then refused the risk
            # manager's approved order (gate/broker divergence).
            room = cap - gross
            if room <= pf.equity * 0.005:
                out = {"agent": "risk_manager", "order": None,
                       "reason": f"gross exposure cap reached ({gross / pf.equity:.0%} of equity)",
                       "var_1d": round(one_bar_loss, 2),
                       "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                       "one_bar_expected_shortfall": round(one_bar_es, 2),
                       "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
                       "calendar_coverage": calendar_coverage,
                       "decision_mode": mode,
                       "session_checked_at": session_checked_at,
                       "entry_block_reason": "gross_exposure_cap",
                       **_exec_facts(False, False),
                       "action": "HOLD",
                       "allow_new_entry": False, "allow_increase": False,
                       "allow_reduce": True, "allow_close": True,
                       "allow_reverse": False,
                       "requested_target": requested, "approved_target": None,
                       "block_reasons": ["gross_exposure_cap"], "trace": trace,
                       "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
                       "stop_basis": stop_basis, "stop_facts": stop_facts}
                ctx["order_result"] = out
                return out
            if tgt_notional > cur_notional + room:
                desired = (1.0 if direction == "long" else -1.0) \
                    * (cur_notional + room) / price
            out = {"agent": "risk_manager",
                   "order": {"kind": "target", "symbol": sym,
                             "side": "buy" if desired > 0 else "sell",
                             "qty": round(desired, 6), "ref_price": price,
                             "stop_dist": stop_dist, "stop_basis": stop_basis,
                             "stop_facts": stop_facts},
                   "reason": f"{direction} strength={conf:.2f} risk={self.config.risk_per_trade:.1%}",
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
                   "calendar_coverage": calendar_coverage,
                   "decision_mode": mode,
                   "session_checked_at": session_checked_at,
                   "entry_block_reason": None,
                   **_exec_facts(True, False),
                   "action": "REVERSE",
                   "allow_new_entry": True, "allow_increase": True,
                   "allow_reduce": True, "allow_close": True,
                   "allow_reverse": True,
                   "requested_target": requested,
                   "approved_target": desired,
                   "block_reasons": [], "trace": trace,
                   "stop_dist": round(stop_dist, 8), "stop_basis": stop_basis,
                   "stop_facts": stop_facts}
            ctx["order_result"] = out
            return out

        # OPEN / INCREASE with clean gates (the normal entry path): gross
        # exposure cap check - compare the exposure the order ADDS.
        if action in ("OPEN", "INCREASE"):
            cur_notional = abs(current) * price
            tgt_notional = abs(desired) * price
            gross = sum(abs(p["qty"]) * pf.last_price.get(s, p["avg"])
                        for s, p in pf.positions.items())
            cap = pf.equity * float(getattr(self.config, "gross_exposure_cap", 0.75))
            # v1.9.2 (review P1-3): room is the ADDABLE headroom
            # (cap - gross) - the delta the order adds may not exceed
            # it. The old formula (cap - gross + cur_notional) counted
            # the symbol's open position twice and approved targets
            # cur_notional ABOVE the account's cap (the comment above
            # said "compare the exposure the order ADDS" - the old room
            # never actually was that delta).
            room = cap - gross
            if room <= pf.equity * 0.005:
                out = {"agent": "risk_manager", "order": None,
                       "reason": f"gross exposure cap reached ({gross / pf.equity:.0%} of equity)",
                       "var_1d": round(one_bar_loss, 2),
                       "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                       "one_bar_expected_shortfall": round(one_bar_es, 2),
                       "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
                       "calendar_coverage": calendar_coverage,
                       "decision_mode": mode,
                       "session_checked_at": session_checked_at,
                       "entry_block_reason": "gross_exposure_cap",
                       **_exec_facts(False, False),
                       "action": "HOLD",
                       "allow_new_entry": False, "allow_increase": False,
                       "allow_reduce": True, "allow_close": True,
                       "allow_reverse": False,
                       "requested_target": requested, "approved_target": None,
                       "block_reasons": ["gross_exposure_cap"], "trace": trace,
                       "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
                       "stop_basis": stop_basis, "stop_facts": stop_facts}
                ctx["order_result"] = out
                return out
            if tgt_notional > cur_notional + room:
                desired = (1.0 if direction == "long" else -1.0) \
                    * (cur_notional + room) / price
            out = {"agent": "risk_manager",
                   "order": {"kind": "target", "symbol": sym,
                             "side": "buy" if desired > 0 else "sell",
                             "qty": round(desired, 6), "ref_price": price,
                             "stop_dist": stop_dist, "stop_basis": stop_basis,
                             "stop_facts": stop_facts},
                   "reason": f"{direction} strength={conf:.2f} risk={self.config.risk_per_trade:.1%}",
                   "var_1d": round(one_bar_loss, 2),
                   "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
                   "one_bar_expected_shortfall": round(one_bar_es, 2),
                   "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
                   "calendar_coverage": calendar_coverage,
                   "decision_mode": mode,
                   "session_checked_at": session_checked_at,
                   "entry_block_reason": None,
                   **_exec_facts(True, False),
                   "action": action,
                   "allow_new_entry": True, "allow_increase": True,
                   "allow_reduce": True, "allow_close": True,
                   "allow_reverse": True,
                   "requested_target": requested,
                   "approved_target": desired,
                   "block_reasons": [], "trace": trace,
                   "stop_dist": round(stop_dist, 8), "stop_basis": stop_basis,
                   "stop_facts": stop_facts}
            ctx["order_result"] = out
            return out

        # HOLD (within tolerance / neutral consensus)
        out = {"agent": "risk_manager", "order": None,
               "reason": (f"consensus {direction} strength={conf:.2f} below threshold"
                          if direction in ("neutral", "abstain") or conf < 0.2
                          else "position within tolerance"),
               "var_1d": round(one_bar_loss, 2),
               "one_bar_parametric_loss_proxy": round(one_bar_loss, 2),
               "one_bar_expected_shortfall": round(one_bar_es, 2),
               "breaker": False, "calendar_trust": cal_trust, "session_state": session_state,
               "calendar_coverage": calendar_coverage,
               "decision_mode": mode,
               "session_checked_at": session_checked_at,
               "entry_block_reason": block_reasons[0] if block_reasons else None,
               **_exec_facts(False, False),
               "action": "HOLD",
               "allow_new_entry": allow_new_entry,
               "allow_increase": allow_increase,
               "allow_reduce": True, "allow_close": True,
               "allow_reverse": allow_reverse,
               "requested_target": requested,
               "approved_target": None,
               "block_reasons": block_reasons, "trace": trace,
               "stop_dist": round(stop_dist, 8) if stop_model_ok else None,
               "stop_basis": stop_basis, "stop_facts": stop_facts}
        ctx["order_result"] = out
        return out
