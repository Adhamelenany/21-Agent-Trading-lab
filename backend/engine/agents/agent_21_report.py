"""Agent 21/21 - Reporting (analytical).

Portfolio performance report: Sharpe, Sortino, max drawdown, win rate,
profit factor - for both live trading and the backtester.
"""
import math

import numpy as np

from ..base_agent import BaseAgent


def compute_metrics(equity, trades):
    """Performance metrics from an equity curve (+ optional trade ledger)."""
    eq = np.asarray(equity, dtype=float)
    if len(eq) < 2:
        return {"sharpe": None, "sortino": None, "max_drawdown": None,
                "win_rate": None, "profit_factor": None, "total_return": None,
                "n_trades": len(trades)}
    rets = np.diff(eq) / eq[:-1]
    mu, sd = rets.mean(), rets.std()
    sharpe = float(mu / sd * math.sqrt(252)) if sd > 0 else None
    downside = rets[rets < 0]
    dsd = downside.std() if len(downside) else 0.0
    sortino = float(mu / dsd * math.sqrt(252)) if dsd > 0 else None
    peak = np.maximum.accumulate(eq)
    max_dd = float(((eq - peak) / peak).min()) if len(eq) else None
    wins = [t for t in trades if t.get("realized_pnl", 0) > 0]
    losses = [t for t in trades if t.get("realized_pnl", 0) < 0]
    win_rate = len(wins) / (len(wins) + len(losses)) if (wins or losses) else None
    gross_win = sum(t["realized_pnl"] for t in wins)
    gross_loss = abs(sum(t["realized_pnl"] for t in losses))
    pf = gross_win / gross_loss if gross_loss > 0 else (None if gross_win == 0 else float("inf"))
    return {
        "sharpe": None if sharpe is None else round(sharpe, 3),
        "sortino": None if sortino is None else round(sortino, 3),
        "max_drawdown": None if max_dd is None else round(max_dd, 4),
        "win_rate": None if win_rate is None else round(win_rate, 4),
        "profit_factor": None if pf is None else round(pf, 3),
        "total_return": round(float(eq[-1] / eq[0] - 1), 4),
        "n_trades": len(trades),
    }


class ReportAgent(BaseAgent):
    id = "report"
    name = "Reporting"
    role = "analytical"
    description = "Sharpe/Sortino/MaxDD/WinRate/ProfitFactor over the live equity curve."

    def process(self, ctx):
        pf = ctx["agents"]["portfolio"]
        equity = [p["equity"] for p in pf.equity_curve]
        out = {"agent": "report", "metrics": compute_metrics(equity, pf.trades),
               "n_cycles": len(equity)}
        self.last_output = out
        return out
