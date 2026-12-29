"""Agent 20/21 - Backtester (executive).

Replays the LIVE pipeline bar-by-bar over historical data (v1.1): the
exact orchestrator chain used in real time (data -> quality -> features
-> 9 analysts -> aggregator -> risk -> queued execution) runs on every
historical bar, with execution at next-bar open.

v1.3 - PORTFOLIO BACKTEST, not N separate accounts:
- ONE shared PortfolioAgent, ONE risk manager, ONE execution queue run
  across ALL symbols on their COMMON timestamp timeline. The old version
  created a fresh 100k portfolio per symbol, so gross exposure across
  assets, simultaneous capital constraints and correlation effects were
  never tested - three winning standalone accounts said nothing about the
  portfolio they compose.
- Equity is sampled ONCE per timestamp, after every symbol of that step
  has been processed (the portfolio agent deduplicates on the cycle key).
- Open positions are force-closed at the last bar WITH costs, so metrics
  cannot hide unrealized risk behind an open position.
- Buy & hold baseline is an EQUAL-WEIGHT multi-asset portfolio WITH
  entry AND exit costs (commission + slippage both ways), not a
  frictionless single asset.
- Optional ctx["enabled_families"] for ablation studies; ctx["warmup"]
  override for walk-forward folds; ctx["symbol"] + ctx["bars"] (single
  symbol) still works for compatibility.

v1.4: a REGIME LOG (regime label per symbol per cycle) is recorded so the
research lab can produce a per-regime, per-symbol breakdown (Table 7),
and forced liquidations carry the position's Trade ID so the round trip
keeps its lifecycle in the ledger.

v1.5 (spec 4.1/4.2/4.8): TWO-PHASE step, final equity point after
liquidation, ctx["vote_allow"] for the ablation ladder.

v1.5.1 (spec P0-04/P1-04):
- BATCH MTM: after the fill phase the portfolio is marked with ALL
  symbols' fresh closes in ONE mark_to_market call - never per symbol,
  whose intermediate peak_equity would mix new prices with old ones and
  make drawdown/breaker depend on symbol order (T37/T38).
- EVENT-CLOCK alignment (P1-04): ctx["align_mode"] selects the policy -
  "intersection" (default, the strict v1.5 baseline) or "event_clock"
  (union timeline; each symbol uses its last bar at or before T as long
  as it is fresh within config.max_stale_bars steps, otherwise the
  symbol is UNAVAILABLE for the step: no mark, no vote, no fill, and a
  stale price is never mistaken for a current one - T53).

v1.5.2 (spec P0-05) - THE EVENT CLOCK CONTRACT, enforced in code:
The backtester now separates the price usages the spec distinguishes
(7.2a) - they are different EVENTS with different rights:

- fresh_market_event / decision_eligible_bar: the symbol has its OWN
  new final bar at this timeline step (idx[j] == ts). ONLY such a bar
  runs the pipeline (fill phase, stop evaluation, decisions, votes).
  Every bar is processed EXACTLY once - the same timestamp can never
  re-enter the decision path (duplicate-event immunity).
- asof_mark: a symbol that is still FRESH ENOUGH (within
  max_stale_bars timeline steps) but has NO new bar at this step
  contributes its last known close to the batch mark-to-market ONLY.
  An as-of mark can NEVER run the fill phase, queue an order, or emit
  a vote/decision (spec 7.2c).
- stale_or_missing: beyond the staleness limit the symbol is
  unavailable - no mark, no vote, no fill.

Multi-symbol synchronisation policy (spec 7.2e, explicit): the union
scheduler NEVER waits for a slow symbol; each symbol acts on its own
new bars, is marked as-of while fresh, and goes silent beyond the
staleness limit. The declared fill model stays: a signal produced on
bar T fills at the NEXT bar of that symbol (next-open), never on an
as-of re-read of an older bar.

The replay frames contain FINAL bars only (the simulator and the real
provider emit closed candles); every replay context therefore carries
"bar_final": True - a non-final bar is never fed to a decision (spec
7.2b item 5).
"""
import numpy as np
import pandas as pd

from ..base_agent import BaseAgent
from ..config import SEMANTICS_VERSION
from .agent_18_portfolio import PortfolioAgent
from .agent_19_execution import ExecutionAgent
from .agent_21_report import compute_metrics


def assert_same_semantics(result_a, result_b):
    """v1.5.2 (spec P0-13, T161): refuse a SILENT comparison between two
    run results produced under different engine semantics. Callers that
    genuinely want a cross-version diff must catch this and compare
    explicitly, with the mismatch documented."""
    sa = (result_a or {}).get("semantics")
    sb = (result_b or {}).get("semantics")
    if sa != sb:
        raise ValueError(
            f"semantics mismatch: {sa!r} vs {sb!r} - results are not "
            "comparable under one semantics id (spec P0-13)")
    return True

WARMUP = 150  # bars needed before sma50/zscore100/macd features are valid


def _align(frames, mode="intersection", max_stale_bars=5):
    """Align symbols on a shared timeline.

    v1.5.1 (spec P1-04): TWO alignment policies -
    - "intersection" (default, the v1.5 baseline): only COMMON timestamps;
      a symbol without a bar at T never contributes a stale mark at all.
      Kept as the explicit strict baseline (spec: do not make the
      intersection the ONLY assumption - differing sessions shrink the
      sample to the slowest symbol's calendar).
    - "event_clock": the union timeline; for each timestamp every symbol
      uses its last bar at or before T as long as it is fresh (at most
      max_stale_bars timeline steps old) - otherwise the symbol is
      UNAVAILABLE for that step: it contributes NO mark, NO vote and NO
      fill, and a stale price is never mistaken for a current one.
    Falls back to positional alignment when indexes are not timestamps."""
    dts = all(isinstance(df.index, pd.DatetimeIndex) for df in frames.values())
    if not dts:
        n = min(len(df) for df in frames.values())
        return {s: df.tail(n).reset_index(drop=True) for s, df in frames.items()}, pd.RangeIndex(n)
    if mode == "intersection":
        common = None
        for df in frames.values():
            common = df.index if common is None else common.intersection(df.index)
        common = common.sort_values()
        return {s: df.loc[common] for s, df in frames.items()}, common
    # ---- event clock: union timeline with per-symbol as-of availability
    common = None
    for df in frames.values():
        common = df.index if common is None else common.union(df.index)
    common = common.sort_values()
    return frames, common


class BacktestAgent(BaseAgent):
    id = "backtest"
    name = "Backtester"
    role = "executive"
    description = "Shared-portfolio replay of the live pipeline + costed buy-and-hold baseline."

    def process(self, ctx):
        if ctx.get("mode") != "backtest":
            return {"agent": "backtest", "skipped": True}
        if ctx.get("symbols"):
            frames = {s: df.copy() for s, df in ctx["symbols"].items()}
        else:
            frames = {ctx["symbol"]: ctx["bars"].copy()}
        base_agents = ctx["agents"]

        # ONE shared portfolio / execution queue across ALL symbols: the
        # old code created a fresh 100k account per symbol, which tested
        # three separate strategies, not a portfolio.
        pf = PortfolioAgent(self.bus, self.config)
        ex = ExecutionAgent(self.bus, self.config)
        agents = dict(base_agents)
        agents.update({"portfolio": pf, "execution": ex})

        # Ablation hook: restrict which signal families vote, restoring the
        # previous setting afterwards (the aggregator may be shared).
        agg = agents["aggregator"]
        prev_families = getattr(agg, "enabled_families", None)
        if ctx.get("enabled_families") is not None:
            agg.enabled_families = set(ctx["enabled_families"])

        aligned, common = _align(frames,
                                 mode=ctx.get("align_mode", "intersection"),
                                 max_stale_bars=int(getattr(self.config, "max_stale_bars", 5)))
        symbols = list(aligned.keys())
        warmup = int(ctx.get("warmup", min(WARMUP, max(0, len(common) - 10))))
        warmup = max(0, min(warmup, max(0, len(common) - 5)))
        try:
            directions = {"long": 0, "short": 0, "neutral": 0}
            per_symbol = {s: {"long": 0, "short": 0, "neutral": 0} for s in symbols}
            regime_log = []  # v1.4: regime label per symbol per cycle (breakdown)
            # v1.5.2 (spec P0-05): auditable event-clock counters - how
            # many events were classified fresh / as-of / unavailable and
            # how many batch MTMs included as-of marks.
            step_stats = {"fresh_events": 0, "asof_marks": 0,
                          "unavailable": 0, "mtm_with_asof": 0}
            # v1.5.1 (spec P1-04, event-clock mode): per-symbol availability
            # - the timeline index of each symbol's most recent bar, used to
            # decide whether the symbol has a FRESH bar at each step.
            sym_positions = {s: 0 for s in symbols}
            for i in range(warmup, len(common)):
                ts = common[i]
                ts_str = str(ts)
                if ctx.get("align_mode", "intersection") == "event_clock" \
                        and isinstance(ts, pd.Timestamp):
                    for s in symbols:
                        idx = aligned[s].index
                        # advance the per-symbol cursor: the bar at or
                        # before this timeline step (as-of, never future)
                        while sym_positions[s] + 1 < len(idx) and \
                                idx[sym_positions[s] + 1] <= ts:
                            sym_positions[s] += 1
                regimes = {}
                # v1.5.1 (spec P0-04): every symbol's availability is
                # decided BEFORE any fill or decision runs.
                # v1.5.2 (spec P0-05): availability is split into TWO
                # classes with different rights - `fresh` (the symbol's
                # OWN new bar at this step: decision+execution eligible)
                # and `asof` (last known close usable for MTM ONLY).
                available = {}
                fresh = {}
                if ctx.get("align_mode", "intersection") == "event_clock" \
                        and isinstance(ts, pd.Timestamp):
                    staleness_limit = int(getattr(self.config, "max_stale_bars", 5))
                    for s in symbols:
                        idx = aligned[s].index
                        j = sym_positions[s]
                        if j < len(idx) and idx[j] <= ts:
                            # staleness in TIMELINE steps (O(log n) via
                            # searchsorted): the symbol is unavailable when
                            # its last bar is older than max_stale_bars steps
                            prev = idx[j]
                            k = int(common.searchsorted(prev))
                            age = i - k
                            if age <= staleness_limit:
                                available[s] = j
                                # the AS-OF / FRESH split: only a bar whose
                                # own timestamp IS this step's timestamp is
                                # a new market event for that symbol
                                if idx[j] == ts:
                                    fresh[s] = j
                        # else: unavailable this step - no stale mark
                    step_stats["asof_marks"] += len(available) - len(fresh)
                    step_stats["unavailable"] += len(symbols) - len(available)
                    step_stats["fresh_events"] += len(fresh)
                else:
                    # intersection mode: every symbol owns the common bar
                    available = {s: i for s in symbols}
                    fresh = dict(available)
                    step_stats["fresh_events"] += len(fresh)
                # v1.5 (spec 4.1/T05/T06) TWO-PHASE step on the SAME bar:
                # phase 1 - fill for every FRESH symbol at this bar's
                # open, then phase 2 - decisions, after the portfolio has
                # been marked with ALL symbols' closes in ONE batch call
                # (spec P0-04: peak/equity must never be recorded from a
                # partially-updated price set).
                # v1.5.2 (spec P0-05): the pipeline runs for FRESH symbols
                # ONLY - an as-of mark can never fill or decide.
                bctxs = {}
                for s in symbols:
                    if s not in fresh:
                        continue
                    j = fresh[s]
                    window = aligned[s].iloc[max(0, j - 399):j + 1]
                    bctx = {"agents": agents, "cycle": i, "symbol": s,
                            "time": ts_str, "bars": window, "bars_override": True,
                            "meta_source": "replay",
                            "bar_ts": str(window.index[-1]) if len(window.index) else ts_str,
                            "bar_final": True,   # replay frames are final-only (declared)
                            "replay": True, "votes": [],
                            # FIC-03 5.4.8: the backtest declares its mode
                            # EXPLICITLY - the risk calendar gate uses the
                            # documented replay exemption (never not_
                            # applicable leaking into a live decision).
                            "execution_mode": "replay",
                            "agent_failures": [],
                            "vote_allow": ctx.get("vote_allow"),
                            "phase": "fill"}
                    agents["orchestrator"].run(bctx)
                    bctxs[s] = bctx
                # v1.5.1 (spec P0-04): ONE synchronized mark-to-market for
                # ALL symbols - never a per-symbol call, whose intermediate
                # peak_equity would mix new prices with old ones and make
                # drawdown/breaker depend on symbol order (T37/T38).
                # v1.5.2 (spec P0-05): the marks may mix fresh closes and
                # as-of closes; the as-of marks stay inside the declared
                # staleness limit by construction and are counted so the
                # valuation's provenance is auditable.
                marks = {s: float(aligned[s]["close"].iloc[j])
                         for s, j in available.items()}
                if marks:
                    pf.mark_to_market(marks)
                    if len(available) > len(bctxs):
                        step_stats["mtm_with_asof"] += 1
                for s in symbols:
                    if s not in bctxs:
                        regimes[s] = "asof_mark" if s in available \
                            else "unavailable"
                        continue
                    bctx = bctxs[s]
                    bctx["phase"] = "decide"
                    agents["orchestrator"].run(bctx)
                    sig = bctx.get("signal") or {}
                    d = sig.get("direction", "neutral")
                    regimes[s] = sig.get("regime", "unknown")
                    if d in directions:
                        directions[d] += 1
                    if d in per_symbol[s]:
                        per_symbol[s][d] += 1
                regime_log.append({"cycle": i, "ts": ts_str, "regimes": regimes})
        finally:
            agg.enabled_families = prev_families

        # Force-close whatever is still open, WITH costs: end-of-test
        # metrics must not hide unrealized risk behind an open position.
        # v1.6-closure (B2): capture the OPEN POSITION count BEFORE the
        # forced liquidation - the liquidation exists to settle the test,
        # not to reclassify open risk as closed round trips.
        n_open_positions = sum(
            1 for p in pf.positions.values()
            if abs(p.get("qty", 0.0)) >= 1e-12)
        forced = 0
        for s in symbols:
            pos = pf.positions.get(s)
            if not pos or abs(pos.get("qty", 0.0)) < 1e-12:
                continue
            price = float(aligned[s]["close"].iloc[-1])
            cbps, sbps = self.config.cost_for(s)
            side = "sell" if pos["qty"] > 0 else "buy"
            fill = price * (1 + sbps / 1e4) if side == "buy" else price * (1 - sbps / 1e4)
            pf.apply_fill({"symbol": s, "side": side, "qty": abs(pos["qty"]),
                           "price": fill,
                           "commission": fill * abs(pos["qty"]) * cbps / 1e4,
                           "time": str(common[-1]),
                           "cycle": len(common) - 1,
                           "trade_id": pos.get("trade_id"),
                           # v1.5.2 (spec 5.3): a forced end-of-test
                           # liquidation is a DISTINCT fill kind - it must
                           # never be mistaken for an operational fill.
                           "fill_kind": "forced_liquidation",
                           "fill_evidence": "bar_open",
                           "note": "forced liquidation at backtest end"})
            forced += 1

        # v1.5 (spec 4.2): a FINAL equity point AFTER the liquidation - the
        # old metrics were computed from a pre-liquidation curve, so the
        # reported total return never reflected the settlement costs.
        pf._last_eq_key = None
        final_eq = pf.equity_value()
        pf.equity_curve.append({"t": str(common[-1]) + " (terminal)",
                                "cycle": "terminal",
                                "equity": round(final_eq, 2), "gross": 0.0})

        equity = [p["equity"] for p in pf.equity_curve]
        # Mixed portfolio: equity is sampled on the COMMON timeline, so the
        # conservative (smallest) per-symbol calendar is the honest factor.
        bpy = self.config.bars_per_year_portfolio(symbols)
        metrics = compute_metrics(equity, pf.trades, bpy,
                                  equity_points=pf.equity_curve)

        bh = self._buy_hold(aligned, warmup, bpy,
                            common=common if ctx.get("align_mode") == "event_clock" else None)

        out = {"agent": "backtest", "shared_portfolio": True,
               "semantics": SEMANTICS_VERSION,
               "symbols": symbols,
               "bars": int(len(common)), "warmup": int(warmup),
               "strategy": metrics, "buy_hold": bh["metrics"],
               "comparison": {
                   "strategy_final_equity": round(float(equity[-1]), 2) if equity else None,
                   "buy_hold_final_equity": round(float(bh["equity_final"]), 2),
                   "beats_buy_hold": bool(equity and equity[-1] > bh["equity_final"])},
               "signal_mix": directions,
               "per_symbol_signals": per_symbol,
               # v1.5.2 (spec P0-05): the event-clock classification counts
               # (fresh vs as-of vs unavailable) travel with the result
               "event_clock": dict(step_stats),
               "regime_log": regime_log,
               "n_trades": len(pf.trades),
               # v1.6-closure (B2): explicit, separately named counts so no
               # reader can mistake one for another. n_trades (above) is
               # retained as the legacy name for the fill-event ledger
               # length; the VERDICT consumes n_closed_round_trips only.
               #   n_fill_events        - ledger records (fills, incl. legs)
               #   n_closed_round_trips - trades whose LIFECYCLE closed
               #                          (position reached zero)
               #   n_open_positions     - symbols still holding exposure
               #                          before the forced liquidation
               #   n_pending_at_end     - orders never executed by the end
               "n_fill_events": len(pf.trades),
               "n_closed_round_trips": int(sum(
                   1 for t in pf.trades if t.get("trade_closed"))),
               "n_open_positions": int(n_open_positions),
               "trades_full": pf.trades[-1000:],
               "forced_liquidations": forced,
               "n_pending_at_end": len(ex.pending),
               "equity": [round(float(v), 2) for v in equity[-250:]],
               "equity_full": [round(float(v), 2) for v in equity]}
        self.last_output = out
        return out

    def _buy_hold(self, aligned, warmup, bpy, common=None):
        """Equal-weight buy & hold WITH entry+exit costs (commission,
        slippage AND the assumed half-spread, both ways - v1.6-dev2 P0-04:
        the baseline pays EXACTLY the same cost channels as the strategy,
        so the comparison is never unequal by construction). The old
        baseline was frictionless, flattering the comparison against a
        strategy that pays full costs.
        v1.5.1 (event-clock mode): each symbol is marked at its own last
        available bar per timeline step (as-of), never past its own data."""
        symbols = list(aligned.keys())
        cap = float(self.config.initial_capital)
        n = len(symbols)
        start_i = max(0, warmup - 1)
        cash = cap
        qty = {}
        for s in symbols:
            cd = self.config.cost_detail_for(s)
            entry_bps = cd["slippage_bps"] + cd["spread_bps"] / 2.0
            alloc = cap / n
            p0 = float(aligned[s]["close"].iloc[start_i]) * (1 + entry_bps / 1e4)
            q = alloc / p0
            cash -= q * p0 * (1 + cd["commission_bps"] / 1e4)
            qty[s] = q
        # mark-to-market along the window (mid prices), liquidate with costs
        timeline = common if common is not None \
            else next(iter(aligned.values())).index
        cursors = {s: start_i for s in symbols}
        curve = []
        for t in list(timeline)[start_i:]:
            for s in symbols:
                idx = aligned[s].index
                while cursors[s] + 1 < len(idx) and idx[cursors[s] + 1] <= t:
                    cursors[s] += 1
            v = cash + sum(qty[s] * float(aligned[s]["close"].iloc[cursors[s]])
                           for s in symbols)
            curve.append(v)
        final = cash
        for s in symbols:
            cd = self.config.cost_detail_for(s)
            exit_bps = cd["slippage_bps"] + cd["spread_bps"] / 2.0
            plast = float(aligned[s]["close"].iloc[-1]) * (1 - exit_bps / 1e4)
            final += qty[s] * plast * (1 - cd["commission_bps"] / 1e4)
        return {"metrics": compute_metrics(curve, [], bpy),
                "equity_final": float(final), "n_symbols": n}
