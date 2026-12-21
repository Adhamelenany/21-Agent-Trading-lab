"""Real OHLCV data via yfinance (public, no API key needed).

The import is lazy so "simulator" mode works even when yfinance is not
installed. Data is cached for 60 seconds to stay polite with the API.

v1.2: the window comes from config (real_period/real_interval, default
5d of 1-minute bars = ~1950 bars). The old hardcoded 1 day was ~390 bars
(~6.7 trading hours) - backtesting a strategy on that proves nothing.
"""
import time

import pandas as pd


class RealDataFeed:
    REFRESH_SECONDS = 60

    def __init__(self, config):
        self.config = config
        self._cache = {}  # symbol -> {"df": DataFrame, "ts": epoch seconds}

    def _ticker(self, symbol):
        if symbol in self.config.real_symbol_map:
            return self.config.real_symbol_map[symbol]
        if "/" in symbol:
            base, quote = symbol.split("/")
            if len(base) == 3 and len(quote) == 3:
                return f"{base}{quote}=X"      # forex, e.g. EURUSD=X
            return f"{base}-{quote}"            # crypto, e.g. BTC-USD
        return symbol                            # plain equity ticker

    def get_bars(self, symbol, n=None):
        import yfinance as yf  # lazy import
        cached = self._cache.get(symbol)
        now = time.time()
        if cached is None or now - cached["ts"] > self.REFRESH_SECONDS:
            df = yf.download(self._ticker(symbol),
                             period=getattr(self.config, "real_period", "5d"),
                             interval=getattr(self.config, "real_interval", "1m"),
                             progress=False, auto_adjust=False)
            if df is None or df.empty:
                raise RuntimeError(f"No data returned by yfinance for {symbol}")
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
            cached = {"df": df, "ts": now}
            self._cache[symbol] = cached
        df = cached["df"]
        return df.tail(n) if n else df
