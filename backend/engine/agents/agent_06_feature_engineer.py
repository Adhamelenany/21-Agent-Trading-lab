"""Agent 06/21 - Feature Engineer (analytical).

Turns raw OHLCV bars into the numeric feature vector consumed by the
analytical agents (MAs, RSI, MACD, Bollinger, ATR, ADX, Stoch, OBV,
VWAP, volatility, returns, Z-score).

v1.3: the VWAP feature is now SESSION-ANCHORED (vwap_session): it resets
at each calendar-day boundary, the traditional intraday benchmark, not a
rolling 30-bar window that silently mixes sessions.
"""
import math

from ..base_agent import BaseAgent
from ..indicators import (sma, ema, rsi, macd, bollinger, atr, adx,
                          stochastic, obv, vwap_session, zscore)


def _f(x):
    """NaN/inf-safe float."""
    x = float(x)
    if x != x or x in (float("inf"), float("-inf")):
        return 0.0
    return x


class FeatureEngineerAgent(BaseAgent):
    id = "feature_engineer"
    name = "Feature Engineer"
    role = "analytical"
    description = "Computes the numeric indicator feature vector from the bars."

    def process(self, ctx):
        df = ctx["bars"]
        close = df["close"]
        line, sig, hist = macd(close)
        up, mid, lo = bollinger(close)
        width = (up - lo) / mid.replace(0, math.nan)
        widths = width.dropna().tail(100)
        bb_pct = _f((widths < widths.iloc[-1]).mean()) if len(widths) else 0.5
        a = atr(df)
        vol = close.pct_change().rolling(20).std()
        vols = vol.dropna().tail(100)
        vol_pct = _f((vols < vols.iloc[-1]).mean()) if len(vols) else 0.5
        s50 = sma(close, 50)
        slope = _f((s50.iloc[-1] - s50.iloc[-10]) / close.iloc[-1]) if len(s50.dropna()) > 10 else 0.0
        o = obv(df)
        feats = {
            "close": _f(close.iloc[-1]),
            "sma20": _f(sma(close, 20).iloc[-1]), "sma50": _f(s50.iloc[-1]),
            "ema12": _f(ema(close, 12).iloc[-1]), "ema26": _f(ema(close, 26).iloc[-1]),
            "rsi": _f(rsi(close).iloc[-1]),
            "macd": _f(line.iloc[-1]), "macd_signal": _f(sig.iloc[-1]),
            "macd_hist": _f(hist.iloc[-1]),
            "bb_upper": _f(up.iloc[-1]), "bb_mid": _f(mid.iloc[-1]), "bb_lower": _f(lo.iloc[-1]),
            "bb_width_pct": bb_pct,
            "atr": _f(a.iloc[-1]), "atr_pct": _f(a.iloc[-1] / close.iloc[-1]),
            "adx": _f(adx(df)[0].iloc[-1]), "stoch": _f(stochastic(df).iloc[-1]),
            "obv_slope": _f(o.iloc[-1] - o.iloc[-6]) if len(o) > 6 else 0.0,
            "vwap": _f(vwap_session(df).iloc[-1]),
            "vol20": _f(vol.iloc[-1]), "vol_pct": vol_pct,
            "ret1": _f(close.pct_change().iloc[-1]),
            "ret5": _f(close.pct_change(5).iloc[-1]),
            "ret20": _f(close.pct_change(20).iloc[-1]),
            "zscore": _f(zscore(close).iloc[-1]),
            "sma50_slope": slope,
        }
        ctx["features"] = feats
        return {"agent": "feature_engineer", "n_features": len(feats),
                "price": feats["close"]}
