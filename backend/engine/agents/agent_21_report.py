"""Agent 21/21 - Reporting (analytical).

Performance metrics from an equity curve + trade ledger: total return,
Sharpe, Sortino, max drawdown, volatility, win rate, profit factor.

v1.2: per-bar returns are annualized with sqrt(bars_per_year) instead of
the old hardcoded sqrt(252). On 1-minute bars the old factor treated every
minute as a trading day and misstated Sharpe by ~19.75x; volatility_pct
was a per-bar number dressed up as an annual one.

v1.3 (P2 #6): win rate and profit factor now come from COMPLETED round
trips (position opened -> fully closed) and are NET of every commission
paid over the trade's life - the old per-fill numbers double-counted
partial exits and silently ignored entry costs. When round trips are not
available the fill-ledger realized_pnl is used as before.
"""
import numpy as np

from ..base_agent import BaseAgent


def compute_metrics(equity, trades, bars_per_year=98280.0, round_trips=None):
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 3:
        return {"note": "not enough data"}
    rets = np.diff(eq) / eq[:-1]
    sd = float(rets.std())
    mu = float(rets.mean())
    ann = float(np.sqrt(max(bars_per_year, 1e-9)))
    sharpe = mu / sd * ann if sd > 0 else 0.0
    downside = rets[rets < 0]
    dstd = float(downside.std()) if len(downside) > 1 and downside.std() > 0 else sd
    sortino = mu / dstd * ann if dstd > 0 else 0.0
    dd = eq / np.maximum.accumulate(eq) - 1.0

    # completed-trade stats: round trips (net of costs) when available,
    # else per-fill realized PnL (legacy behaviour).
    rts = list(round_trips) if round_trips else []
    if rts:
        completed = [{"pnl": t.get("net_pnl", 0.0),
                      "bars_held": t.get("bars_held")} for t in rts]
        n_completed = len(rts)
        cost_note = "net of commissions"
    else:
        completed = [{"pnl": t.get("realized_pnl", 0.0),
                      "bars_held": None} for t in trades]
        n_completed = len(trades)
        cost_note = "per-fill realized (no completed round trips)"
    wins = [t for t in completed if t["pnl"] > 0]
    losses = [t for t in completed if t["pnl"] < 0]
    gp = sum(t["pnl"] for t in wins)
    gl = abs(sum(t["pnl"] for t in losses))
    held = [t["bars_held"] for t in completed if t.get("bars_held") is not None]
    return {"total_return_pct": round(float(eq[-1] / eq[0] - 1.0) * 100, 3),
            "sharpe": round(sharpe, 3), "sortino": round(sortino, 3),
            "sharpe_per_bar": round(mu / sd, 6) if sd > 0 else 0.0,
            "max_drawdown_pct": round(float(dd.min()) * 100, 3),
            "volatility_pct": round(sd * ann * 100, 2),
            "annualized_on": f"{int(bars_per_year)} bars/year",
            "n_trades": len(trades),
            "n_round_trips": len(rts),
            "win_rate_basis": cost_note,
            "win_rate_pct": round(100 * len(wins) / n_completed, 2) if n_completed else None,
            "profit_factor": round(gp / gl, 3) if gl > 0 else None,
            "avg_net_pnl": round(float(np.mean([t["pnl"] for t in completed])), 4) if completed else None,
            "avg_bars_held": round(float(np.mean(held)), 1) if held else None}


class ReportAgent(BaseAgent):
    id = "report"
    name = "Reporting"
    role = "analytical"
    description = "Performance metrics (Sharpe, Sortino, drawdown, win rate)."
    hypothesis = "Metrics are only decision-grade when annualized by the true bar frequency and counted on completed, cost-net trades."

    def process(self, ctx):
        if ctx.get("equity") is not None:
            equity, trades = ctx["equity"], ctx.get("trades", [])
            round_trips = ctx.get("round_trips")
        elif "agents" in ctx:
            pf = ctx["agents"]["portfolio"]
            equity = [p["equity"] for p in pf.equity_curve]
            trades = pf.trades
            round_trips = getattr(pf, "round_trips", None)
        else:
            equity, trades, round_trips = [], [], None
        bpy = float(getattr(self.config, "bars_per_year", 98280.0))
        return {"agent": "report", "metrics": compute_metrics(equity, trades, bpy, round_trips)}
