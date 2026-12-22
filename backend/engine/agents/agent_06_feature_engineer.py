"""Agent 06/21 - Feature Engineer (analytical).

Turns raw OHLCV bars into the numeric feature vector consumed by the
analytical agents (MAs, RSI, MACD, Bollinger, ATR, ADX, Stoch, OBV,
VWAP, volatility, returns, Z-score).

v1.3: the VWAP feature is now SESSION-ANCHORED (vwap_session): it resets
at each calendar-day boundary, the traditional intraday benchmark, not a
rolling 30-bar window that silently mixes sessions.

v1.4 (review Sections 9.1/9.2 + the invalid-feature P1 finding):
- feature_validity: every feature that can be structurally invalid
  (not enough history for its window) is flagged. The old _f() silently
  turned NaN into 0.0 - a REAL value an analyst could vote on. Analysts
  now ABSTAIN (direction="abstain", Section 5 contract) when the feature
  they need is invalid instead of voting from a synthetic zero.
- MULTI-TIMEFRAME CONTEXT without look-ahead: htf15/htf1h trend + RSI
  computed on COMPLETED higher-timeframe buckets only. The bucket that
  contains the current bar is still forming - using its (future) close
  would leak information, so it is dropped. The structural context comes
  from H1/H4-equivalent bars, timing and execution stay on the 1m bar
  (review Section 9.2), with htf15_valid / htf1h_valid flags.

v1.5.1 (spec P0-09): features that READ volume (vwap, obv_slope) are
eligibility-gated per finding - when the quality gate reports
volume_missing (absent column or corrupted values), they are INVALID for
this cycle even when the price data is healthy, so the flow agent
abstains instead of voting on fabricated values.
"""
import math

import pandas as pd

from ..base_agent import BaseAgent
from ..indicators import (sma, ema, rsi, macd, bollinger, atr, adx,
                          stochastic, obv, vwap_session, zscore)


def _f(x):
    """NaN/inf-safe float."""
    x = float(x)
    if x != x or x in (float("inf"), float("-inf")):
        return 0.0
    return x


def _htf_features(close, idx, rule, fast=5, slow=20):
    """Higher-timeframe context from COMPLETED buckets only.

    Returns (trend in {-1,0,1}, rsi, n_completed). The bucket that holds
    the last bar is incomplete (its close is the future) and is dropped;
    when the last bar coincides exactly with a bucket boundary the bucket
    is complete and kept."""
    if not isinstance(idx, pd.DatetimeIndex):
        return 0.0, 50.0, 0
    try:
        b = close.resample(rule).last().dropna()
    except (ValueError, TypeError):
        return 0.0, 50.0, 0
    if len(b) < 2:
        return 0.0, 50.0, 0
    freq = pd.tseries.frequencies.to_offset(rule)
    # the bucket containing the last bar is still forming unless the last
    # bar lands exactly on the bucket's right edge
    if b.index[-1] + freq > idx[-1]:
        b = b.iloc[:-1]
    if len(b) < slow + 2:
        return 0.0, 50.0, int(len(b))
    f = sma(b, fast).iloc[-1]
    sl = sma(b, slow).iloc[-1]
    trend = 1.0 if f > sl else -1.0 if f < sl else 0.0
    return trend, _f(rsi(b).iloc[-1]), int(len(b))


class FeatureEngineerAgent(BaseAgent):
    id = "feature_engineer"
    name = "Feature Engineer"
    role = "analytical"
    description = "Numeric indicator features + validity flags + higher-timeframe context."

    def process(self, ctx):
        df = ctx["bars"]
        close = df["close"]
        n = len(close)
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
        idx = df.index
        has_dt = isinstance(idx, pd.DatetimeIndex)
        htf15_trend, htf15_rsi, n15 = _htf_features(close, idx, "15min")
        htf1h_trend, _, n1h = _htf_features(close, idx, "1h")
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
            # v1.4 multi-timeframe context (completed HTF bars only)
            "htf15_trend": htf15_trend, "htf15_rsi": htf15_rsi,
            "htf1h_trend": htf1h_trend,
        }
        # v1.4: structurally-valid flags - an analyst that needs a feature
        # whose history is too short ABSTAINS instead of voting on a zero.
        validity = {
            "sma50": n >= 50, "sma50_slope": n >= 60,
            "rsi": n >= 15, "macd": n >= 35, "macd_hist": n >= 35,
            "bb": n >= 21, "atr": n >= 15, "adx": n >= 30, "stoch": n >= 17,
            "obv_slope": n > 6, "vwap": bool(has_dt) and n >= 2,
            "vol20": n >= 21, "ret20": n >= 21, "zscore": n >= 100,
            "htf15": n15 >= 22, "htf1h": n1h >= 22,
        }
        ctx["features"] = feats
        # v1.5.1 (spec P0-09): features that READ volume are eligibility-
        # gated per finding - when the quality gate reports volume_missing
        # (absent column or corrupted values), vwap/obv_slope are INVALID
        # for this cycle even when the price data is healthy, so the flow
        # agent abstains instead of voting on fabricated values.
        dq = ctx.get("data_quality") or {}
        dq_state = ctx.get("data_quality_state") or {}
        volume_missing = ("volume_missing" in (dq.get("reason_codes") or [])
                          or "volume_missing" in (dq_state.get("reason_codes") or []))
        if volume_missing:
            validity["vwap"] = False
            validity["obv_slope"] = False
        ctx["feature_validity"] = validity
        return {"agent": "feature_engineer", "n_features": len(feats),
                "price": feats["close"],
                "n_valid": int(sum(validity.values())),
                "n_invalid": int(sum(1 for v in validity.values() if not v)),
                "feature_validity": validity}
