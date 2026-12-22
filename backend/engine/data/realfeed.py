"""Real OHLCV data via yfinance (public, no API key needed).

The import is lazy so "simulator" mode works even when yfinance is not
installed. Data is cached for 60 seconds to stay polite with the API.

v1.2: the window comes from config (real_period/real_interval, default
5d of 1-minute bars = ~1950 bars). The old hardcoded 1 day was ~390 bars
(~6.7 trading hours) - backtesting a strategy on that proves nothing.

v1.5.1 (spec P0-09): the volume column is OPTIONAL - some assets do not
provide base volume. When the provider table lacks it, an all-NaN volume
column is added (an explicit absence the quality gate reports as
volume_missing), instead of a KeyError that crashed the feed and looked
like a total price-data outage.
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
            df = df.rename(columns=str.lower)
            # v1.5.1 (spec P0-09): OHLC is required, volume is optional -
            # a missing volume column becomes an explicit NaN column that
            # the data-quality gate reports as volume_missing (never a
            # crash that masks healthy price data).
            cols = ["open", "high", "low", "close"]
            missing = [c for c in cols if c not in df.columns]
            if missing:
                raise RuntimeError(f"price columns {missing} missing from "
                                   f"provider data for {symbol}")
            if "volume" not in df.columns:
                df = df.assign(volume=float("nan"))
            df = df[cols + ["volume"]].dropna(subset=cols)
            cached = {"df": df, "ts": now}
            self._cache[symbol] = cached
        df = cached["df"]
        return df.tail(n) if n else df
