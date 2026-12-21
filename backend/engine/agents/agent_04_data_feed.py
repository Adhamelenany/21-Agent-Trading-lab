"""Agent 04/21 - Data Feed (executive).

Fetches/appends OHLCV bars from the configured source: offline GBM
simulator or real public data (yfinance).

v1.3: the timestamp index is PRESERVED end to end. The old reset_index
turned every candle into the same positional id ("399"), so the new
candle guard could never distinguish candles - and each bar now reports
its raw last-bar timestamp (last_bar_ts) for the engine's guard key.
"""
from ..base_agent import BaseAgent
from ..data.simulator import MarketSimulator
from ..data.realfeed import RealDataFeed


class DataFeedAgent(BaseAgent):
    id = "data_feed"
    name = "Data Feed"
    role = "executive"
    description = "Supplies OHLCV bars to the pipeline (simulator or real market data)."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.sim = MarketSimulator(config)
        self.real = None
        self.frames = {}  # symbol -> latest bars DataFrame (used by snapshots)

    def process(self, ctx):
        sym = ctx["symbol"]
        if ctx.get("bars_override"):
            # Replay/injection mode (backtest, adversarial tests): use the
            # bars already placed in ctx, do not touch live feed state.
            # v1.3: the timestamp index is PRESERVED - the candle guard keys
            # on it, and resetting it to a RangeIndex turned every candle
            # into the same id "N-1", silently freezing the pipeline.
            df = ctx["bars"].tail(self.config.history_bars)
            ctx["bars"] = df
            return {"agent": "data_feed", "symbol": sym, "source": "replay",
                    "rows": int(len(df)), "price": float(df["close"].iloc[-1]),
                    "last_bar_ts": str(df.index[-1]) if len(df.index) else None}
        if self.config.source == "real":
            if self.real is None:
                self.real = RealDataFeed(self.config)
            df = self.real.get_bars(sym)
            self.frames[sym] = df
        else:
            self.sim.step(sym)
            self.frames[sym] = self.sim.get_bars(sym)
        df = self.frames[sym].tail(self.config.history_bars)
        ctx["bars"] = df
        return {"agent": "data_feed", "symbol": sym, "source": self.config.source,
                "rows": int(len(df)), "price": float(df["close"].iloc[-1]),
                "last_bar_ts": str(df.index[-1]) if len(df.index) else None}
