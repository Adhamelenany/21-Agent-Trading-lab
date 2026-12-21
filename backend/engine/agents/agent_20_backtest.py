"""Agent 20/21 - Backtester (executive).

Replays the LIVE pipeline bar-by-bar over historical data (v1.1). The old
version backtested a different, parallel indicator strategy - it validated
a system nobody trades. Now the exact orchestrator chain used in real time
(data -> quality -> features -> 9 analysts -> aggregator -> risk -> queued
execution) runs on every historical bar, with execution at next-bar open.

v1.2: metrics annualize with the configured bar frequency (bars_per_year)
instead of the old hardcoded sqrt(252).

v1.3 (P2 #5/#6 - validation depth + cost-honest metrics):
- ISOLATION: the replay builds its OWN full 21-agent set (build_agents)
  - nothing is shared with the live engine, so a backtest can never
  pollute live positions, queues, signals or memories, and the engine
  lock is not needed (R2).
- OUT-OF-SAMPLE: the window is split 70/30; metrics are reported for each
  half separately so in-sample comfort can be compared against unseen data.
- WALK-FORWARD: the post-warmup window is cut into wf_folds disjoint
  out-of-sample segments, each replayed on its own (no state carried
  between folds); per-fold return/Sharpe + aggregate OOS score.
- MONTE CARLO: block bootstrap (block = mc_block bars, mc_paths paths) of
  the strategy's per-bar returns -> percentile band of final equity and
  probability of ending below the starting capital.
- Metrics use completed ROUND TRIPS net of commissions (win rate / profit
  factor). Each completed validation is recorded in the research ledger
  with an explicit accepted/rejected decision (P2 #8).
"""
import numpy as np

from ..base_agent import BaseAgent
from .agent_21_report import compute_metrics

WARMUP = 150  # bars needed before sma50/zscore100/macd features are valid


class BacktestAgent(BaseAgent):
    id = "backtest"
    name = "Backtester"
    role = "executive"
    description = "Isolated replay + OOS/Walk-Forward/Monte Carlo + buy-and-hold baseline."
    hypothesis = "If the live pipeline has real edge, it survives disjoint out-of-sample windows, walk-forward folds and return-bootstrap perturbation - beating buy & hold after costs."

    def process(self, ctx):
        if ctx.get("mode") != "backtest":
            return {"agent": "backtest", "skipped": True}
        df = ctx["bars"].reset_index(drop=True)
        modes = ctx.get("modes") or getattr(self.config, "backtest_modes", ["replay"])

        # Full isolated agent set (v1.3): zero shared state with the engine.
        from ..pipeline import build_agents
        agents = build_agents(self.bus, self.config)

        warmup = min(WARMUP, max(0, len(df) - 10))
        pf = agents["portfolio"]
        ex = agents["execution"]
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
        metrics = compute_metrics(equity, pf.trades, bpy,
                                  round_trips=getattr(pf, "round_trips", None))

        # Buy-and-hold baseline over the exact same trading window.
        bh_equity = list(self.config.initial_capital * np.asarray(
            df["close"].iloc[warmup - 1:], dtype=float) / float(df["close"].iloc[warmup - 1]))
        bh_metrics = compute_metrics(bh_equity, [], bpy)

        out = {"agent": "backtest", "symbol": ctx["symbol"],
               "bars": int(len(df)), "warmup": int(warmup),
               "modes": list(modes),
               "strategy": metrics, "buy_hold": bh_metrics,
               "comparison": {
                   "strategy_final_equity": round(float(equity[-1]), 2) if equity else None,
                   "buy_hold_final_equity": round(float(bh_equity[-1]), 2) if bh_equity else None,
                   "beats_buy_hold": bool(equity and bh_equity and equity[-1] > bh_equity[-1])},
               "signal_mix": directions,
               "n_trades": len(pf.trades),
               "n_round_trips": len(getattr(pf, "round_trips", [])),
               "n_pending_at_end": len(ex.pending),
               "equity": [round(float(v), 2) for v in equity[-250:]]}

        if "out_of_sample" in modes:
            out["out_of_sample"] = self._out_of_sample(df, warmup, ctx["symbol"])
        if "walk_forward" in modes:
            out["walk_forward"] = self._walk_forward(df, warmup, ctx["symbol"])
        if "monte_carlo" in modes:
            out["monte_carlo"] = self._monte_carlo(equity)

        self._record_experiment(ctx["symbol"], out)
        self.last_output = out
        return out

    # ---------------- v1.3 validation modes ----------------

    def _replay_window(self, df, start, end, symbol):
        """Replay [start, end) of df with a fresh isolated agent set."""
        from ..pipeline import build_agents
        agents = build_agents(self.bus, self.config)
        pf, ex = agents["portfolio"], agents["execution"]
        for i in range(start, end):
            window = df.iloc[max(0, i - 399):i + 1].reset_index(drop=True)
            bctx = {"agents": agents, "cycle": i, "symbol": symbol,
                    "time": str(df.index[i]) if hasattr(df.index, "dtype") and len(df.index) > i else str(i),
                    "bars": window, "bars_override": True, "votes": []}
            agents["orchestrator"].run(bctx)
        equity = [p["equity"] for p in pf.equity_curve]
        bpy = float(getattr(self.config, "bars_per_year", 98280.0))
        m = compute_metrics(equity, pf.trades, bpy,
                            round_trips=getattr(pf, "round_trips", None))
        return m, equity

    def _out_of_sample(self, df, warmup, symbol):
        """Split the tradable window 70/30: in-sample vs unseen data."""
        n = len(df)
        split = warmup + int((n - warmup) * 0.7)
        is_m, is_eq = self._replay_window(df, warmup, split, symbol)
        oos_m, oos_eq = self._replay_window(df, split, n, symbol)
        return {"split_bar": int(split),
                "in_sample": is_m, "out_sample": oos_m,
                "degrades_oos": bool(is_m.get("sharpe_per_bar") is not None
                                     and oos_m.get("sharpe_per_bar") is not None
                                     and oos_m["sharpe_per_bar"] < is_m["sharpe_per_bar"])}

    def _walk_forward(self, df, warmup, symbol):
        """wf_folds disjoint out-of-sample windows (no state carried over)."""
        folds_cfg = max(int(getattr(self.config, "wf_folds", 4)), 2)
        n = len(df)
        usable = n - warmup
        fold_len = max(usable // folds_cfg, 5)
        folds = []
        for k in range(folds_cfg):
            start = warmup + k * fold_len
            end = start + fold_len if k < folds_cfg - 1 else n
            if end - start < 5:
                break
            m, _ = self._replay_window(df, start, end, symbol)
            folds.append({"fold": k + 1, "bars": int(end - start),
                          "total_return_pct": m.get("total_return_pct"),
                          "sharpe_per_bar": m.get("sharpe_per_bar"),
                          "max_drawdown_pct": m.get("max_drawdown_pct"),
                          "n_trades": m.get("n_trades")})
        oos = [f["total_return_pct"] for f in folds if f["total_return_pct"] is not None]
        return {"n_folds": len(folds), "folds": folds,
                "positive_folds": sum(1 for r in oos if r > 0),
                "aggregate_oos_return_pct": round(float(np.sum(oos)), 3) if oos else None}

    def _monte_carlo(self, equity):
        """Block bootstrap of per-bar strategy returns -> final-equity band."""
        eq = np.asarray(equity, dtype=float)
        if len(eq) < 10:
            return {"note": "not enough bars"}
        paths = max(int(getattr(self.config, "mc_paths", 200)), 20)
        block = max(int(getattr(self.config, "mc_block", 5)), 1)
        rets = np.diff(eq) / eq[:-1]
        rng = np.random.default_rng(0)
        n = len(rets)
        finals = np.empty(paths)
        start_eq = float(eq[0])
        for p in range(paths):
            idx = rng.integers(0, n, size=max(n // block, 1))
            seq = np.concatenate([rets[i:i + block] for i in idx])[:n]
            finals[p] = start_eq * float(np.prod(1.0 + seq))
        pct = {f"p{q}": round(float(np.percentile(finals, q)), 2) for q in (5, 25, 50, 75, 95)}
        return {"paths": paths, "block_bars": block,
                "final_equity_percentiles": pct,
                "prob_loss_pct": round(float((finals < start_eq).mean()) * 100, 2)}

    def _record_experiment(self, symbol, out):
        """P2 #8: every completed validation is documented with a decision."""
        try:
            from ..research import ResearchLedger
            beats = out["comparison"]["beats_buy_hold"]
            strat, bh = out["strategy"], out["buy_hold"]
            ledger = ResearchLedger(getattr(self.config, "research_path", ""))
            ledger.record(
                agent="backtest",
                hypothesis=self.hypothesis,
                test=f"replay {out['bars']} bars ({','.join(out.get('modes', []))}) vs buy-and-hold",
                result={"symbol": symbol,
                        "strategy_return_pct": strat.get("total_return_pct"),
                        "buy_hold_return_pct": bh.get("total_return_pct"),
                        "win_rate_pct": strat.get("win_rate_pct"),
                        "profit_factor": strat.get("profit_factor"),
                        "max_drawdown_pct": strat.get("max_drawdown_pct")},
                decision="accepted" if beats else "rejected",
                reason="strategy final equity above buy & hold after costs"
                       if beats else "strategy loses to buy & hold after costs - no edge demonstrated")
        except Exception:
            pass   # documentation must never break the backtest
