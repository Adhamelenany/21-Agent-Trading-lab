"""Historical research dataset loading (v1.6-closure B4).

The integrated path from frozen local CSV files to a VERIFIED research
dataset:

1. an explicit {symbol: path} mapping (no filename guessing);
2. load each CSV and validate it BEFORE it may enter the engine
   (columns, OHLC relations, finite positive prices, ordering,
   duplicates, cadence, gaps, volume sanity) via engine.data.audit;
3. verify the SAVED dataset manifest against the loaded frames
   (engine.data.audit.verify_manifest - full digest, missing/extra
   symbols, per-symbol content hashes);
4. only then return the dataset: frames + verified manifest + tier.

The tier "historical_research" is never taken from a user string - it
is EARNED by a manifest that verified against the actual bytes of the
data. Without a verified manifest the loader raises DatasetError and
the caller must treat the experiment as inconclusive, never silently
downgrade to simulator semantics.

Raw data stays OUT of the repo (license rule, spec P0-2): what ships
is the register (docs/DATA_SOURCES.md), the download recipe
(scripts/build_dataset_manifest.py) and the manifest produced from it.
"""
from __future__ import annotations

import json
import os

from .audit import (DATA_TIERS, audit_frames, dataset_manifest,
                    verify_manifest)

OHLC_COLUMNS = ("open", "high", "low", "close")


class DatasetError(ValueError):
    """Raised when a dataset cannot be loaded or fails verification -
    the caller must treat the experiment as inconclusive."""


def _load_csv(sym, path):
    import pandas as pd
    if not os.path.exists(path):
        raise DatasetError(f"{sym}: dataset file not found: {path}")
    try:
        df = pd.read_csv(path, index_col=0, parse_dates=True)
    except Exception as exc:  # noqa: BLE001 - surface a clear reason
        raise DatasetError(f"{sym}: cannot parse {path}: {exc}") from exc
    df.columns = [str(c).lower() for c in df.columns]
    if len(df) == 0:
        raise DatasetError(f"{sym}: empty dataset file {path}")
    return df


def _validate_frames(frames, expected_minutes, session_calendars):
    """Structural validation BEFORE any engine use (B4.2). Returns the
    audit records; raises DatasetError on hard failures."""
    audit = audit_frames(frames, expected_minutes=expected_minutes,
                         session_calendars=session_calendars)
    for sym, rec in audit.items():
        if "error" in rec:
            raise DatasetError(f"{sym}: {rec['error']}")
        missing_cols = [c for c in OHLC_COLUMNS
                        if c not in (rec.get("columns") or [])]
        if missing_cols:
            raise DatasetError(
                f"{sym}: missing required OHLC columns {missing_cols}")
        if not rec.get("timestamps_monotonic", False):
            raise DatasetError(
                f"{sym}: timestamps are not strictly increasing")
        if rec.get("duplicate_timestamps", 0):
            raise DatasetError(
                f"{sym}: {rec['duplicate_timestamps']} duplicate "
                "timestamps in dataset")
        if rec.get("non_finite_ohlc_rows", 0):
            raise DatasetError(
                f"{sym}: {rec['non_finite_ohlc_rows']} rows with "
                "non-finite (NaN/Inf) OHLC values")
        if rec.get("non_positive_price_rows", 0):
            raise DatasetError(
                f"{sym}: {rec['non_positive_price_rows']} rows with "
                "non-positive prices")
        if rec.get("ohlc_consistency_violations", 0):
            raise DatasetError(
                f"{sym}: {rec['ohlc_consistency_violations']} rows "
                "violate OHLC relations (high >= max(open, close), "
                "low <= min(open, close), low <= high)")
    return audit


def load_historical_dataset(mapping=None, manifest_path=None,
                             data_dir=None, expected_minutes=None,
                             session_calendars=None, min_bars=1):
    """Load and VERIFY a frozen historical dataset.

    mapping: {symbol: csv path} - the explicit file->symbol contract.
    manifest_path: path to the SAVED manifest JSON (built earlier with
      scripts/build_dataset_manifest.py). Required: the manifest must
      be verified against the loaded bytes BEFORE any research runs
      (B4.3) - building a fresh manifest after loading and calling the
      data historical is NOT verification.
    data_dir: optional convenience - when mapping is None, symbols are
      taken from the manifest and each symbol's CSV is expected at
      f"{data_dir}/{symbol}.csv" (the manifest is the explicit map).
    expected_minutes / session_calendars: optional explicit cadence
      and calendar declarations (scalar/dict per audit_frames).

    Returns {"frames", "manifest", "tier", "source", "audit",
             "verified": True, "manifest_sha256"}.
    Raises DatasetError on ANY load or verification failure."""
    if manifest_path is None:
        raise DatasetError("manifest_path is required - a historical "
                           "dataset without a frozen manifest is not "
                           "verifiable (B4.3)")
    if not os.path.exists(manifest_path):
        raise DatasetError(f"manifest not found: {manifest_path}")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        try:
            manifest = json.load(fh)
        except json.JSONDecodeError as exc:
            raise DatasetError(
                f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or not manifest.get("symbols"):
        raise DatasetError("manifest has no 'symbols' block - refusing "
                           "to load an unverifiable dataset")

    # resolve the explicit symbol -> file mapping
    if mapping is None:
        if data_dir is None:
            raise DatasetError("either mapping or data_dir is required")
        mapping = {sym: os.path.join(str(data_dir), f"{sym}.csv")
                   for sym in manifest["symbols"]}
    unknown = [s for s in mapping if s not in manifest["symbols"]]
    if unknown:
        raise DatasetError(
            f"mapping has symbols absent from the manifest: {unknown}")

    frames = {sym: _load_csv(sym, path) for sym, path in mapping.items()}

    # structural validation BEFORE verification (B4.2)
    audit = _validate_frames(frames, expected_minutes, session_calendars)

    # verify the SAVED manifest against the actual loaded bytes (B4.3)
    v = verify_manifest(manifest, frames, expected_minutes=expected_minutes,
                        session_calendars=session_calendars)
    if not v.get("all_match"):
        raise DatasetError(
            "dataset failed manifest verification: "
            + "; ".join(v.get("breach_reasons") or ["unknown breach"]))

    # B4.6: coverage floor - a historical claim needs a real sample
    n_bars = min(rec.get("n_bars", 0) for rec in audit.values())
    if n_bars < int(min_bars):
        raise DatasetError(
            f"insufficient coverage: smallest symbol has {n_bars} bars "
            f"< required {int(min_bars)}")

    tier = manifest.get("tier")
    if tier != "historical_research":
        # the only tier that may carry OOS claims must be declared AND
        # verified on this data - anything else is exploratory (B4.4)
        if tier not in DATA_TIERS:
            raise DatasetError(f"manifest tier {tier!r} is not a known "
                               f"data tier; known: {sorted(DATA_TIERS)}")
    return {"frames": frames,
            "manifest": manifest,
            "tier": tier,
            "source": manifest.get("source", "undeclared"),
            "audit": audit,
            "verified": True,
            "manifest_sha256": manifest.get("manifest_sha256")}


def fresh_dataset_identity(dataset):
    """The identity block research results carry (B4.5): dataset tier,
    source, manifest digest and per-symbol coverage - so a result can
    never be mistaken for a run on different data."""
    if not dataset or not dataset.get("verified"):
        return None
    m = dataset.get("manifest") or {}
    return {"tier": dataset.get("tier"),
            "source": dataset.get("source"),
            "manifest_sha256": dataset.get("manifest_sha256"),
            "symbols": {s: {"n_bars": r.get("n_bars"),
                            "start": r.get("start"),
                            "end": r.get("end")}
                        for s, r in (dataset.get("audit") or {}).items()}}
