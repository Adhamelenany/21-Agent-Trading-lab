#!/usr/bin/env python3
"""RC-03 Negative Smoke (spec TIL-v1.5.2-RC031-EE-02 section 14).

Drives the REAL engine cycle with a planted position + pending orders +
a known stop, snapshots the FULL financial/executive state, injects a
candle that is fresh vs the watermark but STALE vs the DQ clock (formally
valid OHLC, explicitly final - the only refusal reason is staleness),
re-runs the cycle and proves ZERO financial/executive movement.

PASS criteria (14.3): no fill from the stale candle, no stop trigger, no
financial/ledger change, no fill_seq increase, no new fill_id/ledger
record, watermark NOT advanced for the refused event, refusal auditable,
and a risk-reducing pending order is never silently dropped. The RESTART
phase (RC-03.1) additionally proves the quarantine evidence survives a
restart and the restored engine still refuses the same candidate.

Outputs: JSON + Markdown artifacts (default under docs/evidence/).
"""
import argparse
import copy
import datetime
import hashlib
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "backend")))

from engine.config import EngineConfig          # noqa: E402
from engine.pipeline import build_engine        # noqa: E402
from engine.validation import make_event_id     # noqa: E402

SYMBOL = "BTC/USD"
STALE_TS = "2026-06-15T12:00:00+00:00"


def _sha(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _bars(ts, o=100.0, h=102.0, l=95.0, c=101.0, n=5):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=n, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o] * n, "high": [h] * n, "low": [l] * n,
                         "close": [c] * n, "volume": [1000.0] * n}, index=idx)


def _snapshot(e):
    pf, ex = e.agents["portfolio"], e.agents["execution"]
    return {
        "equity": pf.equity_value(),
        "cash": pf.cash,
        "positions": copy.deepcopy(pf.positions),
        "trades": copy.deepcopy(pf.trades),
        "fill_seq": ex.fill_seq,
        "order_seq": ex.order_seq,
        "pending": copy.deepcopy(ex.pending),
        "last_price": dict(pf.last_price),
        "peak_equity": pf.peak_equity,
        "equity_curve": copy.deepcopy(pf.equity_curve),
        "breaker_tripped": pf.breaker_tripped,
        "processed_events": dict(e.processed_events),
        "bar_watermarks": dict(e.bar_watermarks),
        "last_bar_ts": dict(e.last_bar_ts),
        "last_mark_ts": dict(pf.last_mark_ts),
        "last_committed_feed_meta": copy.deepcopy(e.last_committed_feed_meta),
        "refusals_total": ex.refusals_total,
        "stale_refusals_total": ex.stale_refusals_total,
        "deferred_expired_total": ex.deferred_expired_total,
        # RC031-P0-02: the quarantine ledger + counters participate in the
        # full-state comparison (equity alone is never a proof)
        "rejected_candidates": copy.deepcopy(e.rejected_candidates),
        "quarantined_total": e.quarantined_total,
        "event_counters": dict(e.event_counters),
    }


def _freeze_stale(e):
    """Inject a candle fresh vs the watermark but STALE vs the DQ clock."""
    ts = (pd.Timestamp(e.last_bar_ts[SYMBOL])
          + pd.Timedelta(minutes=1)).isoformat()
    e.config.dq_time_anchor = (pd.Timestamp(ts)
                               + pd.Timedelta(minutes=30)).isoformat()
    feed = e.agents["data_feed"]
    real_run = feed.run
    df = _bars(ts)

    def frozen(fctx, _df=df, _ts=ts, _real=real_run):
        if fctx.get("symbol") != SYMBOL:
            return _real(fctx)
        fctx["bars"] = _df
        return {"agent": "data_feed", "last_bar_ts": _ts, "status": "success",
                "bar_meta": {"symbol": SYMBOL, "timeframe": "1m",
                             "timestamp": _ts, "is_final": True}}
    feed.run = frozen
    return ts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default=os.path.join(
        os.path.dirname(__file__), "..", "docs", "evidence"))
    args = ap.parse_args()
    outdir = os.path.abspath(args.outdir)
    os.makedirs(outdir, exist_ok=True)

    run_id = f"NR-RC03-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    e = build_engine(EngineConfig(persist_path=""))
    e.run_cycle()                                  # seed the sim timeline
    pf, ex = e.agents["portfolio"], e.agents["execution"]

    # a known position, a known stop, a pending ENTRY and a pending CLOSE
    # (separate concerns; the close is the risk-reducing order under the
    # never-dropped-silently rule)
    price = float(pf.last_price[SYMBOL])
    pf.positions[SYMBOL] = {"qty": 0.05, "avg": price, "trade_id": "T0390",
                            "stop_price": round(price * 0.97, 6)}
    pf.peak_equity = pf.equity_value()
    ex.pending[SYMBOL] = {"kind": "target", "symbol": SYMBOL, "side": "buy",
                          "qty": 10.0, "ref_price": price,
                          "order_id": "O039001", "event_id": "evt:smoke",
                          "signal_ts": e.last_bar_ts[SYMBOL]}
    ex.pending["AAPL"] = {"kind": "close", "symbol": "AAPL", "side": "sell",
                          "qty": 10.0, "ref_price": 200.0,
                          "order_id": "O039002", "event_id": "evt:smoke",
                          "signal_ts": e.last_bar_ts["AAPL"],
                          "execution_deferred": True,
                          "defer_until_session_open": True,
                          "deferred_at_ts": 0.0, "expiry_ts": None,
                          "deferred_sessions_left": 1, "open_evaluations": 99}

    before = _snapshot(e)
    before_tree = _sha(before)

    injected_ts = _freeze_stale(e)
    e.run_cycle()

    after = _snapshot(e)
    after_tree = _sha(after)

    checks = {}
    checks["no_fill_from_stale"] = len(after["trades"]) == len(before["trades"])
    checks["no_new_fill_id"] = after["fill_seq"] == before["fill_seq"]
    checks["no_cash_change"] = after["cash"] == before["cash"]
    checks["no_position_change"] = after["positions"] == before["positions"]
    checks["no_stop_trigger"] = after["positions"].get(SYMBOL, {}).get(
        "stop_price") == before["positions"].get(SYMBOL, {}).get("stop_price")
    checks["no_ledger_growth"] = len(after["trades"]) == len(before["trades"])
    checks["watermark_not_advanced"] = (
        after["bar_watermarks"].get(f"{SYMBOL}|1m")
        == before["bar_watermarks"].get(f"{SYMBOL}|1m")
        and after["last_bar_ts"].get(SYMBOL)
        == before["last_bar_ts"].get(SYMBOL))
    checks["event_not_committed"] = make_event_id(
        SYMBOL, injected_ts, "1m") not in after["processed_events"]
    checks["refusal_auditable"] = (
        e.agents["execution"].last_refusal is not None
        and e.agents["execution"].last_refusal.get("code")
        == "price_execution_ineligible"
        and (e.health_status()["checks"].get("last_rejections")
             .get(SYMBOL, {}).get("status", "").startswith("quarantined_")))
    # RC031-P0-02: the quarantine LEDGER holds the refused candidate with
    # its identity and reasons (schema v7 - restoreable evidence)
    checks["quarantine_ledger_recorded"] = (
        make_event_id(SYMBOL, injected_ts, "1m") in e.rejected_candidates
        and bool((e.rejected_candidates.get(make_event_id(
            SYMBOL, injected_ts, "1m")) or {}).get("reason_codes")))
    checks["stale_refusal_counted"] = (
        after["stale_refusals_total"] > before["stale_refusals_total"])
    checks["risk_reducing_order_not_silently_dropped"] = (
        "AAPL" in after["pending"])
    # the injected symbol's mark was HELD (other symbols legitimately
    # marked their own fresh candles in the same cycle)
    checks["mark_held"] = (after["last_mark_ts"].get(SYMBOL)
                           == before["last_mark_ts"].get(SYMBOL)
                           and after["last_price"].get(SYMBOL)
                           == before["last_price"].get(SYMBOL))
    fin_unchanged = (
        after["last_price"].get(SYMBOL) == before["last_price"].get(SYMBOL)
        and after["peak_equity"] == before["peak_equity"]
        and after["breaker_tripped"] == before["breaker_tripped"]
        and all(abs(p["equity"] - before["equity"]) < 0.01
                for p in after["equity_curve"][
                    len(before["equity_curve"]):]))
    checks["no_valuation_change"] = fin_unchanged

    # ---- RC031 section 14: the RESTART phase - the evidence survives a
    # restart/restore, and the restored engine still refuses the same
    # stale candidate (no wrongful reprocessing after a restart).
    import tempfile as _tempfile
    with _tempfile.TemporaryDirectory() as _tmp:
        e.config.persist_path = os.path.join(_tmp, "state.json")
        saved = e.save_state("negative_smoke_restart")
        e2 = build_engine(EngineConfig(
            persist_path=e.config.persist_path))
        checks["restart_state_restored"] = (saved and e2.state_restored_ok)
        injected_eid = make_event_id(SYMBOL, injected_ts, "1m")
        checks["restart_quarantine_evidence_persists"] = (
            injected_eid in e2.rejected_candidates
            and bool(e2.rejected_candidates[injected_eid]["reason_codes"]))
        pf2, ex2 = e2.agents["portfolio"], e2.agents["execution"]
        checks["restart_financial_state_identical"] = (
            pf2.cash == pf.cash
            and pf2.positions == pf.positions
            and [dict(t) for t in pf2.trades] == [dict(t) for t in pf.trades]
            and ex2.fill_seq == ex.fill_seq
            and ex2.pending == ex.pending
            and e2.last_bar_ts == e.last_bar_ts
            and e2.bar_watermarks == e.bar_watermarks)
        fills_before_restart = ex2.fill_seq
        # re-deliver the SAME stale candle to the RESTORED engine
        e2.config.dq_time_anchor = e.config.dq_time_anchor
        feed2 = e2.agents["data_feed"]
        real2 = feed2.run
        stale_bars = _bars(injected_ts)

        def frozen2(fctx, _df=stale_bars, _ts=injected_ts, _real=real2):
            if fctx.get("symbol") != SYMBOL:
                return _real(fctx)
            fctx["bars"] = _df
            return {"agent": "data_feed", "last_bar_ts": _ts,
                    "status": "success",
                    "bar_meta": {"symbol": SYMBOL, "timeframe": "1m",
                                 "timestamp": _ts, "is_final": True}}
        feed2.run = frozen2
        e2.run_cycle()
        checks["restart_no_reprocessing"] = (
            ex2.fill_seq == fills_before_restart
            and injected_eid not in e2.processed_events
            and injected_eid in e2.rejected_candidates)

    passed = all(checks.values())
    result = {
        "run_id": run_id,
        "generated_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat(),
        "spec": "TIL-v1.5.2-RC031-EE-02 section 14",
        "semantics_version": __import__(
            "engine.config", fromlist=["SEMANTICS_VERSION"]).SEMANTICS_VERSION,
        "injection": {"symbol": SYMBOL, "ts": injected_ts,
                      "stale_vs": "dq clock (anchor +30min)",
                      "fresh_vs": "watermark", "ohlc": "valid",
                      "finality": "explicit is_final=true"},
        "before_tree_sha": before_tree,
        "after_tree_sha": after_tree,
        "checks": checks,
        "pass": passed,
    }
    json_path = os.path.join(outdir, f"{run_id}.json")
    with open(json_path, "w") as f:
        json.dump(result, f, indent=2, default=str)
    md_path = os.path.join(outdir, f"{run_id}.md")
    with open(md_path, "w") as f:
        f.write(f"# RC-03.1 Negative Smoke - {run_id}\n\n")
        f.write(f"- spec: TIL-v1.5.2-RC031-EE-02 section 14\n")
        f.write(f"- result: **{'PASS' if passed else 'FAIL'}**\n")
        f.write(f"- injected: {SYMBOL} @ {injected_ts} (stale vs DQ clock, "
                "fresh vs watermark, valid OHLC, explicitly final)\n\n")
        f.write("| check | result |\n|---|---|\n")
        for k, v in checks.items():
            f.write(f"| {k} | {'PASS' if v else 'FAIL'} |\n")
    print(json.dumps({"run_id": run_id, "pass": passed,
                      "checks": checks}, indent=2, default=str))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
