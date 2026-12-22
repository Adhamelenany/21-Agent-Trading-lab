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

v1.5 (spec 4.1/4.2/4.8):
- TWO-PHASE step on the SAME bar: fills for EVERY symbol at this bar's
  open first (windows keep their DatetimeIndex - the reset_index that
  used to break session-aware features is gone), then the portfolio is
  marked with ALL symbols' fresh closes, and only then do decisions run.
  The old sequential loop let symbol A's risk decision see cycle-N-1
  marks for symbols B/C depending on dict order - order-dependent (T05).
- A FINAL equity point is appended AFTER the forced liquidation; metrics
  are computed from the settled curve, never from a pre-liquidation one
  (spec 4.2/T07).
- ctx["vote_allow"] restricts which ANALYSTS vote (used by the ablation
  ladder for a REAL trend-only baseline; spec 4.8 - the zero-family
  baseline could not trade and was a no-trade control).
"""
import numpy as np
import pandas as pd

from ..base_agent import BaseAgent
from ..config import SEMANTICS_VERSION
from .agent_18_portfolio import PortfolioAgent
from .agent_19_execution import ExecutionAgent
from .agent_21_report import compute_metrics

WARMUP = 150  # bars needed before sma50/zscore100/macd features are valid


def _align(frames):
    """Align symbols on their COMMON timestamps (intersection) so each step
    processes every asset at the same moment - the strictest form of the
    spec 4.1 freshness rule: a symbol without a bar at T never contributes
    a stale mark at all. Falls back to positional alignment when indexes
    are not timestamps."""
    dts = all(isinstance(df.index, pd.DatetimeIndex) for df in frames.values())
    if dts:
        common = None
        for df in frames.values():
            common = df.index if common is None else common.intersection(df.index)
        common = common.sort_values()
        return {s: df.loc[common] for s, df in frames.items()}, common
    n = min(len(df) for df in frames.values())
    return {s: df.tail(n).reset_index(drop=True) for s, df in frames.items()}, pd.RangeIndex(n)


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

        aligned, common = _align(frames)
        symbols = list(aligned.keys())
        warmup = int(ctx.get("warmup", min(WARMUP, max(0, len(common) - 10))))
        warmup = max(0, min(warmup, max(0, len(common) - 5)))
        try:
            directions = {"long": 0, "short": 0, "neutral": 0}
            per_symbol = {s: {"long": 0, "short": 0, "neutral": 0} for s in symbols}
            regime_log = []  # v1.4: regime label per symbol per cycle (breakdown)
            for i in range(warmup, len(common)):
                ts = str(common[i])
                regimes = {}
                # v1.5 (spec 4.1/T05/T06) TWO-PHASE step on the SAME bar:
                # phase 1 - fill for EVERY symbol at this bar's open (the
                # window keeps its DatetimeIndex; no reset_index), then
                # phase 2 - decisions, after the portfolio has been marked
                # with ALL symbols' fresh closes. The old sequential loop
                # let symbol A's risk decision see cycle-N-1 marks for
                # symbols B/C depending on dict order - order-dependent.
                bctxs = {}
                for s in symbols:
                    window = aligned[s].iloc[max(0, i - 399):i + 1]
                    bctx = {"agents": agents, "cycle": i, "symbol": s,
                            "time": ts, "bars": window, "bars_override": True,
                            "meta_source": "replay",
                            "bar_ts": ts, "replay": True, "votes": [],
                            "agent_failures": [],
                            "vote_allow": ctx.get("vote_allow"),
                            "phase": "fill"}
                    agents["orchestrator"].run(bctx)
                    bctxs[s] = bctx
                for s in symbols:
                    pf.mark_to_market({s: float(bctxs[s]["bars"]["close"].iloc[-1])})
                for s in symbols:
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
                regime_log.append({"cycle": i, "ts": ts, "regimes": regimes})
        finally:
            agg.enabled_families = prev_families

        # Force-close whatever is still open, WITH costs: end-of-test
        # metrics must not hide unrealized risk behind an open position.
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

        bh = self._buy_hold(aligned, warmup, bpy)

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
               "regime_log": regime_log,
               "n_trades": len(pf.trades),
               "trades_full": pf.trades[-1000:],
               "forced_liquidations": forced,
               "n_pending_at_end": len(ex.pending),
               "equity": [round(float(v), 2) for v in equity[-250:]],
               "equity_full": [round(float(v), 2) for v in equity]}
        self.last_output = out
        return out

    def _buy_hold(self, aligned, warmup, bpy):
        """Equal-weight buy & hold WITH entry+exit costs (commission and
        slippage both ways). The old baseline was frictionless, flattering
        the comparison against a strategy that pays full costs."""
        symbols = list(aligned.keys())
        cap = float(self.config.initial_capital)
        n = len(symbols)
        start_i = max(0, warmup - 1)
        cash = cap
        qty = {}
        for s in symbols:
            cbps, sbps = self.config.cost_for(s)
            alloc = cap / n
            p0 = float(aligned[s]["close"].iloc[start_i]) * (1 + sbps / 1e4)
            q = alloc / p0
            cash -= q * p0 * (1 + cbps / 1e4)
            qty[s] = q
        # mark-to-market along the window (mid prices), liquidate with costs
        curve = []
        for i in range(start_i, len(next(iter(aligned.values())).index)):
            v = cash + sum(qty[s] * float(aligned[s]["close"].iloc[i]) for s in symbols)
            curve.append(v)
        final = cash
        for s in symbols:
            cbps, sbps = self.config.cost_for(s)
            plast = float(aligned[s]["close"].iloc[-1]) * (1 - sbps / 1e4)
            final += qty[s] * plast * (1 - cbps / 1e4)
        return {"metrics": compute_metrics(curve, [], bpy),
                "equity_final": float(final), "n_symbols": n}
