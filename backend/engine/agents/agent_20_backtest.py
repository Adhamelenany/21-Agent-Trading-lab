"""Agent 20/21 - Backtester (executive).

Vectorized replay of a combined trend/momentum/mean-reversion strategy
over historical bars. No lookahead: positions are shifted one bar.
"""
import numpy as np
import pandas as pd

from ..base_agent import BaseAgent
from ..indicators import sma, macd, zscore
from .agent_21_report import compute_metrics


class BacktestAgent(BaseAgent):
    id = "backtest"
    name = "Backtester"
    role = "executive"
    description = "Vectorized historical replay -> equity curve + metrics."

    def process(self, ctx):
        if ctx.get("mode") != "backtest":
            return {"agent": "backtest", "skipped": True}
        df = ctx["bars"].reset_index(drop=True)
        close = df["close"]
        s20, s50 = sma(close, 20), sma(close, 50)
        hist = macd(close)[2]
        z = zscore(close, 100)
        score = ((s20 > s50).astype(int) + (hist > 0).astype(int) + (z < -1).astype(int)
                 - (s20 < s50).astype(int) - (hist < 0).astype(int) - (z > 1).astype(int))
        pos = np.where(score >= 2, 1.0, np.where(score <= -2, -1.0, 0.0))
        pos = pd.Series(pos, index=df.index).shift(1).fillna(0.0)
        rets = close.pct_change().fillna(0.0)
        cost = (self.config.commission_bps + self.config.slippage_bps) / 10000.0
        strat = pos * rets - pos.diff().abs().fillna(0.0) * cost
        equity = self.config.initial_capital * (1.0 + strat).cumprod()
        metrics = compute_metrics(list(equity.values), [])
        out = {"agent": "backtest", "symbol": ctx["symbol"], "bars": int(len(df)),
               "metrics": metrics,
               "equity": [round(float(v), 2) for v in equity.tail(250).values],
               "n_position_changes": int((pos.diff().abs() > 0).sum())}
        self.last_output = out
        return out
