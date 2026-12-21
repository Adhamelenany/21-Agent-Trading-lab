"""Agent 04/21 - Data Feed (executive).

Fetches/appends OHLCV bars from the configured source: offline GBM
simulator or real public data (yfinance).

v1.3: every bar report carries `bar_ts` (the newest timestamp) - the
orchestrator's new-bar guard (R3) suppresses duplicate cycles from it.
Also supplies real NEWS headlines (P2 #4) through the same data layer:
the NewsFeed is fetched per symbol in live mode only (never in
backtest/replay, so tests stay offline-deterministic).
"""
from ..base_agent import BaseAgent
from ..data.simulator import MarketSimulator
from ..data.realfeed import RealDataFeed
from ..data.newsfeed import NewsFeed


class DataFeedAgent(BaseAgent):
    id = "data_feed"
    name = "Data Feed"
    role = "executive"
    description = "Supplies OHLCV bars (simulator/real) and news headlines to the pipeline."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.sim = MarketSimulator(config)
        self.real = None
        self.news = NewsFeed(config) if getattr(config, "news_enabled", False) else None
        self.frames = {}  # symbol -> latest bars DataFrame (used by snapshots)

    def process(self, ctx):
        sym = ctx["symbol"]
        if ctx.get("bars_override"):
            # Replay/injection mode (backtest, adversarial tests): use the
            # bars already placed in ctx, do not touch live feed state.
            df = ctx["bars"].tail(self.config.history_bars).reset_index(drop=True)
            ctx["bars"] = df
            return {"agent": "data_feed", "symbol": sym, "source": "replay",
                    "rows": int(len(df)), "price": float(df["close"].iloc[-1]),
                    "bar_ts": None}
        if self.config.source == "real":
            if self.real is None:
                self.real = RealDataFeed(self.config)
            df = self.real.get_bars(sym)
            self.frames[sym] = df
        else:
            self.sim.step(sym)
            self.frames[sym] = self.sim.get_bars(sym)
        df = self.frames[sym].tail(self.config.history_bars).reset_index(drop=True)
        ctx["bars"] = df
        # bar_ts MUST come from the timestamped frame, not the reset copy
        bar_ts = str(self.frames[sym].index[-1]) if len(self.frames[sym]) else None
        # P2 #4: diversified data - attach cached news headlines for the
        # sentiment agent (real mode AND simulator mode; replay excluded).
        if self.news is not None and "news" not in ctx:
            ctx["news"] = self.news.headlines(sym)
        return {"agent": "data_feed", "symbol": sym, "source": self.config.source,
                "rows": int(len(df)), "price": float(df["close"].iloc[-1]),
                "bar_ts": bar_ts}
