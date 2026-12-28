"""Data audit & dataset manifests (v1.6-dev2, spec P0-2 / P0-3).

Three explicit data tiers - the tier decides what a dataset may be used
for, and the answer travels WITH the data instead of living in someone's
head:

- "synthetic_experiment"  : simulator output. Proves pipeline/book
  integrity ONLY. Never evidence of market edge (docs/EXPERIMENTS.md).
- "real_exploratory_short": live-provider windows (default 5d of 1m via
  yfinance). Good for connectivity/shape checks and live operation; NOT
  a statistical sample (too short, single regime, no coverage contract).
- "historical_research"   : a frozen, manifest-carrying dataset with a
  documented source, license note, coverage window, gap audit and
  content hash. The ONLY tier allowed to support out-of-sample claims.

What this module does:
- audit_frames(): per-symbol integrity audit of OHLCV frames - timestamp
  monotonicity, duplicates, gaps vs the expected cadence, NaN/zero-volume
  counts. It reports facts; it never silently repairs anything.
- dataset_manifest(): a reproducible manifest (coverage + content hash +
  source metadata + tier) for a set of frames or CSV files. The hash is
  computed over a CANONICAL serialization, so the same data always
  produces the same manifest regardless of file layout.
- verify_manifest(): re-derive the hash for stored data and compare -
  a post-hoc edit of the data after seeing results is DETECTABLE.

Licensing rule (spec P0-2): raw market data files are NOT committed to
the repo. What is committed is the register (docs/DATA_SOURCES.md), the
download instructions (scripts/build_dataset_manifest.py) and the
manifests/hashes the runs were produced from.
"""
import hashlib
import json
import math
import time

import numpy as np
import pandas as pd

DATA_TIERS = {
    "synthetic_experiment": {
        "may_support_oos_claims": False,
        "note": "simulator output - pipeline integrity only, never edge"},
    "real_exploratory_short": {
        "may_support_oos_claims": False,
        "note": "short live window (default 5d/1m) - connectivity and "
                "live operation only, not a statistical sample"},
    "historical_research": {
        "may_support_oos_claims": True,
        "note": "frozen dataset with source register entry + manifest; "
                "the only tier allowed to support OOS claims"},
}


def canonical_frame_hash(df):
    """Stable content hash of an OHLCV frame.

    The frame is serialized canonically (fixed column order, ISO index,
    repr-precision floats) so the SAME data always hashes identically -
    across process restarts, pandas versions' float formatting quirks
    notwithstanding (we format with %.10f ourselves)."""
    if df is None or len(df) == 0:
        return hashlib.sha256(b"<empty>").hexdigest()
    cols = [c for c in ("open", "high", "low", "close", "volume")
            if c in df.columns]
    h = hashlib.sha256()
    h.update(("|".join(cols)).encode())
    for ts, row in zip(df.index, df[cols].to_numpy()):
        h.update(str(ts).encode())
        for v in row:
            # NaN is a legitimate value (e.g. FX volume) - encode it
            # explicitly rather than letting it break the formatting
            h.update(("nan" if (isinstance(v, float) and math.isnan(v))
                      else f"{float(v):.10f}").encode())
    return h.hexdigest()


def audit_frames(frames, expected_minutes=None):
    """Per-symbol integrity audit. Reports, never repairs.

    Checks (spec P0-3): timestamp ordering (strictly increasing),
    duplicate timestamps, gaps vs the expected cadence (from the data
    itself when expected_minutes is None), NaN OHLC rows, zero/NaN
    volume rows, coverage window and realized bar count. Sessions and
    holidays make some "gaps" legitimate (equities close overnight) -
    the audit reports gap statistics and leaves the judgment to the
    documented session calendar, it does not guess."""
    out = {}
    for sym, df in (frames or {}).items():
        n = len(df)
        idx = df.index
        rec = {"n_bars": int(n)}
        if n == 0:
            rec["error"] = "empty frame"
            out[sym] = rec
            continue
        rec["start"] = str(idx[0])
        rec["end"] = str(idx[-1])
        # ordering: strictly increasing, no repeats
        ts = pd.Series(idx)
        diffs = ts.diff().dropna()
        repeats = int((diffs == pd.Timedelta(0)).sum())
        rec["duplicate_timestamps"] = repeats
        rec["timestamps_monotonic"] = bool((diffs > pd.Timedelta(0)).all()) \
            if len(diffs) else True
        # cadence / gaps
        if expected_minutes is None and len(diffs):
            mode = diffs.mode()
            expected_minutes = float(mode.iloc[0].total_seconds() / 60.0) \
                if len(mode) else None
        if expected_minutes:
            step = pd.Timedelta(minutes=float(expected_minutes))
            expected_bars = int((idx[-1] - idx[0]) / step) + 1
            rec["expected_minutes"] = expected_minutes
            rec["expected_bars_if_continuous"] = expected_bars
            rec["missing_bars_vs_continuous"] = max(0, expected_bars - n)
            gaps = diffs[diffs > step]
            rec["n_gaps"] = int(len(gaps))
            rec["largest_gap_minutes"] = round(
                float(gaps.max().total_seconds() / 60.0), 2) if len(gaps) else 0.0
        # OHLC sanity
        ohlc = ["open", "high", "low", "close"]
        rec["nan_ohlc_rows"] = int(df[ohlc].isna().any(axis=1).sum()) \
            if all(c in df.columns for c in ohlc) else None
        if "volume" in df.columns:
            vol = pd.to_numeric(df["volume"], errors="coerce")
            rec["nan_volume_rows"] = int(vol.isna().sum())
            rec["zero_volume_rows"] = int((vol == 0).sum())
        rec["content_sha256"] = canonical_frame_hash(df)
        out[sym] = rec
    return out


def dataset_manifest(frames=None, files=None, tier="synthetic_experiment",
                     source=None, notes=None, expected_minutes=None):
    """A reproducible manifest for one dataset.

    frames: {symbol: DataFrame} OR files: {symbol: path-to-csv}. The
    manifest records the tier (what the data may claim), the source
    register entry name, per-symbol coverage + content hashes, and the
    creation time. Freeze this next to a research result and any later
    edit of the underlying data is detectable via verify_manifest()."""
    if tier not in DATA_TIERS:
        raise ValueError(f"unknown data tier {tier!r}; known: "
                         f"{sorted(DATA_TIERS)}")
    if frames is None and files:
        frames = {}
        for sym, path in files.items():
            df = pd.read_csv(path, index_col=0, parse_dates=True)
            df.columns = [str(c).lower() for c in df.columns]
            frames[sym] = df
    manifest = {
        "tier": tier,
        "tier_policy": DATA_TIERS[tier],
        "source": source or "undeclared",
        "notes": notes or "",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "symbols": audit_frames(frames, expected_minutes=expected_minutes),
    }
    blob = json.dumps({"tier": tier, "source": manifest["source"],
                       "symbols": manifest["symbols"]}, sort_keys=True)
    manifest["manifest_sha256"] = hashlib.sha256(
        blob.encode()).hexdigest()[:16]
    return manifest


def verify_manifest(manifest, frames, expected_minutes=None):
    """Re-derive the per-symbol content hashes for the given frames and
    compare against a stored manifest. Returns a per-symbol verdict -
    'match' means the data is byte-for-byte the data the manifest was
    frozen on; any 'mismatch' means the data changed AFTER the results
    were produced (a post-hoc edit - spec P0-1's negative case)."""
    verdicts = {}
    for sym, rec in (manifest.get("symbols") or {}).items():
        df = (frames or {}).get(sym)
        got = canonical_frame_hash(df) if df is not None else None
        want = rec.get("content_sha256")
        verdicts[sym] = {
            "match": bool(got is not None and got == want),
            "expected_sha256": want,
            "actual_sha256": got,
        }
    extra = [s for s in (frames or {}) if s not in (manifest.get("symbols") or {})]
    return {"per_symbol": verdicts,
            "symbols_not_in_manifest": extra,
            "all_match": bool(verdicts) and all(
                v["match"] for v in verdicts.values()) and not extra}
