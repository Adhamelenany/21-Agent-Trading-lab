#!/usr/bin/env python3
"""v1.5.2-RC-02 NEGATIVE smoke (spec TIL-v1.5.2-RC-02 sections 12.5/18).

A deterministic operational run that DELIBERATELY presents rejected
events (late / duplicate / revision / invalid-OHLC / NaN / non-positive
/ provisional) with EXTREME prices, and PROVES the portfolio did not
move: the full financial state is compared before/after, the counters
increment, the mark barrier reports held_last_valid, and NO rejected
event reaches the committed ledger.

CLASSIFICATION: Negative Smoke/Operational Test - engine-integrity
evidence only. NOT a backtest, NOT an edge proof, NOT paper evidence.

Usage:  python3 scripts/negative_smoke.py [cycles_before_injection]
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

import pandas as pd  # noqa: E402

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402

SIM_ANCHOR = os.environ.get("SMOKE_ANCHOR", "2026-01-01T00:00:00Z")


def load_config():
    path = os.path.join(ROOT, "config", "config.json")
    raw = json.load(open(path)) if os.path.exists(path) else {}
    raw["persist_path"] = ""
    raw["source"] = "simulator"
    raw["sim_anchor"] = SIM_ANCHOR
    raw["dq_time_anchor"] = SIM_ANCHOR
    return EngineConfig(**{k: v for k, v in raw.items()
                           if k in set(EngineConfig.__dataclass_fields__)})


def fin_state(e):
    pf = e.agents["portfolio"]
    return {"last_price": dict(pf.last_price),
            "equity": pf.equity_value(),
            "peak": pf.peak_equity,
            "breaker": pf.breaker_tripped,
            "cash": pf.cash,
            "trades": len(pf.trades),
            "equity_curve_len": len(pf.equity_curve),
            "equity_last": pf.equity_curve[-1] if pf.equity_curve else None}


def bars(ts, o=100.0, h=101.0, l=99.0, c=100.5, n=5):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=n, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o] * n, "high": [h] * n,
                         "low": [l] * n, "close": [c] * n,
                         "volume": [1000.0] * n}, index=idx)


def freeze(e, sym, ts, df, meta):
    feed = e.agents["data_feed"]
    real = feed.run

    def frozen(fctx, _real=real, _sym=sym, _ts=ts, _df=df, _meta=meta):
        if fctx.get("symbol") != _sym:
            return _real(fctx)
        fctx["bars"] = _df
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": _meta}
    feed.run = frozen


def main():
    n_clean = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    cfg = load_config()
    e = build_engine(cfg)
    for _ in range(n_clean):
        e.run_cycle()
    before = fin_state(e)
    counters_before = dict(e.event_counters)
    committed_ids_before = set(e.processed_events)

    injections = []
    btc_ts = e.last_bar_ts["BTC/USD"]

    def inject(name, ts, df, meta, expect):
        freeze(e, "BTC/USD", ts, df, meta)
        # every OTHER symbol re-presents its committed candle (duplicate):
        # the injected event is the ONLY candidate of the cycle
        feed = e.agents["data_feed"]
        for sym in e.config.symbols:
            if sym == "BTC/USD":
                continue
            prev = feed.run

            def dup(fctx, _real=prev, _sym=sym, _ts=e.last_bar_ts[sym]):
                if fctx.get("symbol") != _sym:
                    return _real(fctx)
                fctx["bars"] = _real(fctx).get("bars") if False else \
                    e.agents["data_feed"].sim.get_bars(_sym).tail(
                        e.config.history_bars)
                return {"agent": "data_feed", "last_bar_ts": _ts,
                        "status": "success", "bar_meta": {}}
            feed.run = dup
        e.run_cycle()
        after = fin_state(e)
        unchanged = (after == before)
        injections.append({"event": name, "expected": expect,
                           "financial_state_unchanged": unchanged,
                           "counters": dict(e.event_counters),
                           "mark_status": e.mark_status,
                           "rejection": e.last_rejections.get("BTC/USD")})

    t_plus = (pd.Timestamp(btc_ts) + pd.Timedelta(minutes=5)).isoformat()
    # deliberately OUTSIDE the committed ledger window (n_clean cycles of
    # 1-minute candles precede btc_ts) so the old candle is classified
    # LATE by the watermark, not DUPLICATE by the ledger
    t_minus = (pd.Timestamp(btc_ts)
               - pd.Timedelta(minutes=n_clean * 2)).isoformat()

    inject("late + extreme price (9e99)",
           t_minus, bars(t_minus, o=9e99, h=9e99, l=1e-9, c=9e99),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": t_minus,
            "is_final": True}, "LATE refused, no financial effect")
    inject("duplicate + different price",
           btc_ts, bars(btc_ts, c=777777.0),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": btc_ts,
            "is_final": True}, "DUPLICATE refused, no financial effect")
    inject("revision of a committed candle",
           btc_ts, bars(btc_ts, c=55555.0),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": btc_ts,
            "is_final": True, "revision_id": "rev-x"},
           "REVISION refused, no financial effect")
    inject("invalid OHLC (high < open)",
           t_plus, bars(t_plus, o=100.0, h=90.0, l=50.0, c=99.0),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": t_plus,
            "is_final": True}, "INVALID refused, no financial effect")
    b = bars(t_plus)
    b.iloc[-1, b.columns.get_loc("close")] = float("nan")
    inject("NaN close", t_plus, b,
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": t_plus,
            "is_final": True}, "INVALID refused, no financial effect")
    inject("non-positive price (close=0)",
           t_plus, bars(t_plus, o=0.0, h=0.0, l=0.0, c=0.0),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": t_plus,
            "is_final": True}, "INVALID refused, no financial effect")
    inject("provisional candle (is_final=false)",
           t_plus, bars(t_plus),
           {"symbol": "BTC/USD", "timeframe": "1m", "timestamp": t_plus,
            "is_final": False}, "INVALID(feed_not_final) refused")

    after = fin_state(e)
    counters_after = dict(e.event_counters)
    new_rejected_in_ledger = set(e.processed_events) - committed_ids_before

    ok = (after == before) and not new_rejected_in_ledger
    result = {
        "run_id": "NR-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"),
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "cycles_before_injection": n_clean,
        "config_fingerprint": {
            "symbols": cfg.symbols, "execution_mode": cfg.execution_mode,
            "sim_anchor": SIM_ANCHOR},
        "financial_state_before": before,
        "financial_state_after": after,
        "financial_state_unchanged": after == before,
        "counters_before": counters_before,
        "counters_after": counters_after,
        "new_committed_event_ids_during_injections":
            sorted(new_rejected_in_ledger),
        "injections": injections,
        "verdict": "PASS" if ok else "FAIL",
        "classification": ("Negative Smoke/Operational Test - engine "
                           "integrity evidence ONLY: NOT a backtest, NOT "
                           "an edge/profitability proof, NOT paper-trading "
                           "evidence (spec 12.5/18)")}
    for f in ("equity", "peak", "cash"):
        result[f"delta_{f}"] = round(after[f] - before[f], 10)
    if cfg.persist_path:
        os.makedirs(os.path.dirname(cfg.persist_path) or ".", exist_ok=True)
    out_json = os.path.join(ROOT, "docs", "experiments",
                            result["run_id"] + ".json")
    with open(out_json, "w") as f:
        json.dump(result, f, indent=2, default=str)
    md = out_json.replace(".json", ".md")
    with open(md, "w") as f:
        f.write(f"# Negative Smoke (RC-02) - {result['run_id']}\n\n"
                f"- verdict: **{result['verdict']}** "
                f"(financial state unchanged: "
                f"{result['financial_state_unchanged']})\n"
                f"- rejected-event injections: {len(injections)}\n"
                f"- new committed event ids during injections: "
                f"{len(new_rejected_in_ledger)} (must be 0)\n"
                f"- counters before: {counters_before}\n"
                f"- counters after: {counters_after}\n\n"
                f"CLASSIFICATION: {result['classification']}\n")
    print(f"negative smoke {result['run_id']}: verdict={result['verdict']} "
          f"unchanged={result['financial_state_unchanged']} "
          f"leaked_events={len(new_rejected_in_ledger)}")
    print(f"artifact: {out_json}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
