"""Agent 21/21 - Reporting (analytical).

Performance metrics from an equity curve + trade ledger: total return,
Sharpe, Sortino, max drawdown, volatility, win rate, profit factor.
"""
import numpy as np

from ..base_agent import BaseAgent


def compute_metrics(equity, trades):
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 3:
        return {"note": "not enough data"}
    rets = np.diff(eq) / eq[:-1]
    sd = float(rets.std())
    mu = float(rets.mean())
    sharpe = mu / sd * np.sqrt(252) if sd > 0 else 0.0
    downside = rets[rets < 0]
    dstd = float(downside.std()) if len(downside) > 1 and downside.std() > 0 else sd
    sortino = mu / dstd * np.sqrt(252) if dstd > 0 else 0.0
    dd = eq / np.maximum.accumulate(eq) - 1.0
    wins = [t for t in trades if t.get("realized_pnl", 0) > 0]
    losses = [t for t in trades if t.get("realized_pnl", 0) < 0]
    gp = sum(t["realized_pnl"] for t in wins)
    gl = abs(sum(t["realized_pnl"] for t in losses))
    return {"total_return_pct": round(float(eq[-1] / eq[0] - 1.0) * 100, 3),
            "sharpe": round(sharpe, 3), "sortino": round(sortino, 3),
            "max_drawdown_pct": round(float(dd.min()) * 100, 3),
            "volatility_pct": round(sd * 100, 4),
            "n_trades": len(trades),
            "win_rate_pct": round(100 * len(wins) / len(trades), 2) if trades else None,
            "profit_factor": round(gp / gl, 3) if gl > 0 else None}


class ReportAgent(BaseAgent):
    id = "report"
    name = "Reporting"
    role = "analytical"
    description = "Performance metrics (Sharpe, Sortino, drawdown, win rate)."

    def process(self, ctx):
        if ctx.get("equity") is not None:
            equity, trades = ctx["equity"], ctx.get("trades", [])
        elif "agents" in ctx:
            pf = ctx["agents"]["portfolio"]
            equity = [p["equity"] for p in pf.equity_curve]
            trades = pf.trades
        else:
            equity, trades = [], []
        return {"agent": "report", "metrics": compute_metrics(equity, trades)}
