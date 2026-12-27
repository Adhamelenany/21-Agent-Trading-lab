#!/usr/bin/env python3
"""Negative Smoke RC-03.2 - NR-RC032-Quarantine-Durability-Idempotency
(spec TIL-v1.5.2-RC032-QVC-03 section 17).

ONE comprehensive scenario with 18 individually recorded checks:

 1. no fill from the stale candle                    10. persistence file
 2. no new fill id                                      holds the record
 3. no cash/position/stop change              right after run_cycle()
 4. no unjustified ledger growth          11. restart restores everything
 5. no last_price / peak_equity move      12. same event re-delivery:
 6. guard/watermark/last-final               no DQ, no quarantine growth
    restore exactly                       13. same revision id refused
 7. event absent from processed_events    14. new revision id: documented
 8. event present in quarantine              policy runs ONCE
 9. the immediate-save trigger is         15. pending risk-reducing order
    visible (quarantine_checkpoint)          is not silently dropped
                                          16. every refusal explainable
                                              from health/audit
                                          17. a save failure latches
                                              durable_commit_pending
                                          18. no mutated source files are
                                              left behind

Outputs JSON + MD with per-check results and before/after fingerprints.
Usage: python scripts/negative_smoke_rc032.py [--json ...] [--md ...]
"""
import argparse
import copy
import datetime
import hashlib
import json
import os
import sys
import tempfile

_repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_repo_root, "backend"))

import pandas as pd  # noqa: E402

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from engine.validation import make_event_id  # noqa: E402


def _bars(ts, o=100.0, h=102.0, l=99.0, c=101.0):
    idx = pd.date_range(end=pd.Timestamp(ts), periods=1, freq="1min",
                        tz="UTC")
    return pd.DataFrame({"open": [o], "high": [h], "low": [l],
                         "close": [c], "volume": [1000.0]}, index=idx)


def _fingerprint(engine):
    """The full financial + operational snapshot the spec 8.3 mandates."""
    pf = engine.agents["portfolio"]
    ex = engine.agents["execution"]
    feed = engine.agents["data_feed"]
    return {
        "cash": round(pf.cash, 9),
        "positions": copy.deepcopy(pf.positions),
        "trades_len": len(pf.trades),
        "last_ledger_record": (copy.deepcopy(pf.trades[-1])
                               if pf.trades else None),
        "last_price": {s: round(v, 9) for s, v in pf.last_price.items()},
        "equity": round(pf.equity_value(), 9),
        "peak_equity": round(pf.peak_equity, 9),
        "breaker_tripped": pf.breaker_tripped,
        "fill_seq": ex.fill_seq,
        "order_seq": ex.order_seq,
        "pending_len": len(ex.pending),
        "stop_prices": {s: p.get("stop_price")
                        for s, p in pf.positions.items()},
        "last_bar_ts": dict(engine.last_bar_ts),
        "bar_watermarks": dict(engine.bar_watermarks),
        "last_final_ts": {s: str(t)
                          for s, t in feed.last_final_ts.items()},
        "processed_events_len": len(engine.processed_events),
        "rejected_candidates_len": len(engine.rejected_candidates),
        "quarantined_total": engine.quarantined_total,
        "event_counters": dict(engine.event_counters),
        "mark_status": engine.mark_status,
        "last_mark_ts": engine.last_mark_ts,
        "durable_commit_pending": engine.durable_commit_pending,
        "last_committed_feed_meta_len":
            len(engine.last_committed_feed_meta),
    }


def _journal_records(path):
    if not os.path.exists(path):
        return []
    return [json.loads(line) for line in open(path)]


def run(tmp_root):
    checks = []

    def check(num, name, ok, detail=""):
        checks.append({"n": num, "name": name,
                       "result": "PASS" if ok else "FAIL",
                       "detail": detail})
        print(f"[{num:02d}] {'PASS' if ok else 'FAIL'} {name}"
              + (f" - {detail}" if detail else ""))
        return ok

    state_path = os.path.join(tmp_root, "nr-rc032-state.json")
    cfg = EngineConfig(persist_path=state_path,
                       deferred_order_ttl_sec=900.0)
    e = build_engine(cfg)
    e.run_cycle()
    e.run_cycle()   # establish a clean committed baseline

    sym = "BTC/USD"
    ts = (pd.Timestamp(e.last_bar_ts[sym])
          + pd.Timedelta(minutes=5)).isoformat()
    eid = make_event_id(sym, ts, "1m")

    # plant a pending RISK-REDUCING order (spec 17: held, never dropped)
    e.agents["portfolio"].positions[sym] = {
        "qty": 10.0, "avg": float(e.agents["portfolio"]
                                  .last_price.get(sym, 100.0)),
        "trade_id": "T0001"}
    e.agents["execution"].pending[sym] = {
        "kind": "close", "symbol": sym, "side": "sell", "qty": 10.0,
        "queued_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat()}

    before = _fingerprint(e)
    fill_seq_before = e.agents["execution"].fill_seq
    journal_path = state_path + ".journal"

    # THE INJECTION: structurally valid, final, watermark-new, stale vs
    # the DQ clock (the declared deterministic clock)
    e.config.dq_time_anchor = (pd.Timestamp(e.last_bar_ts[sym])
                               + pd.Timedelta(minutes=30)).isoformat()
    feed = e.agents["data_feed"]
    real_run = feed.run
    df = _bars(ts)

    def frozen(fctx, _df=df, _ts=ts, _real=real_run):
        if fctx.get("symbol") != sym:
            return _real(fctx)
        fctx["bars"] = _df
        m = {"symbol": sym, "timeframe": "1m", "timestamp": _ts,
             "is_final": True,
             "attempt_conflict": feed._attempt_conflict_envelope(
                 _df, "injected")}
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": m}
    feed.run = frozen
    # hold every OTHER symbol on its committed candle; the TARGET symbol
    # goes through the frozen injection above
    def held(fctx, _t=sym, _real=real_run):
        s = fctx.get("symbol")
        if s == _t:
            return frozen(fctx)
        fctx.setdefault("no_new_bar", True)
        fctx["bars"] = pd.DataFrame(
            {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
             "volume": [0.0]},
            index=[pd.Timestamp(feed.last_final_ts.get(s)
                                or "2026-01-01T00:00:00Z")])
        return {"agent": "data_feed", "last_bar_ts": None,
                "status": "success", "bar_meta": {}, "no_new_bar": True}
    feed.run = held

    # NO manual save_state() anywhere after this point
    e.run_cycle()
    after = _fingerprint(e)
    records = _journal_records(journal_path)
    types = [r["type"] for r in records]

    # 1-4: no fill, no fill id, no cash/position/stop change, no ledger growth
    check(1, "no fill from the stale candle",
          after["trades_len"] == before["trades_len"]
          and after["cash"] == before["cash"])
    check(2, "no new fill id",
          e.agents["execution"].fill_seq == fill_seq_before)
    check(3, "no cash/position/stop change",
          after["positions"] == before["positions"]
          and after["cash"] == before["cash"]
          and after["stop_prices"] == before["stop_prices"]
          and e.agents["execution"].pending.get(sym) is not None)
    check(4, "no unjustified ledger growth",
          after["trades_len"] == before["trades_len"])
    check(5, "no last_price / peak_equity move from the refused candle",
          after["last_price"][sym] == before["last_price"][sym]
          and after["peak_equity"] == before["peak_equity"])
    check(6, "guard/watermark/last-final restored exactly",
          after["last_bar_ts"] == before["last_bar_ts"]
          and after["bar_watermarks"] == before["bar_watermarks"]
          and after["last_final_ts"] == before["last_final_ts"])
    check(7, "the event is absent from processed_events",
          eid not in e.processed_events)
    check(8, "the event is present in the quarantine ledger",
          eid in e.rejected_candidates,
          str(e.rejected_candidates.get(eid, {}).get("reason_codes")))
    cp = [r for r in records if r["type"] == "quarantine_checkpoint"]
    check(9, "the immediate-save trigger is visible",
          bool(cp) and "quarantine_ledger_changed" in cp[-1]["reason"],
          f"reason={cp[-1]['reason'] if cp else 'MISSING'}")
    persisted = json.load(open(state_path))
    check(10, "the persistence file holds the record right after "
              "run_cycle()", eid in persisted["rejected_candidates"])

    # 11: RESTART from the same state file - no manual save involved
    counters_before = dict(e.event_counters)
    ledger_before = json.dumps(e.rejected_candidates, sort_keys=True)
    fin_before = after
    e2 = build_engine(cfg)
    ledger_after = json.dumps(e2.rejected_candidates, sort_keys=True)
    _ledger_diff = None
    if ledger_after != ledger_before:
        _lb = json.loads(ledger_before)
        _la = json.loads(ledger_after)
        for _k in set(_lb) | set(_la):
            _rb, _ra = _lb.get(_k, {}), _la.get(_k, {})
            for _f in set(_rb) | set(_ra):
                if _rb.get(_f) != _ra.get(_f):
                    _ledger_diff = f"{_k}.{_f}: {_rb.get(_f)!r} != {_ra.get(_f)!r}"
                    break
            if _ledger_diff:
                break
        _ledger_diff = _ledger_diff or \
            f"keys {sorted(_lb)} vs {sorted(_la)}"
    ok11 = e2.state_restored_ok
    ok11 = ok11 and e2.quarantined_total == e.quarantined_total
    ok11 = ok11 and ledger_after == ledger_before
    counter_diffs = {k: (v, e2.event_counters.get(k))
                     for k, v in counters_before.items()
                     if e2.event_counters.get(k) != v}
    ok11 = ok11 and not counter_diffs
    after_restart = _fingerprint(e2)
    diffs = [k for k in set(fin_before) | set(after_restart)
             if fin_before.get(k) != after_restart.get(k)]
    ok11 = (ok11 and not diffs)
    check(11, "restart restores the ledger, counters and financial state",
          ok11, (f"diffs={diffs}" if diffs
                 else f"counter_diffs={counter_diffs}"
                 if counter_diffs
                 else (_ledger_diff or "ledger mismatch"
                       if ledger_after != ledger_before
                       else "restored_ok=False" if not e2.state_restored_ok
                       else "")))

    # 12-14 on the RESTARTED engine (spec 8.2 step 8: re-present AFTER
    # restart, through the same injection path)
    feed2 = e2.agents["data_feed"]
    real_run2 = feed2.run
    dq_runs_before = e2.agents["data_quality"].runs
    total_before = e2.quarantined_total

    def frozen2(fctx, _df=df, _ts=ts, _real=real_run2, _meta=None):
        if fctx.get("symbol") != sym:
            return _real(fctx)
        fctx["bars"] = _df
        m = {"symbol": sym, "timeframe": "1m", "timestamp": _ts,
             "is_final": True,
             "attempt_conflict": feed2._attempt_conflict_envelope(
                 _df, "injected")}
        if _meta:
            m.update(_meta)
        return {"agent": "data_feed", "last_bar_ts": _ts,
                "status": "success", "bar_meta": m}

    def held2(fctx, _t=sym, _real=real_run2):
        s = fctx.get("symbol")
        if s == _t:
            return frozen2(fctx)
        fctx.setdefault("no_new_bar", True)
        fctx["bars"] = pd.DataFrame(
            {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
             "volume": [0.0]},
            index=[pd.Timestamp(feed2.last_final_ts.get(s)
                                or "2026-01-01T00:00:00Z")])
        return {"agent": "data_feed", "last_bar_ts": None,
                "status": "success", "bar_meta": {}, "no_new_bar": True}

    feed2.run = held2

    # 12: the SAME event re-delivered (no revision) - refused pre-DQ
    e2.run_cycle()
    check(12, "same-event redelivery: no DQ run, no quarantine growth",
          e2.agents["data_quality"].runs == dq_runs_before
          and e2.quarantined_total == total_before
          and e2.last_rejections.get(sym, {}).get("status")
          == "quarantined_duplicate")
    # 13: a revision id is submitted ONCE (revalidation attempt, refused
    # again - the candle is still stale) then re-presented -> refused
    dq_runs_before = e2.agents["data_quality"].runs
    feed2.run = (lambda fctx: frozen2(fctx, _meta={"revision_id":
                                                   "rev-NR-1"})
                 if fctx.get("symbol") == sym else held2(fctx))
    e2.run_cycle()
    feed2.run = (lambda fctx: frozen2(fctx, _meta={"revision_id":
                                                   "rev-NR-1"})
                 if fctx.get("symbol") == sym else held2(fctx))
    e2.run_cycle()
    check(13, "same revision id refused",
          e2.last_rejections.get(sym, {}).get("status")
          == "quarantined_revision_duplicate"
          and e2.rejected_candidates[eid]["revalidation_count"] == 1)
    # 14: a NEW revision id runs the documented revalidation path ONCE
    revs_before = e2.event_counters["quarantine_revisions"]
    feed2.run = (lambda fctx: frozen2(fctx, _meta={"revision_id":
                                                   "rev-NR-2"})
                 if fctx.get("symbol") == sym else held2(fctx))
    e2.run_cycle()
    rec = e2.rejected_candidates[eid]
    check(14, "new revision id: documented revalidation path ONCE",
          e2.event_counters["quarantine_revisions"] == revs_before + 1
          and rec["revalidation_count"] == 2
          and rec["attempt_count"] >= 3
          and rec["last_status"] == "revalidated_refused")

    # 15: the pending risk-reducing order was never dropped
    check(15, "pending risk-reducing order is not silently dropped",
          e2.agents["execution"].pending.get(sym) is not None)
    # 16: every refusal explainable from health
    h = e2.health_status()
    check(16, "refusals explainable from health/audit",
          h["checks"].get("quarantined_events_total", 0) >= 1
          and h["checks"].get("quarantine_last_event_id") == eid
          and bool(h["checks"].get("last_rejections")))

    # 17: a save failure latches durable_commit_pending
    import engine.engine as engine_mod
    real_replace = engine_mod.os.replace

    def boom(src, dst):
        raise OSError("injected save failure")
    e2.config.dq_time_anchor = (pd.Timestamp(ts)
                                + pd.Timedelta(minutes=30)).isoformat()
    feed2.run = frozen2
    engine_mod.os.replace = boom
    try:
        e2.run_cycle()
    except Exception:
        pass
    finally:
        engine_mod.os.replace = real_replace
    check(17, "a save failure latches durable_commit_pending",
          e2.durable_commit_pending is True
          and e2.entries_allowed is False)

    # 18: no mutated source files or backups left behind
    leftovers = [p for p in os.listdir(_repo_root)
                 if p.endswith(".mutation-bak")
                 or p.endswith(".restore-tmp")]
    engine_src = os.path.join(_repo_root, "backend", "engine",
                              "engine.py")
    with open(engine_src, "rb") as f:
        engine_sha = hashlib.sha256(f.read()).hexdigest()
    check(18, "no mutated source files or backups left behind",
          not leftovers and "MUTATED" not in
          open(engine_src).read()[-2000:],
          f"engine.py sha256={engine_sha[:16]}...")

    passed = sum(1 for c in checks if c["result"] == "PASS")
    summary = {
        "scenario": "NR-RC032-Quarantine-Durability-Idempotency",
        "generated_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat(),
        "engine_event_id": eid,
        "result": "PASS" if passed == len(checks) else "FAIL",
        "passed": passed, "total": len(checks),
        "before_fingerprint": before,
        "after_fingerprint": after,
        "engine_sha256": engine_sha,
        "checks": checks}
    return summary


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None)
    ap.add_argument("--md", default=None)
    args = ap.parse_args(argv)
    tmp = tempfile.mkdtemp(prefix="nr-rc032-")
    summary = run(tmp)
    stamp = datetime.datetime.now(datetime.timezone.utc)\
        .strftime("%Y%m%d-%H%M%S")
    out_json = args.json or os.path.join(
        _repo_root, "docs", "evidence", f"NR-RC032-{stamp}.json")
    out_md = args.md or os.path.join(
        _repo_root, "docs", "evidence", f"NR-RC032-{stamp}.md")
    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    with open(out_json, "w") as f:
        json.dump(summary, f, indent=2)
    lines = ["# Negative Smoke - NR-RC032-Quarantine-Durability-"
             "Idempotency", "",
             f"Generated: {summary['generated_at']}",
             f"Result: **{summary['result']}** "
             f"({summary['passed']}/{summary['total']} checks)", "",
             "| # | Check | Result |", "|---|---|---|"]
    for c in summary["checks"]:
        lines.append(f"| {c['n']} | {c['name']} | {c['result']} |")
    lines += ["", "Before/after fingerprints and the full journal are in "
              f"the JSON artifact: {os.path.basename(out_json)}", ""]
    with open(out_md, "w") as f:
        f.write("\n".join(lines))
    print(f"\n{summary['result']}: {summary['passed']}/"
          f"{summary['total']} -> {out_json}")
    return 0 if summary["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
