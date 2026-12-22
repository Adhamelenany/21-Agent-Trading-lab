"""Agent 05/21 - Data Quality (analytical).

v1.3: full OHLCV integrity gate. The old version only dropped NaN/non-
positive closes, so an analyst could vote with high confidence on bars
that were structurally impossible (high < close), duplicated, out of
order, or stale. Checks now cover:
- NaN rows / non-positive prices in open/high/low/close (dropped);
- OHLC structure: high >= max(open, close), low <= min(open, close),
  high >= low (violations dropped - impossible bars);
- volume missing or negative (repaired to 0.0, counted);
- duplicate timestamps (deduplicated, keep last) and a non-monotonic
  index (counted);
- unexpected time gaps (> 5x the median bar interval - REPORTED only:
  sessions genuinely gap, dropping bars would silently misalign);
- staleness of the last bar vs wall clock (live mode only; replay /
  backtest contexts are exempt - their timestamps are historical).
Violating price rows are dropped, duplicates deduplicated; the remaining
findings are REPORTED via ctx["data_quality"] so downstream agents and
the dashboard can see when an input is degraded instead of silently
trusting it.

v1.4: a DatetimeIndex is PRESERVED end to end - the old unconditional
reset_index silently broke every session-aware feature downstream
(vwap_session fell back to a rolling window) and made the new
multi-timeframe context impossible. ctx["data_quality"] is now also
enforced downstream: the risk manager blocks NEW orders on degraded
input (acceptance #2), while risk-reducing orders still pass.

v1.5 (spec 4.6/5.1): findings land in ONE accumulating, monotonic
DataQualityState per symbol (contracts.DataQualityState): corrupt OHLC /
duplicate timestamps / staleness BLOCK new entries; volume problems
degrade confidence only; repairs are never silent (repaired_fields +
rows_in/rows_out); the state reaches the risk manager and health via
ctx["data_quality_state"] and persists across cycles until an explicit
reset.
"""
from datetime import datetime, timezone

import pandas as pd

from ..base_agent import BaseAgent
from ..contracts import DataQualityState

CORE = ["open", "high", "low", "close"]


class DataQualityAgent(BaseAgent):
    id = "data_quality"
    name = "Data Quality"
    role = "analytical"
    description = "Validates OHLCV data (structure, duplicates, gaps, staleness) before analysis."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.states = {}   # symbol -> DataQualityState (persists across cycles)

    def state_for(self, symbol):
        if symbol not in self.states:
            self.states[symbol] = DataQualityState(symbol)
        return self.states[symbol]

    def reset_symbol(self, symbol):
        """Explicit re-validation (never called implicitly)."""
        self.states[symbol] = DataQualityState(symbol)

    def process(self, ctx):
        df = ctx["bars"]
        rows_in = len(df)
        st = self.state_for(ctx.get("symbol", "?"))
        issues = {"nan_rows": 0, "bad_prices": 0, "ohlc_violations": 0,
                  "bad_volume": 0, "duplicate_ts": 0, "non_monotonic": 0,
                  "time_gaps": 0, "stale_bar": 0}
        if rows_in == 0 or not all(c in df.columns for c in CORE):
            ctx["bars"] = df
            st.raise_severity("blocked", "empty_frame_or_missing_columns",
                              status="blocked")
            ctx["data_quality"] = {"ok": False, "issues": issues,
                                   "reason": "empty frame or missing columns",
                                   "severity": "blocked"}
            ctx["data_quality_state"] = st.to_dict()
            return {"agent": "data_quality", "rows_in": int(rows_in),
                    "rows_out": 0, "issues": issues, "status": "empty"}

        # --- price sanity -------------------------------------------------
        nan_mask = df[CORE].isna().any(axis=1)
        issues["nan_rows"] = int(nan_mask.sum())
        bad_price_mask = (df[CORE] <= 0).any(axis=1)
        issues["bad_prices"] = int(bad_price_mask.sum())
        bad_ohlc = ((df["high"] < df[["open", "close"]].max(axis=1))
                    | (df["low"] > df[["open", "close"]].min(axis=1))
                    | (df["high"] < df["low"]))
        issues["ohlc_violations"] = int(bad_ohlc.sum())

        # --- volume (counted on the ORIGINAL frame: it is diagnostic, and
        #     rows dropped for price violations may also carry bad volume) --
        vol_bad = df["volume"].isna() | (df["volume"] < 0)
        issues["bad_volume"] = int(vol_bad.sum())

        df = df[~(nan_mask | bad_price_mask | bad_ohlc)]
        df = df.assign(volume=df["volume"].fillna(0.0).clip(lower=0.0))

        # --- timestamp integrity ------------------------------------------
        idx = df.index
        if hasattr(idx, "duplicated"):
            issues["duplicate_ts"] = int(idx.duplicated().sum())
            df = df[~idx.duplicated(keep="last")]
        if isinstance(df.index, pd.DatetimeIndex):
            diffs = df.index.to_series().diff().dropna()
            issues["non_monotonic"] = int((diffs < pd.Timedelta(0)).sum())
            df = df[df.index.to_series().diff().fillna(pd.Timedelta(0)) >= pd.Timedelta(0)]
            diffs = df.index.to_series().diff().dropna()
            if len(diffs) and diffs.median() > pd.Timedelta(0):
                issues["time_gaps"] = int((diffs > 5 * diffs.median()).sum())
            # staleness: only meaningful in live mode - replay/backtest
            # contexts set ctx["replay"] (their timestamps are historical)
            if not ctx.get("replay"):
                try:
                    last = df.index[-1]
                    if last.tzinfo is None:
                        last = last.tz_localize(timezone.utc)
                    now = datetime.now(timezone.utc)
                    median = diffs.median() if len(diffs) else pd.Timedelta(minutes=1)
                    grace = max(5 * median, pd.Timedelta(minutes=5))
                    if now - last > grace:
                        issues["stale_bar"] = 1
                except (TypeError, ValueError, IndexError):
                    pass  # exotic index -> skip staleness, never crash the pipeline

        # v1.4: a DatetimeIndex is PRESERVED end to end. The unconditional
        # reset_index silently broke every session-aware feature downstream
        # (vwap_session fell back to a rolling window) and made the new
        # multi-timeframe context impossible.
        if not isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index(drop=True)
        ctx["bars"] = df

        severe = (issues["ohlc_violations"] + issues["bad_prices"]
                  + issues["duplicate_ts"] + issues["non_monotonic"]
                  + issues["stale_bar"])
        status = "ok" if rows_in == len(df) and severe == 0 else (
            "degraded" if severe else "cleaned")

        # v1.5 (spec 4.6/5.1): findings land in ONE accumulating, monotonic
        # DataQualityState per symbol. Corrupt OHLC / duplicate timestamps /
        # staleness BLOCK new entries; volume problems degrade confidence
        # only (volume-dependent features are flagged for eligibility).
        repairs = []
        if rows_in != len(df):
            repairs.append("rows_dropped")
        if issues["bad_volume"]:
            repairs.append("volume_repaired_to_zero")
        if issues["ohlc_violations"] or issues["bad_prices"] or issues["duplicate_ts"] \
                or issues["non_monotonic"] or issues["stale_bar"]:
            st.raise_severity("blocked", "corrupt_ohlc",
                              affected_features=["all"], status="blocked")
        if issues["bad_volume"]:
            st.raise_severity("degraded", "volume_missing",
                              affected_features=["volume", "vwap", "obv"],
                              status="degraded")
        if issues["time_gaps"]:
            st.raise_severity("warn", "time_gap", status="cleaned_usable")
        if repairs:
            st.raise_severity(st.severity if st.severity != "ok" else "warn",
                              "repaired_rows", status=st.status)
        st.repaired_fields.extend(r for r in repairs if r not in st.repaired_fields)

        ctx["data_quality"] = {"ok": status == "ok" and st.severity == "ok",
                               "issues": issues,
                               "status": status,
                               "severity": st.severity,
                               "reason_codes": list(st.reason_codes),
                               "repaired_fields": list(st.repaired_fields),
                               "affected_features": list(st.affected_features),
                               "blocks_new_entries": st.blocks_new_entries(),
                               "confidence_factor": st.confidence_factor()}
        ctx["data_quality_state"] = st.to_dict()
        return {"agent": "data_quality", "rows_in": int(rows_in),
                "rows_out": int(len(df)), "issues": issues,
                "status": status, "severity": st.severity}
