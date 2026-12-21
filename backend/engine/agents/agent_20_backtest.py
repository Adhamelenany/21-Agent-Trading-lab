"""Agent 20/21 - Backtester (executive).

Replays the LIVE pipeline bar-by-bar over historical data (v1.1). The old
version backtested a different, parallel indicator strategy - it validated
a system nobody trades. Now the exact orchestrator chain used in real time
(data -> quality -> features -> 9 analysts -> aggregator -> risk -> queued
execution) runs on every historical bar, with execution at next-bar open.

Also reports the buy-and-hold baseline over the same window: the simplest
strategy any active system must beat after costs.

v1.2: metrics annualize with the configured bar frequency (bars_per_year)
instead of the old hardcoded sqrt(252).
"""
import numpy as np

from ..base_agent import BaseAgent
from .agent_16_aggregator import SignalAggregatorAgent
from .agent_18_portfolio import PortfolioAgent
from .agent_19_execution import ExecutionAgent
from .agent_21_report import compute_metrics

WARMUP = 150  # bars needed before sma50/zscore100/macd features are valid


class BacktestAgent(BaseAgent):
    id = "backtest"
    name = "Backtester"
    role = "executive"
    description = "Live-pipeline replay -> equity curve + metrics + buy-and-hold baseline."

    def process(self, ctx):
        if ctx.get("mode") != "backtest":
            return {"agent": "backtest", "skipped": True}
        df = ctx["bars"].reset_index(drop=True)
        base_agents = ctx["agents"]  # engine agents, with fresh state overrides

        # Fresh state so the replay never pollutes the live portfolio /
        # dashboard signals: own portfolio, execution queue, aggregator.
        pf = PortfolioAgent(self.bus, self.config)
        ex = ExecutionAgent(self.bus, self.config)
        agg = SignalAggregatorAgent(self.bus, self.config)
        agents = dict(base_agents)
        agents.update({"portfolio": pf, "execution": ex, "aggregator": agg})

        warmup = min(WARMUP, max(0, len(df) - 10))
        directions = {"long": 0, "short": 0, "neutral": 0}
        for i in range(warmup, len(df)):
            window = df.iloc[max(0, i - 399):i + 1].reset_index(drop=True)
            bctx = {"agents": agents, "cycle": i, "symbol": ctx["symbol"],
                    "time": str(df.index[i]) if hasattr(df.index, "dtype") and
                    len(df.index) > i else str(i),
                    "bars": window, "bars_override": True,
                    "votes": []}
            agents["orchestrator"].run(bctx)
            sig = bctx.get("signal") or {}
            d = sig.get("direction")
            if d in directions:
                directions[d] += 1

        equity = [p["equity"] for p in pf.equity_curve]
        bpy = float(getattr(self.config, "bars_per_year", 98280.0))
        metrics = compute_metrics(equity, pf.trades, bpy)

        # Buy-and-hold baseline over the exact same trading window.
        bh_equity = list(self.config.initial_capital * np.asarray(
            df["close"].iloc[warmup - 1:], dtype=float) / float(df["close"].iloc[warmup - 1]))
        bh_metrics = compute_metrics(bh_equity, [], bpy)

        out = {"agent": "backtest", "symbol": ctx["symbol"],
               "bars": int(len(df)), "warmup": int(warmup),
               "strategy": metrics, "buy_hold": bh_metrics,
               "comparison": {
                   "strategy_final_equity": round(float(equity[-1]), 2) if equity else None,
                   "buy_hold_final_equity": round(float(bh_equity[-1]), 2) if bh_equity else None,
                   "beats_buy_hold": bool(equity and bh_equity and equity[-1] > bh_equity[-1])},
               "signal_mix": directions,
               "n_trades": len(pf.trades),
               "n_pending_at_end": len(ex.pending),
               "equity": [round(float(v), 2) for v in equity[-250:]]}
        self.last_output = out
        return out
