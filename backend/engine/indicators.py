"""Technical indicators implemented with pandas/numpy (no external TA lib)."""
import numpy as np
import pandas as pd


def sma(s, n):
    return s.rolling(n).mean()


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0.0)
    dn = -d.clip(upper=0.0)
    up_m = up.ewm(alpha=1 / n, adjust=False).mean()
    dn_m = dn.ewm(alpha=1 / n, adjust=False).mean()
    rs = up_m / dn_m.replace(0, np.nan)
    r = 100 - 100 / (1 + rs)
    # A series with only up-moves has a zero down-average: RSI is 100, not
    # a NaN silently masked to 50 by fillna (found by the v1.1 unit tests).
    r = r.where(~((dn_m == 0) & (up_m > 0)), 100.0)
    # Fully flat series: no movement at all -> neutral 50.
    r = r.where(~((dn_m == 0) & (up_m == 0)), 50.0)
    return r.fillna(50)


def macd(close, fast=12, slow=26, sig=9):
    line = ema(close, fast) - ema(close, slow)
    signal = ema(line, sig)
    return line, signal, line - signal


def bollinger(close, n=20, k=2):
    mid = sma(close, n)
    sd = close.rolling(n).std()
    return mid + k * sd, mid, mid - k * sd


def _tr(df):
    prev = df["close"].shift()
    return pd.concat([df["high"] - df["low"],
                      (df["high"] - prev).abs(),
                      (df["low"] - prev).abs()], axis=1).max(axis=1)


def atr(df, n=14):
    return _tr(df).ewm(alpha=1 / n, adjust=False).mean()


def adx(df, n=14):
    up = df["high"].diff()
    dn = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    atr_ = _tr(df).ewm(alpha=1 / n, adjust=False).mean().replace(0, np.nan)
    pdi = 100 * plus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr_
    mdi = 100 * minus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr_
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean().fillna(0), pdi.fillna(0), mdi.fillna(0)


def stochastic(df, n=14, k=3):
    ll = df["low"].rolling(n).min()
    hh = df["high"].rolling(n).max()
    fast = 100 * (df["close"] - ll) / (hh - ll).replace(0, np.nan)
    return fast.rolling(k).mean().fillna(50)


def obv(df):
    return (np.sign(df["close"].diff().fillna(0)) * df["volume"]).cumsum()


def vwap(df, n=30):
    tp = (df["high"] + df["low"] + df["close"]) / 3
    num = (tp * df["volume"]).rolling(n).sum()
    den = df["volume"].rolling(n).sum().replace(0, np.nan)
    return (num / den).ffill()


def vwap_session(df):
    """Session-anchored VWAP: resets at each calendar-day boundary of the
    index - the traditional intraday benchmark - instead of a rolling
    30-bar window that silently mixes sessions (v1.3 review finding on the
    volume analyst). Falls back to the rolling vwap when the index is not
    datetime-like."""
    if not isinstance(df.index, pd.DatetimeIndex):
        return vwap(df)
    tp = (df["high"] + df["low"] + df["close"]) / 3
    day = pd.Series(df.index.date, index=df.index)
    num = (tp * df["volume"]).groupby(day).cumsum()
    den = df["volume"].groupby(day).cumsum().replace(0, np.nan)
    return (num / den).ffill()


def zscore(s, n=100):
    m = s.rolling(n).mean()
    sd = s.rolling(n).std().replace(0, np.nan)
    return ((s - m) / sd).fillna(0)
