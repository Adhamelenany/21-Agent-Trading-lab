"""Agent 21/21 - Reporting & Attribution (analytical).

Performance metrics from an equity curve + trade ledger.

v1.2: per-bar returns are annualized with sqrt(bars_per_year) instead of
the old hardcoded sqrt(252). On 1-minute bars the old factor treated every
minute as a trading day and misstated Sharpe by ~19.75x; volatility_pct
was a per-bar number dressed up as an annual one.

v1.3 (Research Integrity Release):
- ANNUALIZATION FOLLOWS THE INSTRUMENT'S CALENDAR (see config.py).
- TRADE METRICS ARE NET OF COMMISSIONS.

v1.4 (review Section 8.1 + acceptance #5 - the metrics the report
requires): alongside Sharpe/Sortino/MaxDD/WinRate/PF the report now
exposes:
- expectancy per completed trade, avg win / avg loss, trade duration
  (bars), count of COMPLETED round trips;
- exposure time (share of sampled equity points with any open position),
  turnover (traded notional in units of starting equity);
- max consecutive winning / losing streaks;
- average MAE / MFE per completed trade (planned-vs-realised risk);
- win_rate/profit_factor basis is REPORTED ("completed_trades" when
  round-trip records exist, "fills" as the legacy fallback).
Sharpe/volatility remain per-bar + calendar-annualized as in v1.3.

v1.5.1 (spec P0-07/P1-03): completion is read from trade_closed (the
TRADE lifecycle), never from a partial-close leg record; the report
discloses the FULL basis - distinct trade ids, fills, completed and OPEN
lifecycles are four different counts, and win rate / PF / expectancy are
computed on completed lifecycles only, net of every allocated fee.

v1.5.1 hardening (item 6): n_fill_events - the count of DISTINCT
execution events (via fill_id; the two ledger legs of a flip share one
id) is disclosed next to the ledger-record count, so "how many times did
we actually execute" is honestly separated from "how many ledger rows
exist".
"""
import numpy as np

from ..base_agent import BaseAgent


def compute_metrics(equity, trades, bars_per_year=98280.0, equity_points=None):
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

    # ---- trade basis: completed ROUND TRIPS by trade_id when present ----
    # v1.5.1 (spec P0-07/P1-03): completion is read from trade_closed (the
    # TRADE lifecycle), never from a partial-close leg record; legacy
    # records without trade_closed fall back to "closed". The report also
    # discloses the full basis: distinct trade ids, fills, open lifecycles.
    groups = {}
    n_fills = 0
    fill_ids = set()
    for t in trades:
        tid = t.get("trade_id")
        if not tid:
            continue
        n_fills += 1
        # v1.5.1 hardening (item 6): distinct EXECUTION events behind the
        # ledger records (the two legs of a flip share one fill_id)
        if t.get("fill_id"):
            fill_ids.add(t["fill_id"])
        g = groups.setdefault(tid, {"net": 0.0, "closed": False,
                                    "duration": None, "mae": None, "mfe": None})
        g["net"] += float(t.get("realized_pnl", 0.0)) - float(t.get("commission", 0.0))
        trade_closed = t.get("trade_closed")
        if trade_closed is None:
            trade_closed = t.get("closed", False)
        if trade_closed:
            g["closed"] = True
        if t.get("duration_bars") is not None:
            g["duration"] = int(t["duration_bars"])
        if t.get("mae_pct") is not None:
            g["mae"] = float(t["mae_pct"]) if g["mae"] is None else min(g["mae"], float(t["mae_pct"]))
        if t.get("mfe_pct") is not None:
            g["mfe"] = float(t["mfe_pct"]) if g["mfe"] is None else max(g["mfe"], float(t["mfe_pct"]))
    completed = [g for g in groups.values() if g["closed"]]
    open_lifecycles = [g for g in groups.values() if not g["closed"]]
    basis = "completed_trades" if completed else "fills"
    if completed:
        nets = [g["net"] for g in completed]
        durations = [g["duration"] for g in completed if g["duration"] is not None]
        maes = [g["mae"] for g in completed if g["mae"] is not None]
        mfes = [g["mfe"] for g in completed if g["mfe"] is not None]
    else:
        # legacy fill-level fallback (records without a trade_id)
        nets = [float(t.get("realized_pnl", 0.0)) - float(t.get("commission", 0.0))
                for t in trades]
        durations, maes, mfes = [], [], []

    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    gp = float(sum(wins))
    gl = float(abs(sum(losses)))
    total_fees = float(sum(float(t.get("commission", 0.0)) for t in trades))

    # max consecutive win / loss streaks over the net sequence
    max_w = max_l = cur_w = cur_l = 0
    for n in nets:
        if n > 0:
            cur_w += 1
            cur_l = 0
        elif n < 0:
            cur_l += 1
            cur_w = 0
        else:
            cur_w = cur_l = 0
        max_w, max_l = max(max_w, cur_w), max(max_l, cur_l)

    out = {"total_return_pct": round(float(eq[-1] / eq[0] - 1.0) * 100, 3),
           "sharpe": round(sharpe, 3), "sortino": round(sortino, 3),
           "sharpe_per_bar": round(mu / sd, 6) if sd > 0 else 0.0,
           "max_drawdown_pct": round(float(dd.min()) * 100, 3),
           "volatility_pct": round(sd * ann * 100, 2),
           "annualized_on": f"{int(bars_per_year)} bars/year",
           "n_trades": len(trades),
           # v1.5.1 (spec P1-03): transparent trade basis - ledger records,
           # distinct trade ids, fills, completed and OPEN lifecycles are
           # four DIFFERENT counts; win rate / PF / expectancy are computed
           # on completed lifecycles only, net of every allocated fee.
           "distinct_trade_ids": len(groups),
           "n_fills": n_fills if groups else len(trades),
           # v1.5.1 hardening (item 6): distinct execution EVENTS - the two
           # ledger legs of a flip share one fill_id, so this is the honest
           # "how many times did we actually execute" count.
           "n_fill_events": len(fill_ids) if fill_ids else (
               n_fills if groups else len(trades)),
           "n_completed_trade_lifecycles": len(completed) if groups else len(trades),
           "n_open_trade_lifecycles": len(open_lifecycles) if groups else 0,
           "n_completed_trades": len(completed) if groups else len(trades),
           "win_rate_basis": basis,
           "total_commission": round(total_fees, 2),
           "win_rate_pct": round(100 * len(wins) / len(nets), 2) if nets else None,
           "profit_factor": round(gp / gl, 3) if gl > 0 else None,
           # v1.4 Section 8.1 additions
           "expectancy": round(float(np.mean(nets)), 4) if nets else None,
           "avg_win": round(float(np.mean(wins)), 4) if wins else None,
           "avg_loss": round(float(np.mean(losses)), 4) if losses else None,
           "avg_duration_bars": (round(float(np.mean(durations)), 1)
                                 if durations else None),
           "max_consecutive_wins": max_w if nets else None,
           "max_consecutive_losses": max_l if nets else None,
           "avg_mae_pct": round(float(np.mean(maes)) * 100, 4) if maes else None,
           "avg_mfe_pct": round(float(np.mean(mfes)) * 100, 4) if mfes else None}

    # exposure time: share of sampled points carrying open positions
    if equity_points:
        pts = [p for p in equity_points if isinstance(p, dict)]
        if pts:
            exposed = sum(1 for p in pts
                          if float(p.get("gross", 0.0) or 0.0) > 1e-9)
            out["exposure_pct"] = round(100.0 * exposed / len(pts), 2)
    # turnover: traded notional in units of starting equity
    start_eq = float(eq[0]) if eq[0] else None
    if start_eq:
        notional = sum(abs(float(t.get("qty", 0.0)) * float(t.get("price", 0.0)))
                       for t in trades)
        out["turnover_x"] = round(notional / start_eq, 3)
    return out


class ReportAgent(BaseAgent):
    id = "report"
    name = "Performance & Attribution"
    role = "analytical"
    description = "Extended performance metrics with trade lifecycle attribution."

    def process(self, ctx):
        if ctx.get("equity") is not None:
            equity, trades = ctx["equity"], ctx.get("trades", [])
            pts = ctx.get("equity_points")
        elif "agents" in ctx:
            pf = ctx["agents"]["portfolio"]
            equity = [p["equity"] for p in pf.equity_curve]
            trades = pf.trades
            pts = pf.equity_curve
        else:
            equity, trades, pts = [], [], []
        # v1.3: per-symbol calendar when a symbol is known; the portfolio's
        # common timeline (conservative smallest factor) otherwise.
        sym = ctx.get("symbol")
        if sym is not None:
            bpy = self.config.bars_per_year_for(sym)
        else:
            bpy = self.config.bars_per_year_portfolio()
        return {"agent": "report",
                "metrics": compute_metrics(equity, trades, bpy, equity_points=pts)}
