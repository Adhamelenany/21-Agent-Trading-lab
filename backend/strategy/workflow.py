"""The Strategy Builder research + paper workflows (v1.9, priority 3).

Two paths, one discipline:

RESEARCH (`run_strategy_research`) - an isolated, deterministic replay
of the compiled strategy over historical bars. The design copies the
engine's own backtest contract, not a convenient shortcut:

- decisions on bar i execute at bar i+1's OPEN (next-open semantics -
  the same anti-look-ahead rule the engine's ExecutionAgent and the
  PaperBroker's event clock enforce);
- every fill pays commission + slippage + HALF the assumed spread, and
  stop fills pay the stop_slippage_mult multiplier - the SAME channels
  and multipliers the PaperBroker charges (B6: one cost model, never
  two truths about a fill);
- an intra-candle stop is checked on every bar the position is open
  (a gap through the level fills at the open, exactly like the
  broker's gap_through);
- the run ends by force-closing any open position WITH costs, and that
  position is counted as open_at_end - never reclassified as a closed
  round trip (B2);
- metrics come from agent_21's compute_metrics on COMPLETED round
  trips only, net of every fee;
- the verdict is honest: a zero-trade replay is labelled no_trades
  with its reason, and the sample is declared in-sample only - no
  out-of-sample claim is made by a single-window replay (the research
  integrity discipline: a number without its provenance is a lie).

PAPER (`strategy_paper_cycle`) - the deployment path into the isolated
paper account. The compiled strategy decides on the engine's latest
FINAL bar; the decision becomes a POSITION TARGET that passes the SAME
gate chain every other decision path runs (v1.9.1 unification: data
reading -> data quality -> session -> risk decision -> targets ->
execution), and the broker receives the delta (approved target -
current paper position) as ONE intent with the deterministic,
content-bound client_order_id
``strategy|sb:<fp16>:<symbol>:<bar_ts>:<decision>``:

- same event -> same id -> the broker's idempotency ledger replays it
  instead of duplicating it (P0-08), across restarts too;
- the ``strategy|`` prefix satisfies the origin-integrity contract
  (P0-05) - the audit trail honestly labels these as strategy orders;
- `strategy_risk_gate` (below) layers the ENGINE's own risk facts
  over the builder decision - the DQ contract BOUND to the decision
  bar (v1.9.2: bar_ts identity, entry/freshness/execution eligibility
  all proven), the session calendar, the restoration gate, the
  drawdown breaker on the account of record and the staged target
  caps (v1.9.2: the gross room is the addable headroom - the same
  delta the broker's own check allows). The strategy's SIGNAL
  is its own (it replaces the 21-agent consensus by design); the
  risk limits are NOT (PAPER-01/D5 principle, applied to the third
  path: manual paper orders and real orders already run these gates);
- the broker's OWN risk gates (kill switch, breaker, session budgets,
  exposure caps) still apply on top - the builder never bypasses
  them;
- a failed durable save raises durability_failure - a false
  acceptance is never returned (C5), the API maps it to 503.

Both paths are PURE with respect to engine state: research reads a
copy of the frame; the paper cycle reads the committed feed and the
broker, and mutates nothing but the broker (through its own audited
submit path) and the engine's DECISION portfolio, which the documented
account-of-record sync (P0-02: the paper account is the account the
gates speak for) refreshes from the committed paper state first.
"""
import math
import time

from .compiler import CompiledStrategy, compile_strategy

try:
    from ..engine.agents.agent_21_report import compute_metrics
    from ..engine.config import SEMANTICS_VERSION
    from ..engine.sessions import session_assessment
    from ..paper import PaperOrderError
    from ..paper import settings as paper_settings
except ImportError:  # 'backend' as the sys.path root
    from engine.agents.agent_21_report import compute_metrics  # type: ignore
    from engine.config import SEMANTICS_VERSION  # type: ignore
    from engine.sessions import session_assessment  # type: ignore
    from paper import PaperOrderError  # type: ignore
    from paper import settings as paper_settings  # type: ignore

RESEARCH_BARS_MIN, RESEARCH_BARS_MAX = 100, 5000


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ----------------------------------------------------------------------
# the research frame (the same honest fetch the engine's own research
# path performs - a real source with a missing feed is a HARD error,
# never a silent simulator substitution)
# ----------------------------------------------------------------------
def _research_frame(engine, symbol, bars):
    feed = engine.agents["data_feed"]
    cfg = engine.config
    if cfg.source == "real":
        if feed.real is None:
            if not getattr(cfg, "allow_simulator_fallback", False):
                raise RuntimeError(
                    "source='real' but no real feed is initialized; "
                    "refusing a silent simulator fallback (set "
                    "allow_simulator_fallback=true to permit)")
            return feed.sim.get_bars(symbol).tail(bars), \
                "simulator (fallback)"
        return feed.real.get_bars(symbol, n=bars), "real"
    return feed.sim.get_bars(symbol).tail(bars), "simulator"


# ----------------------------------------------------------------------
# the research replay
# ----------------------------------------------------------------------
def run_strategy_research(doc_or_compiled, engine, bars=500):
    """Replay the strategy over `bars` of history. Accepts a raw
    document (validated here - an invalid strategy is refused before
    any capital, even simulated, moves) or a CompiledStrategy. Returns
    the full, deterministic result record."""
    started = _now_iso()
    cfg = engine.config
    bars = int(bars)
    if not RESEARCH_BARS_MIN <= bars <= RESEARCH_BARS_MAX:
        raise ValueError(f"bars must be between {RESEARCH_BARS_MIN} and "
                         f"{RESEARCH_BARS_MAX}")

    compiled = doc_or_compiled
    if not isinstance(compiled, CompiledStrategy):
        compiled = compile_strategy(doc_or_compiled, engine_config=cfg)

    frame, source = _research_frame(engine, compiled.symbol, bars)
    if frame is None or len(frame) == 0:
        raise RuntimeError(f"no bars available for {compiled.symbol!r}")

    cd = cfg.cost_detail_for(compiled.symbol)
    stop_slippage_mult = float(getattr(cfg, "stop_slippage_mult", 2.0))
    cost_model = {
        "commission_bps": float(cd["commission_bps"]),
        "spread_bps": float(cd["spread_bps"]),
        "slippage_bps": float(cd["slippage_bps"]),
        "stop_slippage_mult": stop_slippage_mult,
        "basis": cd.get("basis"),
    }
    warmup = compiled.warmup_bars
    identity = {
        "kind": "strategy_research",
        "symbol": compiled.symbol,
        "strategy_fingerprint": compiled.fingerprint,
        "bars": bars,
        "semantics_version": SEMANTICS_VERSION,
        "source": source,
    }

    # ---- the honest short-window case: a verdict, not an exception ---
    if len(frame) < warmup + 2:
        return _research_result(
            identity, started, frame, source, cost_model, warmup,
            initial=cfg.initial_capital, equity_points=[cfg.initial_capital],
            trades=[], n_open_at_end=0, forced=False,
            verdict={"label": "no_trades",
                    "reason": "insufficient_history",
                    "detail": f"warmup needs {warmup} bars, only "
                              f"{len(frame)} available"},
            buy_hold_return_pct=None)

    values, conditions = compiled.evaluate_series(frame)

    # ------------------------------------------------------------------
    # the replay: decision on bar i's close, execution at bar i+1's
    # open, stop checked inside every bar the position is open
    # ------------------------------------------------------------------
    commission_bps = cost_model["commission_bps"]
    slippage_bps = cost_model["slippage_bps"]
    spread_bps = cost_model["spread_bps"]

    def _fill_price(ref, side, stop=False):
        half_spread = ref * spread_bps / 2.0 / 1e4
        slip = ref * (slippage_bps * stop_slippage_mult
                      if stop else slippage_bps) / 1e4
        return ref + half_spread + slip if side == "buy" \
            else ref - half_spread - slip

    cash = float(cfg.initial_capital)
    position = 0.0            # signed qty
    entry_fill = None         # signed fill price of the open trade
    entry_bar = None
    entry_ts = None
    trade_no = 0
    trades = []
    equity_points = [cash]
    open_leg_commission = 0.0
    mae = mfe = None
    pending = None            # decision awaiting next-bar-open execution
    open_at_end = 0
    forced = False

    def _close_trade(exit_fill, exit_bar, exit_ts, qty, kind, ref_price):
        """Record one completed round trip (two leg records share the
        trade_id - the same shape agent_21's metrics group on)."""
        nonlocal trade_no, entry_fill, entry_bar, entry_ts, \
            open_leg_commission, mae, mfe
        trade_no += 1
        tid = f"SB-{trade_no}"
        direction = 1.0 if qty > 0 else -1.0
        realized = (exit_fill - entry_fill) * abs(qty) * direction
        exit_commission = exit_fill * abs(qty) * commission_bps / 1e4
        trades.append({
            "trade_id": tid, "fill_id": f"{tid}-open", "kind": kind,
            "symbol": compiled.symbol,
            "side": "buy" if qty > 0 else "sell",
            "qty": round(abs(qty), 8), "price": round(entry_fill, 8),
            "commission": round(open_leg_commission, 8),
            "realized_pnl": 0.0, "trade_closed": False,
            "bar_ts": entry_ts,
        })
        trades.append({
            "trade_id": tid, "fill_id": f"{tid}-close", "kind": kind,
            "symbol": compiled.symbol,
            "side": "sell" if qty > 0 else "buy",
            "qty": round(abs(qty), 8), "price": round(exit_fill, 8),
            "commission": round(exit_commission, 8),
            "realized_pnl": round(realized, 8), "trade_closed": True,
            "closed": True,
            "duration_bars": int(exit_bar - entry_bar),
            "mae_pct": round(mae, 6) if mae is not None else None,
            "mfe_pct": round(mfe, 6) if mfe is not None else None,
            "bar_ts": exit_ts, "exit_ref_price": round(ref_price, 8),
        })
        entry_fill = entry_bar = entry_ts = None
        open_leg_commission = 0.0
        mae = mfe = None

    for i in range(warmup, len(frame)):
        row = frame.iloc[i]
        o, h = float(row["open"]), float(row["high"])
        lo, c = float(row["low"]), float(row["close"])
        ts = str(frame.index[i])

        # (a) execute the pending decision at THIS bar's open
        if pending is not None:
            decision, qty = pending
            pending = None
            if decision == "enter_long":
                fill = _fill_price(o, "buy")
                commission = fill * qty * commission_bps / 1e4
                cash -= qty * fill + commission
                position = qty
                entry_fill, entry_bar, entry_ts = fill, i, ts
                open_leg_commission = commission
                mae = mfe = 0.0
            elif decision == "enter_short":
                fill = _fill_price(o, "sell")
                commission = fill * qty * commission_bps / 1e4
                cash += qty * fill - commission
                position = -qty
                entry_fill, entry_bar, entry_ts = fill, i, ts
                open_leg_commission = commission
                mae = mfe = 0.0
            elif decision in ("exit_long", "exit_short") \
                    and position != 0.0:
                fill = _fill_price(o, "sell" if position > 0 else "buy")
                commission = fill * abs(position) * commission_bps / 1e4
                if position > 0:
                    cash += abs(position) * fill - commission
                else:
                    cash -= abs(position) * fill + commission
                _close_trade(fill, i, ts, position, "signal_exit", o)
                position = 0.0

        # (b) intra-candle stop on the (possibly just-opened) position
        if position != 0.0 and entry_fill is not None:
            stop_level = entry_fill * (1.0 - compiled.execution["stop_dist"]) \
                if position > 0 else \
                entry_fill * (1.0 + compiled.execution["stop_dist"])
            triggered, ref = _stop_trigger(position, o, h, lo, stop_level)
            if triggered:
                side = "sell" if position > 0 else "buy"
                fill = _fill_price(ref, side, stop=True)
                commission = fill * abs(position) * commission_bps / 1e4
                if position > 0:
                    cash += abs(position) * fill - commission
                else:
                    cash -= abs(position) * fill + commission
                _close_trade(fill, i, ts, position,
                             f"stop_{triggered}", ref)
                position = 0.0

        # (c) mark to market at the close
        equity_points.append(cash + position * c)
        # excursion tracking against the entry fill
        if position != 0.0 and entry_fill is not None:
            if position > 0:
                mae = min(mae, (lo / entry_fill - 1.0) * 100.0)
                mfe = max(mfe, (h / entry_fill - 1.0) * 100.0)
            else:
                mae = min(mae, (entry_fill / h - 1.0) * 100.0)
                mfe = max(mfe, (entry_fill / lo - 1.0) * 100.0)

        # (d) decide on this bar's close - execution is the NEXT bar's
        # open; a decision on the last bar cannot execute (no next bar)
        if i < len(frame) - 1 and position == 0.0:
            fired = {k: bool(s.iloc[i]) for k, s in conditions.items()}
            if fired.get("entry_long") and not fired.get("entry_short"):
                qty = compiled._size(equity_points[-1], c)
                if qty is not None:
                    pending = ("enter_long", qty)
            elif fired.get("entry_short") and not fired.get("entry_long"):
                qty = compiled._size(equity_points[-1], c)
                if qty is not None:
                    pending = ("enter_short", qty)
        elif i < len(frame) - 1 and position != 0.0:
            fired = {k: bool(s.iloc[i]) for k, s in conditions.items()}
            if position > 0 and fired.get("exit_long"):
                pending = ("exit_long", None)
            elif position < 0 and fired.get("exit_short"):
                pending = ("exit_short", None)

    # force-close whatever is still open, WITH costs (agent_20
    # discipline): settle the test, never reclassify open risk as a
    # completed round trip (B2)
    if position != 0.0:
        open_at_end = 1
        forced = True
        last_close = float(frame["close"].iloc[-1])
        side = "sell" if position > 0 else "buy"
        fill = _fill_price(last_close, side)
        commission = fill * abs(position) * commission_bps / 1e4
        if position > 0:
            cash += abs(position) * fill - commission
        else:
            cash -= abs(position) * fill + commission
        _close_trade(fill, len(frame) - 1, str(frame.index[-1]),
                     position, "forced_liquidation", last_close)
        position = 0.0
        equity_points.append(cash)

    if not trades:
        verdict = {"label": "no_trades",
                   "reason": "conditions_never_fired_or_size_too_small",
                   "detail": "no entry condition fired on a warmed-up "
                             "bar with a valid position size - this is "
                             "a no-trade result, not a 0%-return edge"}
    else:
        verdict = {"label": "traded",
                   "reason": None,
                   "detail": f"{trade_no} completed round trip(s)"}

    bars_per_year = 365.0 * 24.0 * 60.0 / float(
        getattr(cfg, "bar_minutes", 1.0) or 1.0)
    metrics = compute_metrics(
        [round(x, 8) for x in equity_points], trades,
        bars_per_year=bars_per_year) if len(equity_points) >= 3 \
        else {"note": "not enough data"}

    # costed buy & hold over the same executable window (the agent_20
    # hypothesis discipline: no edge except what survives buy&hold net)
    first_open = float(frame["open"].iloc[warmup])
    last_close = float(frame["close"].iloc[-1])
    bh_entry = _fill_price(first_open, "buy")
    bh_exit = _fill_price(last_close, "sell")
    bh_qty = float(cfg.initial_capital) / bh_entry
    bh_commission = (bh_entry * bh_qty * commission_bps / 1e4) + \
        (bh_exit * bh_qty * commission_bps / 1e4)
    bh_return = ((bh_exit - bh_entry) * bh_qty - bh_commission) / \
        float(cfg.initial_capital) * 100.0

    result = _research_result(
        identity, started, frame, source, cost_model, warmup,
        initial=cfg.initial_capital, equity_points=equity_points,
        trades=trades, n_open_at_end=open_at_end, forced=forced,
        verdict=verdict, buy_hold_return_pct=bh_return)
    result["metrics"] = metrics
    result["edge_vs_buy_hold_pct"] = round(
        metrics.get("total_return_pct", 0.0) - bh_return, 3) \
        if isinstance(metrics, dict) and "total_return_pct" in metrics \
        else None
    result["sample"] = "in_sample_only"
    result["notes"] = [
        "single-window in-sample replay - NO out-of-sample claim is "
        "made; the engine's research modes remain the validation "
        "discipline for out-of-sample evidence",
        "deterministic: identical (strategy fingerprint, bars, frame, "
        "cost model) produces identical results - no randomness "
        "anywhere in the replay",
        "all fills pay commission + slippage + half the assumed spread "
        "(stops pay the stop_slippage_mult multiplier) - the same "
        "channels the PaperBroker charges",
    ]
    return result


def _stop_trigger(position, o, h, lo, stop_level):
    """The broker's stop semantics (P0-03): an open THROUGH the level
    fills at the open (gap_through); an intra-candle touch fills at the
    level (stop)."""
    if position > 0:
        if o <= stop_level:
            return "gap_through", o
        if lo <= stop_level:
            return "stop", stop_level
    else:
        if o >= stop_level:
            return "gap_through", o
        if h >= stop_level:
            return "stop", stop_level
    return None, None


def _research_result(identity, started, frame, source, cost_model,
                     warmup, initial, equity_points, trades,
                     n_open_at_end, forced, verdict,
                     buy_hold_return_pct):
    finished = _now_iso()
    return {
        "run": {"kind": identity["kind"], "state": "completed",
                "started_at": started, "finished_at": finished,
                "config_identity": identity},
        "strategy_fingerprint": identity["strategy_fingerprint"],
        "symbol": identity["symbol"],
        "bars": identity["bars"], "source": source,
        "semantics_version": SEMANTICS_VERSION,
        "frame": {"rows": int(len(frame)),
                  "first_bar": str(frame.index[0]) if len(frame) else None,
                  "last_bar": str(frame.index[-1]) if len(frame) else None},
        "warmup_bars": warmup,
        "decision_price": "close", "execution": "next_bar_open",
        "cost_model": cost_model,
        "initial_capital": float(initial),
        "final_equity": round(float(equity_points[-1]), 8),
        "equity_points": [round(float(x), 8) for x in equity_points],
        "trades": trades,
        "n_trades_closed": len({t["trade_id"] for t in trades
                                if t.get("trade_closed")}),
        "open_at_end": n_open_at_end, "forced_liquidation": forced,
        "buy_hold_return_pct": round(buy_hold_return_pct, 3)
        if buy_hold_return_pct is not None else None,
        "verdict": verdict,
    }


# ----------------------------------------------------------------------
# the unified risk-gate chain (the 21-agent core discipline)
# ----------------------------------------------------------------------
def _account_mark_price(broker, symbol):
    """The account-of-record mark for one symbol - the same mark the
    broker's own risk check uses (the latest FINAL close, else the
    position's average entry). One truth about price, never two."""
    rec = (getattr(broker, "last_final_bar", None) or {}).get(symbol) \
        or {}
    if rec.get("final"):
        try:
            close = float(rec.get("close"))
        except (TypeError, ValueError):
            close = None
        if close is not None and math.isfinite(close) and close > 0:
            return close
    pos = (getattr(broker, "positions", None) or {}).get(symbol) or {}
    try:
        avg = float(pos.get("avg_price", 0.0) or 0.0)
    except (TypeError, ValueError):
        avg = 0.0
    return avg if math.isfinite(avg) and avg > 0 else 0.0


def _classify_impact(target, current):
    """agent_17's STAGE 2 impact classification, adapted to EXPLICIT
    strategy targets: the builder names the position it wants (the
    consensus path instead compares a sized request against a drift
    tolerance). A full step to zero is a CLOSE, a same-sign shrink is
    a REDUCE, an opposite-sign target is a REVERSE."""
    if abs(target - current) <= 1e-12:
        return "HOLD"
    if abs(target) < 1e-12:
        return "CLOSE"
    if abs(current) < 1e-12:
        return "OPEN"
    if current * target > 0:
        return "REDUCE" if abs(target) < abs(current) else "INCREASE"
    return "REVERSE"


def strategy_risk_gate(engine, broker, symbol, requested_target,
                       current_qty, price, stop_dist=None, bar_ts=None):
    """The Builder path's copy of the 21-agent gate chain (v1.9.1
    unification - strategy_paper_cycle was the last decision path that
    did not run it).

    Every other path into the market already speaks these gates: the
    engine's own strategy orders run the full pipeline (data feed
    finality -> DQ acceptance -> session eligibility -> risk manager
    decision -> target sizing), MANUAL paper orders run
    ``paper.settings.manual_paper_gate`` (PAPER-01/D5) and REAL orders
    run ``live.risk_gate.RealOrderRiskGate`` (Gate F). The builder's
    compiled strategy replaces the CONSENSUS SIGNAL by design - it may
    never replace the risk limits. This gate layers the same engine
    facts over the builder's requested target, in the chain's own
    order:

    1. DATA QUALITY - the engine's latest DQ contract for the symbol
       must exist and allow new ENTRY: BOTH ``mark_eligible`` AND the
       independent ``entry_eligible`` fact (a mark may be accepted
       while new exposure is refused); a MISSING contract is a
       refusal - the symbol has no proven eligible candle to enter on
       (the same facts the manual and real gates read). v1.9.2 (review
       P1-1/P1-2): the proof must also be FOR THE DECISION BAR - the
       contract's ``bar_ts`` must equal the decision's ``bar_ts`` (a
       contract left over from an older candle is a refusal, never
       a silently accepted stale proof), and the INDEPENDENT
       ``freshness_eligible`` and ``price_execution_eligible``
       verdicts must be PRESENT and clean - entry eligibility alone
       is not a data permission (the DQ contract computes the
       freshness verdict separately, and a mark may be accepted while
       the data is stale or the OHLC may not drive execution);
    2. SESSION - ``session_assessment`` for the symbol's class must be
       OPEN (an UNKNOWN session is refused, never treated as open);
    3. RISK DECISION - the engine's restoration gate
       (``engine.entries_allowed``: safe restore, no fault latch, no
       pending durable commit), the drawdown circuit breaker ON THE
       ACCOUNT OF RECORD (the caller syncs the paper account first -
       P0-02/P0-11; a tripped breaker FLATTENS, it never just gates -
       agent_17's semantics), the calendar evidence carried by the DQ
       contract (partial/unknown trust blocks new exposure - P0-09)
       and the strategy's own stop contract (an invalid stop is
       fail-closed - agent_17's R4-02 discipline);
    4. TARGETS - the staged decision of agent_17: classify the
       requested target's impact (OPEN / INCREASE / REDUCE / CLOSE /
       REVERSE); the entry gates bind OPEN / INCREASE / REVERSE ONLY -
       reduce and close ALWAYS pass (P0-02: a gate that prevents
       closing locks the loss in); a REVERSE under an active block is
       CLAMPED TO FLAT; and the account of record's own caps bound the
       approved target: the per-symbol ``max_position_pct`` and the
       gross-exposure room - v1.9.2 (review P1-3): the room is the
       ADDABLE headroom (cap - gross, the same delta the broker's own
       independent check allows), so the approved target's notional
       lands exactly at the broker's bound (cur_notional + room),
       never above the account's cap.

    Fail-closed everywhere: a missing engine fact or an unreachable
    limit is a refusal with a reason code, never a silently-downgraded
    approval. The returned record mirrors agent_17's RiskDecision
    contract (action / allow_new_entry / allow_increase / allow_reduce /
    allow_close / allow_reverse / requested_target / approved_target /
    block_reasons / trace) so every decision path speaks ONE language.

    Reduce/close outcomes never carry entry blocks: the de-risking
    direction is allowed even when every entry gate above refused.
    """
    requested = float(requested_target or 0.0)
    current = float(current_qty or 0.0)
    trace = []
    block_reasons = []
    facts = {"symbol": symbol, "bar_ts": bar_ts}

    def _out(action, approved, allow_new, reasons, breaker=False,
             clamped_to_flat=False, **extra):
        record = {
            "agent": "strategy_risk_gate",
            "action": action,
            "requested_target": requested,
            "approved_target": approved,
            "allow_new_entry": allow_new,
            "allow_increase": allow_new,
            "allow_reduce": True,
            "allow_close": True,
            "allow_reverse": allow_new,
            "block_reasons": list(reasons),
            "entry_block_reason": reasons[0] if reasons else None,
            "breaker": breaker,
            "clamped_to_flat": clamped_to_flat,
            "trace": trace,
        }
        record.update(facts)
        record.update(extra)
        return record

    # ---- 0. the account that executes --------------------------------
    if broker is None:
        return _out("HOLD", None, False, ["paper_disabled"])
    try:
        price = float(price)
    except (TypeError, ValueError):
        price = float("nan")
    if not (math.isfinite(price) and price > 0):
        return _out("HOLD", None, False, ["no_price_evidence"])
    facts["price"] = price

    # ---- 1. DATA QUALITY (the DQ contract) ---------------------------
    try:
        dq = engine.agents["data_quality"]
    except (KeyError, AttributeError, TypeError):
        return _out("HOLD", None, False, ["engine_unavailable"])
    contract = (getattr(dq, "last_contracts", {}) or {}).get(symbol)
    calendar_trust = None
    if not isinstance(contract, dict):
        block_reasons.append("dq_contract_missing")
        trace.append("dq_contract_missing:no_contract_for_symbol")
    else:
        calendar_trust = contract.get("calendar_trust")
        facts["dq_bar_ts"] = contract.get("bar_ts")
        facts["dq_event_id"] = contract.get("event_id")
        if contract.get("mark_eligible") is False:
            block_reasons.append("dq_not_eligible")
            trace.append("dq:mark_not_eligible")
        if contract.get("entry_eligible") is False:
            # mark eligibility is NOT entry eligibility - the DQ
            # contract can accept a mark while refusing new exposure
            block_reasons.append("dq_entry_not_eligible")
            trace.append("dq:entry_not_eligible")
        # v1.9.2 (review P1-1): the DQ proof must be FOR the decision
        # bar. The engine's own pipeline binds the contract to the
        # SAME cycle's candle by construction; this gate reads the
        # LATEST contract cross-cycle, so the binding is PROVEN,
        # never assumed - the decision bar's ts is the shared identity
        # between the strategy's decision and the engine's DQ event
        # (the contract's event_id is the ENGINE's data event id, a
        # different namespace - it travels as an audit fact). A
        # missing identity on either side, or any mismatch, is a
        # refusal: a contract left over from an OLDER candle proves
        # nothing about the bar the strategy decided on.
        if bar_ts is None:
            block_reasons.append("dq_bar_unbound")
            trace.append("dq:decision_bar_identity_missing")
        elif contract.get("bar_ts") is None:
            block_reasons.append("dq_bar_unbound")
            trace.append("dq:contract_bar_identity_missing")
        elif str(contract.get("bar_ts")) != str(bar_ts):
            block_reasons.append("dq_bar_mismatch")
            trace.append("dq:contract_for_another_bar")
        # v1.9.2 (review P1-2): entry_eligible alone is NOT a data
        # permission. The DQ contract computes freshness_eligible and
        # price_execution_eligible as INDEPENDENT verdicts - a mark
        # may be accepted and the entry gate green while the data is
        # stale or the OHLC may not drive execution. New exposure
        # from this path requires those proofs to be PRESENT and
        # clean; an absent fact is an unproven fact (fail-closed,
        # never a silent pass). The stop-evaluation verdict is the
        # EXECUTION layer's own fact (the broker owns the stop
        # trigger), not an entry permission.
        if contract.get("freshness_eligible") is not True:
            block_reasons.append("dq_data_stale")
            trace.append("dq:freshness_not_proven")
        if contract.get("price_execution_eligible") is not True:
            block_reasons.append("dq_execution_not_proven")
            trace.append("dq:price_execution_not_proven")

    # ---- 2. SESSION (the live calendar assessment) -------------------
    cfg = getattr(engine, "config", None)
    cls = (getattr(cfg, "symbol_class", {}) or {}).get(symbol, "")
    assessment = session_assessment(cls)
    session_state = assessment.get("state")
    facts["session_state"] = session_state
    if not assessment.get("session_open"):
        if not isinstance(session_state, str) or session_state in (
                "unknown", "unknown_class"):
            block_reasons.append("session_unknown")
            trace.append("session:unassessable_never_open")
        else:
            block_reasons.append("session_closed")
            trace.append(f"session:{session_state}")

    # ---- 3. RISK DECISION (the engine's own risk facts) --------------
    # 3a. the restoration gate (agent_17 P0-06): an engine that could
    #     not safely restore its state must not trade until an explicit
    #     override; reduce and close still pass.
    if not getattr(engine, "entries_allowed", True):
        block_reasons.append("state_restore_failed")
        trace.append("restore:entries_not_allowed")
    # 3b. the drawdown circuit breaker on the ACCOUNT OF RECORD (the
    #     caller synced the paper truth in first - P0-02/P0-11).
    breaker = False
    try:
        pf = engine.agents["portfolio"]
        breaker = bool(getattr(pf, "breaker_active", False))
    except (KeyError, AttributeError, TypeError):
        return _out("HOLD", None, False, ["engine_unavailable"])
    facts["breaker_tripped"] = breaker
    # 3c. the calendar evidence (agent_17 P0-09): partial/unknown trust
    #     means the engine cannot prove the day is a trading day - new
    #     exposure is refused with an auditable reason.
    if calendar_trust in ("partial", "unknown"):
        block_reasons.append("calendar_unproven")
        trace.append(f"calendar_trust:{calendar_trust}")
    facts["calendar_trust"] = calendar_trust
    # 3d. the strategy's own stop contract (fail-closed, R4-02): the
    #     compiled strategy's stop was validated at compile time - the
    #     gate re-checks it so an invalid stop is never executable.
    try:
        stop_ok = (isinstance(stop_dist, (int, float))
                   and not isinstance(stop_dist, bool)
                   and math.isfinite(float(stop_dist))
                   and float(stop_dist) > 0.0)
    except (TypeError, ValueError):
        stop_ok = False
    if not stop_ok:
        block_reasons.append("stop_contract_invalid")
        trace.append("stop:no_valid_stop_contract")
    facts["stop_dist"] = float(stop_dist) if stop_ok else None

    # ---- 4. TARGETS (the staged decision, agent_17 STAGE 2/3) --------
    action = _classify_impact(requested, current)
    if breaker:
        # FLATTEN, don't just gate (agent_17's breaker semantics): the
        # only approved target under a tripped breaker is the
        # de-risking one - the breaker never leaves exposure on.
        if abs(current) > 1e-12:
            return _out("CLOSE", 0.0, False,
                        ["circuit_breaker"], breaker=True,
                        clamped_to_flat=True, calendar_trust=calendar_trust)
        return _out("HOLD", 0.0, False, ["circuit_breaker"],
                    breaker=True, calendar_trust=calendar_trust)

    if action in ("REDUCE", "CLOSE"):
        # risk-reducing: ALWAYS allowed, even when every entry gate is
        # blocked (P0-02) - the honest entry facts travel unfiltered.
        return _out(action, requested, not block_reasons, block_reasons,
                    calendar_trust=calendar_trust)
    if action == "HOLD":
        return _out("HOLD", current, not block_reasons, block_reasons,
                    calendar_trust=calendar_trust)
    if not block_reasons:
        # clean entry gates: the account of record's own caps bound
        # the approved target (per-symbol cap + the gross room, the
        # same math agent_17 runs over the engine portfolio).
        try:
            equity = float(broker.equity())
        except (TypeError, ValueError):
            equity = float("nan")
        if not (math.isfinite(equity) and equity > 0.0):
            block_reasons.append("account_equity_invalid")
            trace.append("account:equity_not_positive")
            return _out(action, None, False, block_reasons,
                        calendar_trust=calendar_trust)
        cap_qty = float(broker.max_position_pct) * equity / price
        desired = requested
        if abs(desired) > cap_qty:
            desired = (1.0 if desired > 0 else -1.0) * cap_qty
            trace.append(f"clamp_per_symbol_cap:"
                         f"{float(broker.max_position_pct):g}")
        gross = 0.0
        for s, p in (getattr(broker, "positions", None) or {}).items():
            try:
                q = float(p.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            gross += abs(q * _account_mark_price(broker, s))
        cur_notional = abs(current) * price
        cap = float(broker.gross_exposure_cap) * equity
        # v1.9.2 (review P1-3): the gross room is the ADDABLE headroom
        # (cap - gross) - the same delta the broker's own independent
        # check allows (gross + max(delta, 0) <= cap). The old formula
        # (cap - gross + cur_notional) counted the symbol's open
        # position twice and approved targets cur_notional ABOVE the
        # account's cap - the gate then announced a target the paper
        # broker refused (the gate/broker divergence the review
        # flagged). The approved target's notional now lands exactly at
        # the broker's own bound: cur_notional + room.
        room = cap - gross
        facts["gross_exposure"] = round(gross, 8)
        facts["gross_room"] = round(room, 8)
        facts["equity"] = round(equity, 8)
        # no meaningful ADDABLE headroom left -> no new exposure
        if room <= equity * 0.005:
            block_reasons.append("gross_exposure_cap")
            trace.append(f"gross_cap:room_{room:.2f}_le_tolerance")
            return _out("HOLD", None, False, block_reasons,
                        calendar_trust=calendar_trust)
        if abs(desired) * price > cur_notional + room:
            desired = (1.0 if desired > 0 else -1.0) \
                * (cur_notional + room) / price
            trace.append("clamp_gross_exposure_room")
        return _out(action, desired, True, [],
                    calendar_trust=calendar_trust)
    if action == "REVERSE":
        # a REVERSE under an active block is CLAMPED TO FLAT (agent_17):
        # no opposite position may open while gates are blocked.
        trace.append("reverse_clamped_to_flat")
        return _out("CLOSE", 0.0, False, block_reasons,
                    clamped_to_flat=True,
                    calendar_trust=calendar_trust)
    # OPEN / INCREASE refused by an entry gate (agent_17: order=None,
    # approved_target=None - the refusal is a documented outcome)
    return _out(action, None, False, block_reasons,
                calendar_trust=calendar_trust)


# ----------------------------------------------------------------------
# the paper deployment cycle
# ----------------------------------------------------------------------
def strategy_paper_cycle(doc_or_compiled, engine, broker):
    """One strategy cycle into the isolated paper account:

    1. DATA READING - read the engine's latest committed candle for the
       symbol: a NON-FINAL bar is an abstain, never a decision on
       partial data;
    2. feed the engine's committed candles to the broker (the same
       rule the engine's own bridge follows) and SYNC the engine's
       decision portfolio from the committed PAPER state (P0-02: in
       paper mode the paper account is the account of record - the
       breaker and the target caps speak its truth);
    3. evaluate the compiled strategy (pure) on the final bar;
    4. DATA QUALITY -> SESSION -> RISK DECISION -> TARGETS: the
       decision's position target passes `strategy_risk_gate` - the
       SAME gate chain every other decision path runs. The strategy's
       SIGNAL is its own; the risk limits never are (PAPER-01/D5);
    5. EXECUTION - the APPROVED target becomes a delta against the
       CURRENT paper position and is submitted as ONE intent through
       the broker's own audited, content-bound idempotent path. The
       fill happens on the NEXT final bar's open (the broker's event
       clock, C2) - this cycle submits, it never pretends the fill
       happened.

    Returns the full cycle record (including the gate's RiskDecision
    and the account-of-record sync report). Raises PaperOrderError when
    the broker refuses the intent (the API maps it honestly).
    """
    compiled = doc_or_compiled
    if not isinstance(compiled, CompiledStrategy):
        compiled = compile_strategy(doc_or_compiled,
                                    engine_config=engine.config)
    symbol = compiled.symbol
    feed = engine.agents["data_feed"]
    df = feed.frames.get(symbol)
    if df is None or len(df) == 0:
        return {"ok": True, "decision": {"decision": "abstain",
                                         "reason": "no_data",
                                         "symbol": symbol,
                                         "target_qty": None,
                                         "event_id": None},
                "order": None, "durable": None,
                "persistence_ok": bool(broker.state().get(
                    "persistence_ok", True)),
                "note": "the engine has no bars for the symbol yet - "
                        "run engine cycles first"}
    last_ts = feed.last_final_ts.get(symbol)
    final = last_ts is not None and str(df.index[-1]) == str(last_ts)
    if not final:
        return {"ok": True, "decision": {"decision": "abstain",
                                         "reason": "bar_not_final",
                                         "symbol": symbol,
                                         "bar_ts": str(df.index[-1]),
                                         "target_qty": None,
                                         "event_id": None},
                "order": None, "durable": None,
                "persistence_ok": bool(broker.state().get(
                    "persistence_ok", True)),
                "note": "the latest bar is still forming - decisions "
                        "happen on FINAL bars only"}

    # feed the engine's committed candles FIRST (the same rule the
    # engine's own bridge follows): the broker's risk check needs the
    # current price, and the order's decision watermark must be the
    # CURRENT bar - the fill then happens on the NEXT final bar's open
    # (the event clock), never on the decision bar itself.
    paper_settings.feed_prices_from_engine(broker, engine)

    # P0-02 account of record: before the gates run, the engine's
    # DECISION portfolio (cash, positions, peak equity, drawdown
    # breaker) is updated from the committed PAPER state - the same
    # declared sync the engine's own paper cycle performs before every
    # strategy decision. The divergence report travels in the cycle.
    sync = paper_settings.sync_engine_portfolio_from_paper(engine, broker)

    state = broker.state()
    equity = float(state.get("equity", 0.0) or 0.0)
    pos_qty = float(state.get("positions", {}).get(symbol, {})
                    .get("qty", 0.0) or 0.0)
    decision = compiled.decide(df, equity=equity, position_qty=pos_qty)

    cycle = {"ok": True, "decision": decision, "order": None,
             "durable": None,
             "persistence_ok": bool(state.get("persistence_ok", True)),
             "current_position_qty": pos_qty,
             "account_of_record_sync": sync}
    if decision["decision"] == "abstain" \
            or decision.get("target_qty") is None:
        return cycle

    # ---- the unified gate chain: data quality -> session -> risk
    # decision -> targets (data reading already happened above) -------
    gate = strategy_risk_gate(
        engine, broker, symbol,
        requested_target=float(decision["target_qty"]),
        current_qty=pos_qty,
        price=float(decision.get("price") or df["close"].iloc[-1]),
        stop_dist=decision.get("stop_dist",
                               compiled.execution["stop_dist"]),
        bar_ts=decision.get("bar_ts"))
    cycle["risk_gate"] = gate
    approved = gate.get("approved_target")
    if gate["action"] == "HOLD" or approved is None:
        # the gate refused the exposure change (or approved no move) -
        # an honest, documented outcome, never a hidden error
        cycle["note"] = ("risk gate: {} - {}".format(
            gate["action"],
            ", ".join(gate["block_reasons"]) or "no change required"))
        return cycle

    target = float(approved)
    delta = target - pos_qty
    cycle["target_qty"] = target
    cycle["delta_qty"] = delta
    if abs(delta) < 1e-12:
        # already at the approved target position - no order, no
        # idempotency key spent (the paper account IS what the chain
        # approves)
        cycle["note"] = "already at the approved target position"
        return cycle

    # the deterministic identity: one (strategy, symbol, decision bar,
    # decision) is one order forever - replays hit the broker's
    # idempotency ledger instead of doubling the position. A
    # gate-clamped flatten is honestly labelled ``risk_flatten``: it is
    # the RISK CHAIN's order (the breaker or the reverse clamp), never
    # the strategy's signal.
    if gate.get("clamped_to_flat") \
            or decision.get("event_id") is None:
        event_id = compiled.event_id(
            decision.get("bar_ts") or str(df.index[-1]), "risk_flatten")
    else:
        event_id = decision["event_id"]
    side = "buy" if delta > 0 else "sell"
    intent = {
        "symbol": symbol,
        "side": side,
        "qty": abs(delta),
        "client_order_id": f"strategy|{event_id}",
        "origin": "strategy",
        "stop_dist": compiled.execution["stop_dist"],
        "stop_basis": compiled.execution["stop_basis"],
    }
    order = broker.submit_intent(intent)
    accepted = order.get("status") != "rejected"
    cycle["order"] = order
    cycle["ok"] = accepted
    # the broker's submit is atomic-durable (C5): a failed save rolls
    # the whole intent back and raises - reaching here means the order
    # record (queued OR risk-refused) is durably on disk
    cycle["durable"] = True
    cycle["note"] = ("submitted - the fill happens on the NEXT final "
                    "bar's open (the broker's event clock)")
    cycle["state"] = broker.state()
    return cycle
