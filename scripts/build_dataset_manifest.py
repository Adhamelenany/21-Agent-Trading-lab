#!/usr/bin/env python3
"""Build a dataset manifest for downloaded OHLCV CSV files (v1.6-dev2).

Spec P0-2: raw market data is never committed to the repo - what IS
committed/kept is the download recipe plus the manifest (per-symbol
coverage + content sha256) a research result was produced from. This
script builds that manifest from local CSVs so a run can be reproduced
and any post-hoc data edit can be detected (verify via
engine.data.audit.verify_manifest).

CSV contract: one file per symbol, first column = datetime index,
columns open/high/low/close[/volume].

Usage:
  python scripts/build_dataset_manifest.py --tier historical_research \
      --source "yfinance 1h 2020-01-01..2024-12-31" \
      --out data/manifests/btc-aapl-eurusd-1h.json \
      data/BTC-USD.csv data/AAPL.csv data/EURUSD=X.csv
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "backend"))

from engine.data.audit import dataset_manifest, verify_manifest  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("csvs", nargs="+", help="symbol CSV files")
    ap.add_argument("--tier", default="historical_research",
                    choices=["synthetic_experiment",
                             "real_exploratory_short",
                             "historical_research"])
    ap.add_argument("--source", default="undeclared",
                    help="register entry / download recipe description")
    ap.add_argument("--notes", default="")
    ap.add_argument("--out", default=None, help="write manifest JSON here")
    ap.add_argument("--expected-minutes", type=float, default=None,
                    help="expected bar cadence in minutes (gap audit)")
    args = ap.parse_args()

    files = {}
    for path in args.csvs:
        symbol = os.path.splitext(os.path.basename(path))[0]
        files[symbol] = path
    manifest = dataset_manifest(files=files, tier=args.tier,
                                source=args.source, notes=args.notes,
                                expected_minutes=args.expected_minutes)
    text = json.dumps(manifest, indent=2, default=str)
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as fh:
            fh.write(text + "\n")
        print(f"manifest written: {args.out}")
    else:
        print(text)
    # immediate self-check: the files must verify against their manifest
    frames = {}
    import pandas as pd
    for sym, path in files.items():
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        df.columns = [str(c).lower() for c in df.columns]
        frames[sym] = df
    v = verify_manifest(manifest, frames,
                        expected_minutes=args.expected_minutes)
    status = "OK" if v["all_match"] else "MISMATCH"
    print(f"self-verification: {status}")
    return 0 if v["all_match"] else 1


if __name__ == "__main__":
    sys.exit(main())
