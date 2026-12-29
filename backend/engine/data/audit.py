"""Data audit & dataset manifests (v1.6-dev2, spec P0-2 / P0-3;
hardened v1.6-closure B5).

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
  monotonicity, duplicates, gaps vs the expected cadence, NaN/Inf OHLC
  rows, impossible OHLC relations, non-positive prices, zero/NaN volume,
  coverage window. It reports facts; it never silently repairs anything.
- dataset_manifest(): a reproducible manifest (coverage + content hash +
  source metadata + tier + columns + cadence + session calendar) for a
  set of frames or CSV files. The hash is computed over a CANONICAL
  serialization, so the same data always produces the same manifest
  regardless of file layout.
- verify_manifest(): re-derive the hashes for stored data and compare -
  a post-hoc edit of the data after seeing results is DETECTABLE. The
  check covers the FULL manifest digest (64-hex) plus every symbol,
  including symbols MISSING from and symbols ADDED to the frames.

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

# v1.6-closure (B5): declared session calendars for gap classification.
# The audit NEVER guesses - a calendar must be declared explicitly
# (per symbol via session_calendars, or globally via the same param).
SESSION_CALENDARS = {
    # continuous market - every elapsed non-cadence interval is a gap
    "crypto_24_7": "24/7 continuous (e.g. crypto): all gaps are real",
    # weekday sessions only - a gap fully inside a Sat/Sun weekend is an
    # EXPECTED market closure; overnight weekday gaps stay 'unknown'
    # because a holiday calendar is not embedded here (no guessing).
    "weekday_sessions": "weekday sessions (equities/fx): weekend gaps "
                        "expected; overnight/holiday gaps unknown without "
                        "an exchange calendar",
}

OHLC = ["open", "high", "low", "close"]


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


def _weekend_closure(start, end):
    """True when the [start, end] gap is a Fri/Sat/Sun -> Sat/Sun/Mon
    weekend closure of at most ~4 days (the weekday_sessions calendar).
    Without exchange hours this is the honest classification: overnight
    weekday gaps stay SUSPECT, holiday closures stay SUSPECT."""
    if start is None or end is None:
        return False
    s, e = pd.Timestamp(start), pd.Timestamp(end)
    if e <= s:
        return False
    start_wd, end_wd = s.weekday(), e.weekday()
    if start_wd in (4, 5, 6) and end_wd in (5, 6, 0) \
            and (e - s) <= pd.Timedelta(days=4):
        return True
    return False


def _classify_gaps(idx, diffs, step, calendar):
    """v1.6-closure (B5.3): split raw time gaps into expected market
    closures (declared calendar) and suspect gaps. Without a declared
    calendar the audit reports the raw count and refuses to guess."""
    if not len(diffs):
        return {"session_aware": calendar is not None,
                "calendar": calendar,
                "gaps_total": 0,
                "gaps_expected_closure": 0,
                "gaps_suspect": 0}
    gaps = diffs[diffs > step]
    out = {"session_aware": calendar is not None,
           "calendar": calendar,
           "gaps_total": int(len(gaps))}
    if calendar is None:
        # honest: raw gaps only, no judgment
        out["gaps_expected_closure"] = None
        out["gaps_suspect"] = None
        out["note"] = ("no session calendar declared - gaps are RAW; "
                       "closures cannot be distinguished from real "
                       "missing bars without a calendar")
        return out
    if calendar == "crypto_24_7":
        out["gaps_expected_closure"] = 0
        out["gaps_suspect"] = int(len(gaps))
        return out
    if calendar == "weekday_sessions":
        expected = suspect = 0
        # diffs row k is the interval idx[k-1] -> idx[k]
        for k in gaps.index:
            start_ts = idx[k - 1] if k - 1 >= 0 else None
            end_ts = idx[k]
            if _weekend_closure(start_ts, end_ts):
                expected += 1
            else:
                suspect += 1
        out["gaps_expected_closure"] = expected
        out["gaps_suspect"] = suspect
        out["note"] = ("weekend closures classified as expected; weekday "
                       "overnight/holiday gaps are SUSPECT unless an "
                       "exchange calendar declares them closed")
        return out
    raise ValueError(f"unknown session calendar {calendar!r}; known: "
                     f"{sorted(SESSION_CALENDARS)}")


def _cadence_for(sym, expected_minutes, diffs):
    """v1.6-closure (B5.1): the expected cadence is LOCAL to each symbol.
    A scalar applies to every symbol; a dict {symbol: minutes} declares
    it per instrument; None infers it from THIS symbol's own modal
    interval - never from a previous symbol in the loop."""
    if isinstance(expected_minutes, dict):
        return expected_minutes.get(sym)
    if expected_minutes is not None:
        return float(expected_minutes)
    if len(diffs):
        mode = diffs.mode()
        return (float(mode.iloc[0].total_seconds() / 60.0)
                if len(mode) else None)
    return None


def audit_frames(frames, expected_minutes=None, session_calendars=None):
    """Per-symbol integrity audit. Reports, never repairs.

    Checks (spec P0-3 + v1.6-closure B5):
    - timestamp ordering (strictly increasing) and duplicates;
    - gaps vs the expected cadence (explicit scalar/dict, or inferred
      PER SYMBOL from that symbol's own modal interval), classified
      session-aware when a calendar is declared;
    - NaN rows, non-finite (Inf) rows, non-positive prices and
      impossible OHLC relations (high >= max(open, close),
      low <= min(open, close), low <= high);
    - zero/NaN volume rows, coverage window and realized bar count."""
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
        # cadence / gaps - PER SYMBOL (B5.1)
        cadence = _cadence_for(sym, expected_minutes, diffs)
        if cadence:
            step = pd.Timedelta(minutes=float(cadence))
            expected_bars = int((idx[-1] - idx[0]) / step) + 1
            rec["expected_minutes"] = cadence
            rec["expected_bars_if_continuous"] = expected_bars
            rec["missing_bars_vs_continuous"] = max(0, expected_bars - n)
            calendar = (session_calendars or {}).get(sym) \
                if isinstance(session_calendars, dict) else session_calendars
            rec["gaps"] = _classify_gaps(idx, diffs, step, calendar)
            gaps = diffs[diffs > step]
            rec["n_gaps"] = int(len(gaps))
            rec["largest_gap_minutes"] = round(
                float(gaps.max().total_seconds() / 60.0), 2) \
                if len(gaps) else 0.0
        else:
            rec["gaps"] = {"session_aware": False, "calendar": None,
                            "note": "cadence not determinable"}
        # OHLC sanity - B5.2: NaN AND Inf AND impossible relations
        if all(c in df.columns for c in OHLC):
            num = df[OHLC].apply(pd.to_numeric, errors="coerce")
            rec["nan_ohlc_rows"] = int(num.isna().any(axis=1).sum())
            vals = num.to_numpy(dtype=float)
            finite = np.isfinite(vals)
            rec["non_finite_ohlc_rows"] = int((~finite).any(axis=1).sum())
            o, h, l, c = (vals[:, i] for i in range(4))
            with np.errstate(invalid="ignore"):
                bad_range = (o <= 0) | (h <= 0) | (l <= 0) | (c <= 0)
                bad_rel = (h < np.maximum(o, c)) | (l > np.minimum(o, c)) \
                    | (l > h)
            rec["non_positive_price_rows"] = int(bad_range.sum())
            rec["ohlc_consistency_violations"] = int(bad_rel.sum())
        else:
            rec["ohlc_check"] = "unavailable - OHLC columns missing"
        if "volume" in df.columns:
            vol = pd.to_numeric(df["volume"], errors="coerce")
            rec["nan_volume_rows"] = int(vol.isna().sum())
            rec["zero_volume_rows"] = int((vol == 0).sum())
        rec["columns"] = [str(col) for col in df.columns]
        rec["content_sha256"] = canonical_frame_hash(df)
        out[sym] = rec
    return out


def dataset_manifest(frames=None, files=None, tier="synthetic_experiment",
                     source=None, notes=None, expected_minutes=None,
                     session_calendars=None, license_note=None):
    """A reproducible manifest for one dataset.

    frames: {symbol: DataFrame} OR files: {symbol: path-to-csv}. The
    manifest records the tier (what the data may claim), the source
    register entry name, the license note, per-symbol coverage + columns
    + cadence + content hashes, the session calendar policy, and the
    creation time. Freeze this next to a research result and any later
    edit of the underlying data is detectable via verify_manifest().

    v1.6-closure (B5.4/B5.5): the manifest digest is the FULL 64-hex
    SHA-256 - never a truncated prefix."""
    if tier not in DATA_TIERS:
        raise ValueError(f"unknown data tier {tier!r}; known: "
                         f"{sorted(DATA_TIERS)}")
    if frames is None and files:
        frames = {}
        for sym, path in files.items():
            df = pd.read_csv(path, index_col=0, parse_dates=True)
            df.columns = [str(c).lower() for c in df.columns]
            frames[sym] = df
    symbols = audit_frames(frames, expected_minutes=expected_minutes,
                           session_calendars=session_calendars)
    manifest = {
        "tier": tier,
        "tier_policy": DATA_TIERS[tier],
        "source": source or "undeclared",
        "license_note": license_note or "",
        "notes": notes or "",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "expected_minutes": (expected_minutes
                             if not isinstance(expected_minutes, dict)
                             else "per-symbol"),
        "session_calendars": (session_calendars
                              if session_calendars is not None else "undeclared"),
        "symbols": symbols,
    }
    blob = json.dumps({"tier": tier, "source": manifest["source"],
                       "license_note": manifest["license_note"],
                       "symbols": symbols}, sort_keys=True)
    manifest["manifest_sha256"] = hashlib.sha256(blob.encode()).hexdigest()
    return manifest


def _manifest_digest(tier, source, license_note, symbols):
    blob = json.dumps({"tier": tier, "source": source,
                       "license_note": license_note,
                       "symbols": symbols}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def verify_manifest(manifest, frames, expected_minutes=None,
                    session_calendars=None):
    """Re-derive the per-symbol content hashes AND the full manifest
    digest for the given frames and compare against a stored manifest.

    v1.6-closure (B5.5/B5.6): the check is total -
    - every manifest symbol must be present in the frames (a symbol
      silently REMOVED from the dataset is a breach);
    - every frame symbol must be in the manifest (a silently ADDED
      symbol is a breach);
    - the full 64-hex manifest digest must match (post-hoc edits to
      coverage/cadence/metadata are detected, not just content);
    - the tier must remain one of the known tiers;
    - per-symbol content hashes must match byte-for-byte.
    Returns a verdict dict; 'all_match' is True only when every check
    passes."""
    if not isinstance(manifest, dict) or "symbols" not in manifest:
        return {"all_match": False, "error": "malformed manifest: no "
                "'symbols' block - refusing to verify"}
    stored_symbols = manifest.get("symbols") or {}
    verdicts = {}
    for sym, rec in stored_symbols.items():
        df = (frames or {}).get(sym)
        got = canonical_frame_hash(df) if df is not None else None
        want = rec.get("content_sha256")
        verdicts[sym] = {
            "match": bool(got is not None and got == want),
            "expected_sha256": want,
            "actual_sha256": got,
            "present": df is not None,
        }
    extra = [s for s in (frames or {}) if s not in stored_symbols]
    missing = [s for s in stored_symbols if s not in (frames or {})]
    # full digest over the stored metadata + freshly derived symbol data
    fresh_symbols = audit_frames(
        frames, expected_minutes=expected_minutes,
        session_calendars=session_calendars)
    digest_match = None
    want_digest = manifest.get("manifest_sha256")
    if isinstance(want_digest, str) and len(want_digest) == 64:
        got_digest = _manifest_digest(
            manifest.get("tier"), manifest.get("source"),
            manifest.get("license_note", ""),
            {s: fresh_symbols[s] for s in stored_symbols
             if s in fresh_symbols})
        digest_match = bool(got_digest == want_digest)
    elif want_digest is not None:
        # legacy/truncated digest (e.g. 16-hex) - cannot verify
        digest_match = None
    tier_ok = manifest.get("tier") in DATA_TIERS
    per_symbol_ok = bool(verdicts) and all(
        v["match"] for v in verdicts.values())
    all_match = bool(per_symbol_ok and not extra and not missing
                     and digest_match is True and tier_ok)
    result = {"per_symbol": verdicts,
              "symbols_not_in_manifest": extra,
              "symbols_missing_from_frames": missing,
              "manifest_digest_match": digest_match,
              "tier_valid": tier_ok,
              "all_match": all_match}
    if not all_match:
        reasons = []
        if missing:
            reasons.append(f"symbols missing from frames: {missing}")
        if extra:
            reasons.append(f"symbols not in manifest: {extra}")
        if digest_match is False:
            reasons.append("manifest digest mismatch - metadata or "
                           "coverage changed after freezing")
        if digest_match is None:
            reasons.append("manifest has no valid 64-hex manifest_sha256 "
                           "(legacy/truncated manifest)")
        if not tier_ok:
            reasons.append(f"unknown tier {manifest.get('tier')!r}")
        if not per_symbol_ok:
            reasons.append("per-symbol content hash mismatch")
        result["breach_reasons"] = reasons
    return result
