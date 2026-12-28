#!/usr/bin/env python3
"""v1.5.2 (spec P0-07): reproducible 300-cycle Smoke Run artifact.

Writes docs/experiments/smoke-run-300-cycles-<run_id>.md (+ .json) with:
- run identity (run_id, UTC start/end, commit, tree state, versions, mode);
- the FULL run configuration (symbols, risk limits, costs, fill model,
  simulator seed policy, cycle count);
- input fingerprints (sha256 of the generated frames per symbol);
- results (fill events, ledger records, distinct trades, open/closed,
  gross/net PnL, fees, drawdown, equity, DQ/scheduler incidents);
- AUTOMATIC invariant checks (fill counter == distinct fill ids, no
  fill-id reuse beyond the documented flip-leg sharing, one open record
  per trade id, complete fill provenance, chronological ledger,
  cash+positions == equity, no same-bar fill of a signal).

CLASSIFICATION: Smoke/Operational Test - it proves the CYCLE/ledger/
sequence machinery works and is reproducible. It is NOT a backtest
proof of strategy edge and NOT paper-trading evidence (spec 9.3/14.4).

Usage:  python3 scripts/smoke_run_300.py [cycles]
"""
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

_FILL_ID_RE = re.compile(r"^F(\d{6,})$")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from engine.bus import EventBus  # noqa: E402
from engine.config import EngineConfig, SEMANTICS_VERSION  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402

# v1.5.2 (spec 5.5): the FIXED UTC anchor - two deterministic runs see the
# same simulator timestamps, so results, hashes and event counts must be
# byte-identical (T145). Run with SMOKE_DETERMINISTIC=0 to anchor at wall
# clock (live calendar testing mode, disclosed separately).
SIM_ANCHOR = os.environ.get("SMOKE_ANCHOR", "2026-01-01T00:00:00Z")
DETERMINISTIC = os.environ.get("SMOKE_DETERMINISTIC", "1") == "1"


def _sha(obj) -> str:
    """FIC-08 (spec 10.2, option A): EXACT canonical SHA-256 of a
    DataFrame - full 64 hex, no rounding. Every float is hashed as its
    exact IEEE-754 big-endian bytes (fixed endianness), NaN/+Inf/-Inf
    are TYPED SENTINELS (never numeric stand-ins that could collide with
    a real value), and the canonical form covers column names AND order,
    each column's dtype, and every timestamp as a normalized UTC
    ISO-8601 string - the same frames hash identically across processes
    (T140) and ANY change in one bit, one timestamp or one column
    position changes the hash. This is an exact-data hash, not a
    rounded approximation."""
    df = obj
    parts = ["cols=" + "\x1f".join(map(str, df.columns)),
             "dtypes=" + "\x1f".join(str(t) for t in df.dtypes)]
    idx = pd.Index(df.index)
    parts.append("index_len=" + str(len(idx)))
    if isinstance(idx, pd.DatetimeIndex):
        iso = (pd.DatetimeIndex(idx).tz_localize("UTC") if idx.tz is None
               else idx.tz_convert("UTC")).strftime("%Y-%m-%dT%H:%M:%S%z")
        parts.append("index=" + "\x1f".join(iso))
    else:
        parts.append("index=" + "\x1f".join(map(str, idx)))
    for col in df.columns:
        vals = np.asarray(df[col], dtype=float)
        toks = []
        for v in vals:
            if math.isnan(v):
                toks.append("~nan")
            elif math.isinf(v):
                toks.append("~inf" if v > 0 else "~ninf")
            else:
                # exact IEEE-754 bytes, fixed big-endian - no rounding
                toks.append(struct.pack(">d", float(v)).hex())
        parts.append(str(col) + "=" + "\x1f".join(toks))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _config_fingerprint(cfg) -> str:
    """FIC-08 (spec 10.3): recursive canonical JSON - dicts sorted BY KEY
    at every depth, floats as exact repr, bools/numbers typed. The old
    one-level str(v) collided (1 vs "1") and was nested-dict insertion-
    order dependent."""
    from engine.validation import _canonical_json
    return hashlib.sha256(json.dumps(
        _canonical_json(vars(cfg)), sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def _git(*args):
    try:
        return subprocess.check_output(["git", "-C", ROOT, *args],
                                       text=True).strip()
    except Exception:
        return "(not a git checkout)"


def _git_tree_state():
    """v1.5.2 (spec P0-12/5.5): ONE reliable source - git status --porcelain
    --untracked-files=all - categorised into staged / modified / untracked /
    deleted counts. The work-tree state is captured at RUN START
    (work_tree_before_test) so the artifact this run writes can never be
    mistaken for a source change that was tested."""
    try:
        lines = subprocess.check_output(
            ["git", "-C", ROOT, "status", "--porcelain",
             "--untracked-files=all"], text=True).splitlines()
    except Exception:
        return {"state": "(not a git checkout)"}
    staged = sum(1 for l in lines if l[:1] in ("A", "M", "R", "C")
                 or (l[:1] != "?" and l[:2] not in (" M", " D", "??")))
    modified = sum(1 for l in lines if l[:2] == " M")
    deleted = sum(1 for l in lines if l[:2] in (" D", "D "))
    untracked = sum(1 for l in lines if l.startswith("??"))
    total = len(lines)
    return {"state": "dirty" if total else "clean",
            "staged": staged, "modified": modified, "deleted": deleted,
            "untracked": untracked, "total": total,
            "captured_as": "work_tree_before_test"}


def load_config(cycles: int):
    """The committed config, minus persistence (the smoke run must not
    touch state/state.json - a clean baseline every time, spec 9)."""
    path = os.path.join(ROOT, "config", "config.json")
    raw = json.load(open(path)) if os.path.exists(path) else {}
    raw["persist_path"] = ""          # no state file: clean baseline
    raw["source"] = "simulator"       # offline, deterministic per-symbol seed
    if DETERMINISTIC:
        raw["sim_anchor"] = SIM_ANCHOR      # fixed UTC anchor (T145)
        raw["dq_time_anchor"] = SIM_ANCHOR  # DQ judges freshness against
        # the SAME fixed timeline - disclosed in the artifact's mode field
        # (a fixed market judged by wall clock would read every bar as
        # stale and block every entry, spec 5.5's "separate mode + diff")
    cfg = EngineConfig(**{k: v for k, v in raw.items()
                          if k in set(EngineConfig.__dataclass_fields__)})
    return cfg


def fingerprint_frames(engine):
    out = {}
    feed = engine.agents["data_feed"]
    for sym in engine.config.symbols:
        df = feed.sim.get_bars(sym)
        out[sym] = {
            "bars": int(len(df)),
            "first_ts": str(df.index[0]),
            "last_ts": str(df.index[-1]),
            "sha256": _sha(df),
        }
    return out


def collect_results(engine):
    pf = engine.agents["portfolio"]
    trades = pf.trades
    fill_ids = {}
    for t in trades:
        fill_ids.setdefault(t.get("fill_id"), []).append(t)
    trade_ids = {t.get("trade_id") for t in trades if t.get("trade_id")}
    closed_ids, open_ids = set(), set()
    for t in trades:
        tid = t.get("trade_id")
        if t.get("kind") == "close" and t.get("trade_closed"):
            closed_ids.add(tid)
        elif t.get("kind") == "open":
            open_ids.add(tid)
    fees = round(sum(float(t.get("commission") or 0.0) for t in trades), 2)
    gross = round(sum(float(t.get("realized_pnl") or 0.0) for t in trades), 2)
    eq_curve = [float(p["equity"]) for p in pf.equity_curve]
    equity = eq_curve[-1] if eq_curve else float(pf.equity_value())
    peak = max(eq_curve) if eq_curve else equity
    dd = round((equity / peak - 1.0) * 100.0, 2) if peak else 0.0
    dq_incidents = {s: st.severity for s, st
                    in engine.agents["data_quality"].states.items()
                    if st.severity != "ok"}
    # FIC-09 11.5: distinct_trades is the number of DISTINCT trade ids in
    # the lifecycle ledger; open = distinct - closed (never
    # trade_ids | open_ids, which double-counts). The open POSITION count
    # from the portfolio state is reported beside it as a cross-check.
    open_trades = len(trade_ids - closed_ids)
    open_positions = sum(1 for p in pf.positions.values()
                         if abs(float(p.get("qty") or 0.0)) > 1e-12)
    txn = {
        "status": engine.cycle_transaction_status,
        "attempts_total": engine.cycle_attempts_total,
        "aborts_total": engine.cycle_aborts_total,
        "post_commit_errors_total": engine.post_commit_errors_total,
        # NOTE (FIC-13 13.1.6): the wall-clock-volatile fields
        # (last_transaction_id, last_commit_ts, last_durable_commit_ts)
        # are deliberately NOT part of the comparable results - two
        # identical runs never share run ids or wall-clock stamps, and
        # the spec does not require them to.
    }
    return {
        "fill_events": len(fill_ids),
        "ledger_records": len(trades),
        "distinct_trades": len(trade_ids),
        "closed_trades": len(closed_ids),
        "open_trades": open_trades,
        "open_positions": open_positions,
        "gross_realized_pnl": gross,
        "fees_total": fees,
        "net_result": round(equity - float(engine.config.initial_capital), 2),
        "equity_final": round(equity, 2),
        "equity_from_peak_pct": dd,
        "peak_equity": round(float(pf.peak_equity), 2),
        "dq_non_ok_symbols": dq_incidents,
        # FIC-09 11.5 + FIC-14: the HISTORICAL fault counter is named for
        # what it is (a CONSECUTIVE-exception counter that resets on
        # success); the active fault state travels beside it.
        "scheduler_fault_count_consecutive": engine.scheduler_fault_count,
        "scheduler_fault_active": engine.scheduler_fault_active,
        # FIC-01 3.3.8 + FIC-05: the event classification and transaction
        # facts the run must disclose.
        "event_counters": dict(engine.event_counters),
        "cycle_transaction": txn,
        "positions_open": {s: p["qty"] for s, p in pf.positions.items()
                           if abs(p.get("qty", 0.0)) > 1e-12},
    }


def check_invariants(engine, res):
    """v1.5.2 (spec 5.4): the invariants are INDEPENDENT RECOMPUTATIONS,
    never tautologies - each check compares two separately computed
    quantities, and its failure message names the symbol, the ids and
    the expected vs actual values."""
    pf = engine.agents["portfolio"]
    ex = engine.agents["execution"]
    trades = pf.trades
    checks = []

    def add(name, ok, detail=""):
        checks.append({"invariant": name, "ok": bool(ok), "detail": detail})

    fill_map = {}
    for t in trades:
        fill_map.setdefault(t.get("fill_id"), []).append(t)
    # 1 (5.4-1): the counter matches the HIGHEST actual fill id, never
    # regresses below the ledger, and equals the distinct-id count.
    max_fill_no = max((int(m.group(1)) for t in trades
                       for m in [_FILL_ID_RE.match(str(t.get("fill_id")))] if m),
                      default=0)
    add("fill_seq == max ledger fill id == distinct fill events",
        ex.fill_seq == max_fill_no == len(fill_map),
        f"fill_seq={ex.fill_seq}, max_id={max_fill_no}, events={len(fill_map)}")
    # 2 (5.4-2/3): flip-leg sharing is the ONLY sanctioned multi-record
    # case - same fill id => same event_id, symbol, side-direction time;
    # different event/symbol/time under one id is a reuse defect.
    bad_share, bad_reuse = [], []
    for fid, recs in fill_map.items():
        events = {r.get("event_id") for r in recs}
        symbols = {r.get("symbol") for r in recs}
        times = {str(r.get("time")) for r in recs}
        if len(events) > 1 or len(symbols) > 1:
            bad_reuse.append({"fill_id": fid, "events": sorted(map(str, events)),
                              "symbols": sorted(symbols)})
        elif len(times) > 1:
            bad_share.append({"fill_id": fid, "times": sorted(times)})
    add("fill_id never reused across symbols/events", not bad_reuse,
        json.dumps(bad_reuse[:3], default=str))
    add("flip-leg records of one fill_id share one timestamp", not bad_share,
        json.dumps(bad_share[:3], default=str))
    # 3 (5.4-5): lifecycle legality - exactly one OPEN record per trade
    # id, it comes first, and no close without a prior open.
    seen_open, bad_open, bad_close = set(), [], []
    for i, t in enumerate(trades):
        tid = t.get("trade_id")
        if tid is None:
            continue
        if t.get("kind") == "open":
            if tid in seen_open:
                bad_open.append({"i": i, "trade_id": tid})
            seen_open.add(tid)
        elif t.get("kind") == "close" and tid not in seen_open:
            bad_close.append({"i": i, "trade_id": tid})
    add("exactly one open record per trade id", not bad_open,
        json.dumps(bad_open[:3], default=str))
    add("no close record without a prior open of the same trade id",
        not bad_close, json.dumps(bad_close[:3], default=str))
    # 4 (5.4-6): COMPLETE provenance on every ledger record. A
    # next_open fill must trace signal -> order -> event; an intrabar
    # STOP is a protection execution of an EXISTING position - it has
    # no signal order by contract (spec 5.3: a different cause that
    # must never be mixed with a new-signal fill) - it still carries
    # the event it was evaluated on, its kind and its price evidence.
    incomplete = []
    for i, t in enumerate(trades):
        required = ["fill_id", "event_id", "fill_bar_ts", "fill_kind",
                    "fill_evidence"]
        if t.get("fill_kind") == "next_open":
            required += ["order_id", "signal_ts"]
        missing = [k for k in required if t.get(k) in (None, "")]
        if missing:
            incomplete.append({"i": i, "fill_kind": t.get("fill_kind"),
                               "missing": missing,
                               "fill_id": t.get("fill_id")})
    add("every ledger record carries the full provenance chain "
        "(next_open: signal+order; stop: event+kind+evidence)",
        not incomplete, json.dumps(incomplete[:3], default=str))
    # 5 (5.4-7): CAUSALITY - a next_open fill happens strictly AFTER its
    # signal bar and never ON it; forced liquidations are labelled.
    bad_causal, bad_kind = [], []
    for i, t in enumerate(trades):
        kind = t.get("fill_kind")
        if kind not in ("next_open", "intrabar_stop", "forced_liquidation"):
            bad_kind.append({"i": i, "fill_kind": kind, "fill_id": t.get("fill_id")})
        elif kind == "next_open":
            if pd.Timestamp(t["fill_bar_ts"]) <= pd.Timestamp(t["signal_ts"]):
                bad_causal.append({"i": i, "fill_id": t.get("fill_id"),
                                   "signal_ts": t.get("signal_ts"),
                                   "fill_bar_ts": t.get("fill_bar_ts")})
    add("next_open fills occur strictly after their signal bar", not bad_causal,
        json.dumps(bad_causal[:3], default=str))
    add("every fill declares a legitimate fill_kind", not bad_kind,
        json.dumps(bad_kind[:3], default=str))
    # 6 (FIC-07, spec 9.2): per-(symbol,timeframe) event chronology in
    # ARRIVAL/COMMIT ORDER - the ledger is an insertion-ordered dict, so
    # its iteration order IS the order the engine committed events in.
    # The old check SORTED the timestamps first, which erased the arrival
    # order and could never expose a regression. Unparseable ids, a
    # missing timeframe and duplicate timestamps now FAIL the invariant
    # instead of being skipped.
    from engine.validation import parse_event_id
    ev_streams = {}
    bad_ids = []
    for eid in engine.processed_events:
        try:
            _, sym, tf, ts = parse_event_id(eid)
        except ValueError as exc:
            bad_ids.append({"event_id": str(eid)[:60],
                            "why": str(exc)[:80]})
            continue
        ev_streams.setdefault((sym, tf), []).append(ts)
    bad_chrono = {}
    for (sym, tf), ts_list in ev_streams.items():
        for prev, cur in zip(ts_list, ts_list[1:]):
            if cur < prev:
                bad_chrono[f"{sym}|{tf}"] = {
                    "expected >=": prev, "got": cur}
    dup_ts = {f"{sym}|{tf}": len(ts) - len(set(ts))
              for (sym, tf), ts in ev_streams.items()
              if len(ts) != len(set(ts))}
    add("per-symbol committed events are chronologically monotonic "
        "in ARRIVAL order (no sorting, unparseable ids fail)",
        not bad_ids and not bad_chrono and not dup_ts,
        json.dumps({"unparseable": bad_ids[:2], "regressions": bad_chrono,
                    "duplicate_ts": dup_ts}, default=str)[:160])
    # 7 (FIC-09 11.3): FEE RECONCILIATION - recompute each leg's
    # commission from the ledger's OWN computational inputs
    # (fill_price * leg_qty * commission_bps actually applied) and
    # compare with the recorded commission. A mutated commission or a
    # mutated bps field fails here.
    bad_fee = []
    for fid, recs in fill_map.items():
        if any(float(t.get("commission") or 0.0) < 0 for t in recs):
            bad_fee.append({"fill_id": fid, "why": "negative leg commission"})
            continue
        r = recs[0]
        cbps = float(r.get("commission_bps") or 0.0) or \
            engine.config.cost_for(r["symbol"])[0]
        expected = sum(float(t.get("price") or 0.0)
                       * float(t.get("qty") or 0.0) * cbps / 1e4
                       for t in recs)
        got = sum(float(t.get("commission") or 0.0) for t in recs)
        if abs(expected - got) > 1e-3:
            bad_fee.append({"fill_id": fid, "expected": round(expected, 6),
                            "got": round(got, 6),
                            "commission_bps": cbps})
    add("ledger commissions reconcile to the fill events (recomputed)",
        not bad_fee, json.dumps(bad_fee[:3], default=str))
    # 8 (FIC-09 11.3): SLIPPAGE RECOMPUTATION - the recorded fill price
    # must equal ref_price +/- the applied slippage bps (the stop
    # multiplier included), computed from the fill's OWN inputs. The old
    # check only verified the evidence STRING was in an allowed list - a
    # mutated fill price passed it silently.
    slip_bad = []
    for t in trades:
        if t.get("fill_kind") == "forced_liquidation":
            continue
        ref = t.get("ref_price")
        sbps = t.get("slippage_bps")
        if ref in (None, "") or sbps in (None, ""):
            slip_bad.append({"fill_id": t.get("fill_id"),
                             "why": "missing price-model inputs"})
            continue
        sign = 1.0 if t.get("side") == "buy" else -1.0
        # v1.6-dev2 (P0-04): the fill price model crosses the ASSUMED
        # half-spread (spread_bps/2) plus slippage; older records without
        # the field default to 0 and still recompute exactly.
        expected_price = float(ref) + sign * (
            float(sbps) + float(t.get("spread_bps") or 0.0) / 2.0) \
            / 1e4 * float(ref)
        got_price = float(t.get("price") or 0.0)
        # tolerance: the LEDGER rounds every fill price to 6 decimals
        # (portfolio contract) - |round(x,6) - x| <= 5e-7 - so the
        # recomputation tolerance is 1e-6 ABSOLUTE (rounding + float
        # noise), tight enough that any planted price mutation >= 1e-5
        # fails and loose enough for the declared 6-decimal storage.
        # The earlier per-price relative tolerance (ref*1e-8) was tighter
        # than the storage rounding for sub-10 prices (EUR/USD ~1.08) and
        # false-failed on clean data (found by the first 300-cycle run).
        if abs(expected_price - got_price) > 1e-6:
            slip_bad.append({"fill_id": t.get("fill_id"),
                             "ref_price": ref, "slippage_bps": sbps,
                             "expected": round(expected_price, 6),
                             "got": round(got_price, 6)})
    add("fill price recomputes from ref_price +/- the applied slippage bps",
        not slip_bad, json.dumps(slip_bad[:3], default=str))
    # 9 (5.4-11): equity identity - cash + position value == equity at
    # the last marks (recomputed from the raw position table).
    last_prices = pf.last_price
    pos_value = sum(float(p["qty"]) * float(last_prices.get(s, p["avg"]))
                    for s, p in pf.positions.items())
    equity = float(pf.equity_value())
    add("cash + positions == equity (at last marks)",
        abs(float(pf.cash) + pos_value - equity) < 1e-6,
        f"cash={pf.cash}, pos={pos_value}, eq={equity}")
    # 10 (5.4-12): PnL accounting - equity == initial + realized - fees
    # + unrealized (all four recomputed independently from the ledger).
    gross = sum(float(t.get("realized_pnl") or 0.0) for t in trades)
    fees = sum(float(t.get("commission") or 0.0) for t in trades)
    unreal = sum(float(p["qty"]) * (float(last_prices.get(s, p["avg"]))
                                    - float(p["avg"]))
                 for s, p in pf.positions.items())
    expected_eq = float(engine.config.initial_capital) + gross - fees + unreal
    add("equity == initial + realized - fees + unrealized (recomputed)",
        abs(expected_eq - equity) < 0.02,
        f"expected={round(expected_eq, 4)}, actual={round(equity, 4)}, "
        f"gross={round(gross, 2)}, fees={round(fees, 2)}, "
        f"unreal={round(unreal, 2)}")
    # 11 (5.4-13): DQ/scheduler incidents in the results match the live
    # engine state (recomputed from the states, not copied).
    recomputed_incidents = {s: st.severity for s, st
                            in engine.agents["data_quality"].states.items()
                            if st.severity != "ok"}
    add("reported DQ incidents match the engine's actual DQ states",
        res["dq_non_ok_symbols"] == recomputed_incidents,
        f"reported={res['dq_non_ok_symbols']}, "
        f"actual={recomputed_incidents}")
    # 12 (5.4-14): no fill on a candle whose event was not committed -
    # every operational fill's event_id is in the engine's idempotency
    # ledger (forced liquidations are end-of-test, exempt).
    uncommitted = [t.get("fill_id") for t in trades
                   if t.get("fill_kind") == "next_open"
                   and t.get("event_id") not in engine.processed_events]
    add("every next_open fill traces to a committed market event",
        not uncommitted, f"uncommitted fills: {uncommitted[:5]}")
    return checks


def main():
    cycles = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    run_id = datetime.now(timezone.utc).strftime("SR-%Y%m%d-%H%M%S")
    t0 = datetime.now(timezone.utc)
    cfg = load_config(cycles)
    engine = build_engine(cfg)
    engine.journal = lambda *a, **k: None   # no state file -> no journal path
    data_fp = fingerprint_frames(engine)
    for _ in range(cycles):
        engine.run_cycle()
    t1 = datetime.now(timezone.utc)
    res = collect_results(engine)
    inv = check_invariants(engine, res)
    all_ok = all(c["ok"] for c in inv)
    tree = _git_tree_state()

    doc = {
        "run_id": run_id,
        "classification": "Smoke/Operational Test - NOT a backtest proof of "
                          "edge, NOT paper-trading evidence (spec 9.3/14.4)",
        "identity": {
            "started_utc": t0.isoformat(), "finished_utc": t1.isoformat(),
            "duration_sec": round((t1 - t0).total_seconds(), 1),
            "commit": _git("rev-parse", "HEAD"),
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "work_tree_before_test": tree,
            "python": sys.version.split()[0],
            "pandas": pd.__version__,
            "numpy": np.__version__,
            "semantics_version": SEMANTICS_VERSION,
            "config_fingerprint": _config_fingerprint(cfg),
            "deterministic_mode": bool(DETERMINISTIC),
            "mode": ("simulator (offline; per-symbol crc32 seed; FIXED UTC "
                     f"anchor {SIM_ANCHOR} for BOTH the market timeline and "
                     "the DQ freshness clock - fully deterministic, two runs "
                     "are byte-identical)" if DETERMINISTIC else
                     "simulator (offline; timestamps anchored at wall-clock "
                     "minute - the run-to-run difference, disclosed)"),
        },
        "settings": {
            "cycles": cycles,
            "symbols": cfg.symbols,
            "symbol_class": cfg.symbol_class,
            "bar_minutes": cfg.bar_minutes,
            "initial_capital": cfg.initial_capital,
            "class_costs": cfg.class_costs,
            "cost_multiplier": cfg.cost_multiplier,
            "stop_slippage_mult": cfg.stop_slippage_mult,
            "risk_limits": {
                "max_position_pct": cfg.max_position_pct,
                "risk_per_trade": cfg.risk_per_trade,
                "gross_exposure_cap": cfg.gross_exposure_cap,
                "max_drawdown_pct": cfg.max_drawdown_pct,
                "min_families_agree": cfg.min_families_agree,
            },
            "fill_model": "next-NEW-candle open + slippage; conservative "
                          "same-bar stop (stop level / gap-through open); "
                          "future-signal fills refused (v1.5.2)",
            "slippage_note": "slippage is embedded in fill prices "
                             "(fill = price +/- slippage_bps +/- spread_bps/2); it is not "
                             "separately accounted in the ledger",
        },
        "input_fingerprints": data_fp,
        "results": res,
        "invariants": inv,
        "invariants_all_ok": all_ok,
    }

    # v1.5.2: SMOKE_OUT_DIR lets the runner write the artifacts OUTSIDE
    # the repository (e.g. /tmp) so a clean-tree evidence pair is not
    # dirtied by the previous run's own files; default stays in-repo.
    exp_dir = os.environ.get("SMOKE_OUT_DIR",
                             os.path.join(ROOT, "docs", "experiments"))
    os.makedirs(exp_dir, exist_ok=True)
    json_path = os.path.join(exp_dir, f"{run_id}.json")
    with open(json_path, "w") as f:
        json.dump(doc, f, indent=2, default=str)

    md = [f"# Smoke Run - {cycles} cycles ({run_id})",
          "",
          f"**Classification:** {doc['classification']}",
          "",
          "## Identity",
          f"- run_id: `{run_id}`",
          f"- window: {t0.isoformat()} -> {t1.isoformat()} "
          f"({doc['identity']['duration_sec']}s)",
          f"- commit: `{doc['identity']['commit']}` "
          f"(branch {doc['identity']['branch']}, "
          f"work_tree_before_test {tree['state']} "
          f"[staged={tree.get('staged')} modified={tree.get('modified')} "
          f"deleted={tree.get('deleted')} untracked={tree.get('untracked')}])",
          f"- python {doc['identity']['python']} / pandas {doc['identity']['pandas']} "
          f"/ semantics {doc['identity']['semantics_version']}",
          f"- mode: {doc['identity']['mode']}",
          "",
          "## Settings",
          f"- symbols: {cfg.symbols} ({cfg.symbol_class})",
          f"- {cycles} cycles @ {cfg.bar_minutes}-min bars; "
          f"capital {cfg.initial_capital}",
          f"- costs: {cfg.class_costs}",
          f"- risk: {doc['settings']['risk_limits']}",
          f"- fill model: {doc['settings']['fill_model']}",
          f"- {doc['settings']['slippage_note']}",
          "",
          "## Input fingerprints",
          "| symbol | bars | first_ts | last_ts | sha256 |",
          "| --- | --- | --- | --- | --- |"]
    for s, fp in data_fp.items():
        md.append(f"| {s} | {fp['bars']} | {fp['first_ts']} | {fp['last_ts']} "
                  f"| {fp['sha256']} |")
    md += ["", "## Results", "| metric | value |", "| --- | --- |"]
    for k, v in res.items():
        md.append(f"| {k} | {v} |")
    md += ["", "## Invariants (machine-checked)",
           "| invariant | ok | detail |", "| --- | --- | --- |"]
    for c in inv:
        md.append(f"| {c['invariant']} | {'PASS' if c['ok'] else 'FAIL'} "
                  f"| {c['detail'][:80]} |")
    md += ["", f"**All invariants passed: {all_ok}**", ""]
    md_path = os.path.join(exp_dir, f"{run_id}.md")
    with open(md_path, "w") as f:
        f.write("\n".join(md))

    print(f"smoke run {run_id}: cycles={cycles} fill_events={res['fill_events']} "
          f"net={res['net_result']} invariants_ok={all_ok}")
    print(f"artifact: {md_path}")
    print(f"json_artifact: {json_path}")
    return 0 if all_ok else 3


if __name__ == "__main__":
    sys.exit(main())
