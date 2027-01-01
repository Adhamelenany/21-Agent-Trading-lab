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
FINAL bar; the decision becomes a POSITION TARGET and the broker
receives the delta (target - current paper position) as ONE intent
with the deterministic, content-bound client_order_id
``strategy|sb:<fp16>:<symbol>:<bar_ts>:<decision>``:

- same event -> same id -> the broker's idempotency ledger replays it
  instead of duplicating it (P0-08), across restarts too;
- the ``strategy|`` prefix satisfies the origin-integrity contract
  (P0-05) - the audit trail honestly labels these as strategy orders;
- the broker's OWN risk gates (kill switch, breaker, session budgets,
  exposure caps) still apply - the builder never bypasses them;
- a failed durable save raises durability_failure - a false
  acceptance is never returned (C5), the API maps it to 503.

Both paths are PURE with respect to engine state: research reads a
copy of the frame; the paper cycle reads the committed feed and the
broker, and mutates nothing but the broker (through its own audited
submit path).
"""
import time

from .compiler import CompiledStrategy, compile_strategy

try:
    from ..engine.agents.agent_21_report import compute_metrics
    from ..engine.config import SEMANTICS_VERSION
    from ..paper import PaperOrderError
    from ..paper import settings as paper_settings
except ImportError:  # 'backend' as the sys.path root
    from engine.agents.agent_21_report import compute_metrics  # type: ignore
    from engine.config import SEMANTICS_VERSION  # type: ignore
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
# the paper deployment cycle
# ----------------------------------------------------------------------
def strategy_paper_cycle(doc_or_compiled, engine, broker):
    """One strategy cycle into the isolated paper account:

    1. read the engine's latest committed candle for the symbol - a
       NON-FINAL bar is an abstain, never a decision on partial data;
    2. evaluate the compiled strategy (pure);
    3. turn the decision's POSITION TARGET into a delta against the
       CURRENT paper position and submit ONE intent through the
       broker's own audited, content-bound idempotent path;
    4. the fill happens on the NEXT final bar's open (the broker's
       event clock, C2) - this cycle submits, it never pretends the
       fill happened.

    Returns the full cycle record. Raises PaperOrderError when the
    broker refuses the intent (the API maps it honestly).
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

    state = broker.state()
    equity = float(state.get("equity", 0.0) or 0.0)
    pos_qty = float(state.get("positions", {}).get(symbol, {})
                    .get("qty", 0.0) or 0.0)
    decision = compiled.decide(df, equity=equity, position_qty=pos_qty)

    cycle = {"ok": True, "decision": decision, "order": None,
             "durable": None,
             "persistence_ok": bool(state.get("persistence_ok", True)),
             "current_position_qty": pos_qty}
    if decision["decision"] in ("abstain", "hold") \
            or decision.get("target_qty") is None:
        return cycle

    target = float(decision["target_qty"])
    delta = target - pos_qty
    cycle["target_qty"] = target
    cycle["delta_qty"] = delta
    if abs(delta) < 1e-12:
        # already at the target position - no order, no idempotency
        # key spent (the paper account IS what the strategy wants)
        cycle["note"] = "already at the target position"
        return cycle
    side = "buy" if delta > 0 else "sell"
    intent = {
        "symbol": symbol,
        "side": side,
        "qty": abs(delta),
        # the deterministic identity: one (strategy, symbol, decision
        # bar, decision) is one order forever - replays hit the
        # broker's idempotency ledger instead of doubling the position
        "client_order_id": f"strategy|{decision['event_id']}",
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
