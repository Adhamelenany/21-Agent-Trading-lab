"""Agent 21/21 - Reporting (analytical).

Performance metrics from an equity curve + trade ledger: total return,
Sharpe, Sortino, max drawdown, volatility, win rate, profit factor.

v1.2: per-bar returns are annualized with sqrt(bars_per_year) instead of
the old hardcoded sqrt(252). On 1-minute bars the old factor treated every
minute as a trading day and misstated Sharpe by ~19.75x; volatility_pct
was a per-bar number dressed up as an annual one.

v1.3 (Research Integrity Release):
- ANNUALIZATION FOLLOWS THE INSTRUMENT'S CALENDAR: the old single factor
  (252*390/BarMinutes) assumed US equity sessions for every asset. On
  1-minute bars BTC trades ~525,600 bars/year (24/7) and FX ~374,400
  (24/5) vs 98,280 for equities, so BTC volatility was understated by
  sqrt(525600/98280) ~ 2.31x. The report agent now uses
  config.bars_per_year_for(symbol) when a symbol is known, and the
  conservative (smallest) factor across the portfolio otherwise.
- TRADE METRICS ARE NET OF COMMISSIONS: the ledger stores realized_pnl
  and commission separately, and fees already hit cash/equity - but
  win_rate/profit_factor were computed on GROSS realized_pnl, flattering
  trade quality relative to the actual net result. Metrics now use
  net_pnl = realized_pnl - commission, and report total_commission.
"""
import numpy as np

from ..base_agent import BaseAgent


def compute_metrics(equity, trades, bars_per_year=98280.0):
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
    # NET of commissions: fees hit cash and equity, so trade-quality
    # metrics must reflect the net result, not the gross one.
    nets = [float(t.get("realized_pnl", 0.0)) - float(t.get("commission", 0.0))
            for t in trades]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    gp = float(sum(wins))
    gl = float(abs(sum(losses)))
    total_fees = float(sum(float(t.get("commission", 0.0)) for t in trades))
    return {"total_return_pct": round(float(eq[-1] / eq[0] - 1.0) * 100, 3),
            "sharpe": round(sharpe, 3), "sortino": round(sortino, 3),
            "sharpe_per_bar": round(mu / sd, 6) if sd > 0 else 0.0,
            "max_drawdown_pct": round(float(dd.min()) * 100, 3),
            "volatility_pct": round(sd * ann * 100, 2),
            "annualized_on": f"{int(bars_per_year)} bars/year",
            "n_trades": len(trades),
            "total_commission": round(total_fees, 2),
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
        # v1.3: per-symbol calendar when a symbol is known; the portfolio's
        # common timeline (conservative smallest factor) otherwise.
        sym = ctx.get("symbol")
        if sym is not None:
            bpy = self.config.bars_per_year_for(sym)
        else:
            bpy = self.config.bars_per_year_portfolio()
        return {"agent": "report", "metrics": compute_metrics(equity, trades, bpy)}
