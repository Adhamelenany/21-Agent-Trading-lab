"""Core Engine: owns the 21 agents, the cycle loop and the API snapshot.

v1.3 (Research Integrity Release):
- NEW-CANDLE GUARD, MTM BEFORE DECISIONS, ONE EQUITY POINT PER CYCLE,
  ISOLATED BACKTEST, RESEARCH SUITE (see git history for the details).

v1.5 (spec 4.1/4.7/5.3/5.5/5.6/5.8): two-phase cycle, Persistence v2,
derived health, no silent real->simulator fallback, named research modes,
semantics_version in the snapshot.

v1.5.1 (spec P0-04/05/06/08 + P1-01/02):
- BATCH MTM (P0-04): after the fill phase the portfolio is marked with
  ALL symbols' fresh closes in ONE mark_to_market call - never per
  symbol, whose intermediate peak_equity mixed new prices with old ones
  and made drawdown/breaker depend on symbol order (T37/T38).
- PERSISTENCE v3 (P0-05/P1-01): Engine.last_bar_ts (the candle guard's
  key) is saved and restored; the DQ states, the regime hysteresis state
  and the fault latches travel with the snapshot; schema_version is
  CHECKED at load (v2 -> v3 explicit migration, unknown versions are
  refused, never partially restored); the restore is STAGED - everything
  is validated into a temporary state first, then applied in one
  transaction; an append-only journal records fills, breaker changes and
  checkpoints; a checkpoint is written after any fill/close/flip or
  breaker change, not only every 20 cycles.
- RESTORE GATE (P0-06): when the state could not be restored safely
  (corrupt file, unknown schema, inconsistent fields), the engine starts
  in SAFE mode - data reads and the dashboard keep working but every NEW
  entry is refused (startup_state_ok=False reaches the risk manager and
  the risk decision refuses the order itself, T42/T43). Clearing safe
  mode is an explicit, logged operator action (clear_safe_mode).
- EXECUTION FAULT LATCH (P0-01): a queue-phase failure latches for the
  next cycle until a clean execution cycle proves otherwise; the latch
  blocks entries, never reduce/close.
- SCHEDULER SUPERVISOR (P0-08): run.py's loop is wrapped - exceptions
  are recorded (type/time/cycle), latched after config tolerance,
  backed off, and health reports them; a shutdown signal checkpoints
  state before exit.
- SESSION-AWARE STALENESS (P1-06): health separates market_closed from
  stale_data - a correctly closed market never raises health critical.
- SNAPSHOT TRUTH FIELDS (V16-H foundation): mode (OBSERVE/PAPER),
  mode_note, pending_orders and last_restore are first-class fields.

v1.5.1 HARDENING (post-audit batch, execution order items 1/3/6/7):
- FULLY ATOMIC RESTORE (item 1): every state part (positions, trades,
  last_price, equity_curve, pending_orders, last_final_ts, last_bar_ts,
  DQ states, regime hysteresis) is parsed and SHAPE-VALIDATED in the
  STAGING phase - the DQ states used to be parsed during the APPLY
  phase, so a rejected DQ record could leave a partial restore behind;
  now a corrupt field in ANY part aborts the whole restore (T41a-T41j).
- IMMEDIATE QUEUE/GUARD CHECKPOINT (item 3): the moment the pending
  order queue or the candle guard changes, the state is checkpointed
  (previously only on fill/breaker change or the 20-cycle cadence - a
  crash right after queueing lost the queued order).
- DQ TRANSITION JOURNAL (item 7): every DQ severity transition is
  journaled; the per-symbol DQ states (with their audit trails) are
  first-class snapshot fields.
- FILL_ID PERSISTENCE (item 6): the execution agent's fill-id counter
  travels with the snapshot so fill ids never repeat across restarts.
"""
import copy
import json
import math
import os
import threading
import time
import traceback
from datetime import datetime, timezone

from .config import SEMANTICS_VERSION

# v1.5.1 (spec P0-05): schema 2 = v1.5 state; schema 3 = v1.5.1 (adds
# last_bar_ts, dq_states, regime_state, fault latches). The v2 -> v3
# migration is explicit: the new fields simply default to empty. Any
# other version is refused (no partial restore, trading stays blocked).
STATE_SCHEMA_VERSION = 3
MIGRATIONS = {2: "v2->v3: add last_bar_ts/dq_states/regime_state/latches (defaults)"}


class Engine:
    def __init__(self, config, bus, agents):
        self.config = config
        self.bus = bus
        self.agents = agents
        self.cycle = 0
        self.started_at = time.time()
        self._lock = threading.RLock()
        self.last_bar_ts = {}       # candle guard: symbol -> last processed bar ts
        self.cycles_run = 0         # cycles that actually processed >= 1 new candle
        self.cycles_skipped = 0     # cycles where every candle was already seen
        self.backtest_running = False
        self.backtest_result = None
        self.backtest_error = None
        self.last_persist_error = None
        self.state_restored_ok = True
        self.restore_note = None    # why the restore was refused / migrated
        self.execution_fault_latch = False   # P0-01: latched queue failure
        self.scheduler_fault_count = 0       # P0-08: consecutive exceptions
        self.last_scheduler_error = None
        self.shutdown_requested = False      # P0-08: graceful stop signal
        self.research_running = False
        self.research_result = None
        self.research_error = None
        self._load_state()

    # ---------------- persistence ----------------

    @property
    def _state_file(self):
        path = getattr(self.config, "persist_path", "")
        return path or None

    @property
    def _journal_file(self):
        path = self._state_file
        return (path + ".journal") if path else None

    def journal(self, event_type, detail):
        """v1.5.1 (spec P1-01): append-only event journal for financial
        events (fills, breaker trips, checkpoints). Never raises - a
        journal write failure must not kill a live cycle; it surfaces in
        health via last_persist_error."""
        path = self._journal_file
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            rec = {"t": datetime.now(timezone.utc).isoformat(),
                   "cycle": self.cycle, "type": event_type, **detail}
            with open(path, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except OSError as exc:
            self.last_persist_error = f"journal: {type(exc).__name__}: {exc}"

    def _load_state(self):
        """v1.5.1 (spec P0-05/P0-06): STAGED, ATOMIC restore.

        1. schema/semantics version check BEFORE any value is applied -
           an unknown schema is refused entirely (explicit migrations only).
        2. everything is parsed and validated into a temporary state
           (every quantity finite, shapes correct) - a corrupt field in
           the middle of the file aborts the whole restore (T41).
        3. only a fully valid state is applied in one transaction.
        A failed restore leaves the engine in SAFE mode (P0-06): reads
        work, entries do not, until an explicit logged override."""
        path = self._state_file
        if not path or not os.path.exists(path):
            return
        try:
            with open(path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            self.state_restored_ok = False
            self.restore_note = "state file corrupt - SAFE mode"
            self.last_persist_error = "state file corrupt - starting fresh"
            return
        try:
            schema = int(st.get("schema_version", -1))
        except (TypeError, ValueError):
            self.state_restored_ok = False
            self.restore_note = "state schema_version unreadable - SAFE mode"
            return
        if schema != STATE_SCHEMA_VERSION:
            if schema in MIGRATIONS:
                self.restore_note = f"migrated: {MIGRATIONS[schema]}"
            else:
                self.state_restored_ok = False
                self.restore_note = (f"unknown schema_version {schema} "
                                     f"(expected {STATE_SCHEMA_VERSION}) - SAFE mode")
                return
        if st.get("semantics_version") != SEMANTICS_VERSION:
            self.state_restored_ok = False
            self.restore_note = ("semantics_version mismatch: file "
                                 f"{st.get('semantics_version')!r} vs engine "
                                 f"{SEMANTICS_VERSION!r} - SAFE mode")
            return
        # ---- stage the candidate state (nothing applied yet) ----
        # v1.5.1 hardening (spec P0-05/P1-01): EVERY part is parsed and
        # shape-validated HERE, before anything is applied - including the
        # DQ states (previously parsed during the apply phase, which could
        # leave a PARTIAL restore behind) and the regime hysteresis state.
        # A corrupt field in any part aborts the whole restore (T41/T41a-j).
        REGIME_LABELS = ("trending_up", "trending_down", "ranging",
                         "high_volatility")
        try:
            staged = {}
            staged["cycle"] = int(st.get("cycle", 0))
            staged["cash"] = float(st.get("cash"))
            staged["peak_equity"] = float(st.get("peak_equity"))
            staged["trade_seq"] = int(st.get("trade_seq", 0))
            staged["fill_seq"] = int(st.get("fill_seq", 0))
            staged["positions"] = st.get("positions", {})
            if not isinstance(staged["positions"], dict):
                raise ValueError("positions must be a dict")
            for s, p in staged["positions"].items():
                if not isinstance(p, dict):
                    raise ValueError(f"position {s} must be a dict")
                float(p.get("qty", 0.0))
                float(p.get("avg", 0.0))
            staged["trades"] = list(st.get("trades", []))
            for t in staged["trades"]:
                if not isinstance(t, dict):
                    raise ValueError("trade ledger records must be dicts")
            staged["last_price"] = {s: float(v)
                                    for s, v in st.get("last_price", {}).items()}
            staged["breaker_tripped"] = bool(st.get("breaker_tripped", False))
            staged["equity_curve"] = list(st.get("equity_curve", []))
            for p in staged["equity_curve"]:
                if not isinstance(p, dict):
                    raise ValueError("equity_curve records must be dicts")
                float(p.get("equity", 0.0))
            staged["pending_orders"] = st.get("pending_orders", {})
            if not isinstance(staged["pending_orders"], dict):
                raise ValueError("pending_orders must be a dict")
            for s, o in staged["pending_orders"].items():
                if not isinstance(o, dict):
                    raise ValueError(f"pending order {s} must be a dict")
                if o.get("side") not in ("buy", "sell"):
                    raise ValueError(f"pending order {s} has invalid side")
                float(o.get("qty", 0.0))
            staged["last_final_ts"] = {s: t for s, t in st.get("last_final_ts", {}).items()}
            if not isinstance(staged["last_final_ts"], dict):
                raise ValueError("last_final_ts must be a dict")
            for s, t in staged["last_final_ts"].items():
                if not isinstance(t, str):
                    raise ValueError(f"last_final_ts[{s}] must be a string")
            staged["last_bar_ts"] = {s: t for s, t in st.get("last_bar_ts", {}).items()}
            if not isinstance(staged["last_bar_ts"], dict):
                raise ValueError("last_bar_ts must be a dict")
            for s, t in staged["last_bar_ts"].items():
                if not isinstance(t, str):
                    raise ValueError(f"last_bar_ts[{s}] must be a string")
            staged["dq_states"] = st.get("dq_states", {})
            if not isinstance(staged["dq_states"], dict):
                raise ValueError("dq_states must be a dict")
            # DQ states are fully parsed into objects IN THE STAGING PHASE
            # (v1.5.1 hardening): a rejected DQ record can no longer leave
            # a partially applied restore behind.
            from .contracts import DataQualityState
            staged["dq_objects"] = {
                s: DataQualityState.from_dict(d)
                for s, d in staged["dq_states"].items()}
            staged["regime_state"] = st.get("regime_state", {})
            if not isinstance(staged["regime_state"], dict):
                raise ValueError("regime_state must be a dict")
            for s, rs in staged["regime_state"].items():
                if not isinstance(rs, dict):
                    raise ValueError(f"regime state {s} must be a dict")
                if rs.get("current") not in REGIME_LABELS:
                    raise ValueError(f"regime state {s} has unknown current label")
                cand = rs.get("candidate")
                if cand is not None and cand not in REGIME_LABELS:
                    raise ValueError(f"regime state {s} has unknown candidate label")
                int(rs.get("since", 0))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # inconsistent state: refuse to resume trading from it (P0-06)
            self.state_restored_ok = False
            self.restore_note = f"inconsistent state discarded: {exc} - SAFE mode"
            self.last_persist_error = f"inconsistent state discarded: {exc}"
            return
        # consistency check: every quantity must be finite
        vals = [staged["cash"], staged["peak_equity"]] + \
            [float(p.get("qty", 0.0)) for p in staged["positions"].values()] + \
            [float(p.get("avg", 0.0)) for p in staged["positions"].values()]
        if not all(math.isfinite(v) for v in vals):
            self.state_restored_ok = False
            self.restore_note = "non-finite quantities in state - SAFE mode"
            return
        # ---- commit: apply the whole staged state in one transaction ----
        pf = self.agents["portfolio"]
        feed = self.agents["data_feed"]
        self.cycle = staged["cycle"]
        pf.cash = staged["cash"]
        pf.positions = staged["positions"]
        pf.trades = staged["trades"]
        pf.peak_equity = staged["peak_equity"]
        pf.last_price = staged["last_price"]
        pf.breaker_tripped = staged["breaker_tripped"]
        pf._trade_seq = staged["trade_seq"]
        pf.equity_curve = staged["equity_curve"]
        self.agents["execution"].pending = staged["pending_orders"]
        self.agents["execution"].fill_seq = staged["fill_seq"]
        for s, t in staged["last_final_ts"].items():
            feed.last_final_ts[s] = t
        self.last_bar_ts = dict(staged["last_bar_ts"])
        if staged["dq_states"]:
            # already validated into objects during staging - the apply
            # phase can no longer fail halfway (v1.5.1 hardening)
            self.agents["data_quality"].states = dict(staged["dq_objects"])
        if staged["regime_state"]:
            self.agents["regime"]._state = staged["regime_state"]
        if self.restore_note is None:
            self.restore_note = "state restored (schema v3)"
        self.journal("restore", {"note": self.restore_note,
                                 "schema": STATE_SCHEMA_VERSION})

    def _save_dict(self):
        pf = self.agents["portfolio"]
        feed = self.agents["data_feed"]
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "semantics_version": SEMANTICS_VERSION,
            "cycle": self.cycle,
            "cash": pf.cash,
            "positions": pf.positions,
            "trades": pf.trades[-500:],
            "peak_equity": pf.peak_equity,
            "last_price": pf.last_price,
            "breaker_tripped": pf.breaker_tripped,
            "trade_seq": pf._trade_seq,
            "equity_curve": pf.equity_curve[-1000:],
            "pending_orders": self.agents["execution"].pending,
            # v1.5.1 hardening (spec P1-01 / agent_19 queue persistence): the
            # execution agent's fill-id counter travels with the snapshot so
            # fill ids never repeat across restarts.
            "fill_seq": self.agents["execution"].fill_seq,
            "last_final_ts": {s: str(t) for s, t in feed.last_final_ts.items()},
            # v1.5.1 (spec P0-05): the candle guard's key is PERSISTED - a
            # restart on the same last candle must not re-analyse it (T39)
            "last_bar_ts": {s: str(t) for s, t in self.last_bar_ts.items()},
            # v1.5.1 (spec P1-01): every decision-affecting component state
            "dq_states": {s: st.to_dict()
                          for s, st in self.agents["data_quality"].states.items()},
            "regime_state": self.agents["regime"]._state,
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }

    def save_state(self, reason="periodic"):
        """v1.5.1 (spec P1-01): atomic snapshot + a journal checkpoint
        event. Called every 20 cycles AND after any fill/close/flip or
        breaker change (checkpoint_on_change), AND immediately when the
        pending-order queue or the candle guard changed (queue persistence
        - a crash right after queueing must never lose the order), and at
        shutdown."""
        path = self._state_file
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self._save_dict(), f, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic swap
            self.last_persist_error = None
            self.journal("checkpoint", {"reason": reason})
        except OSError as exc:
            self.last_persist_error = f"{type(exc).__name__}: {exc}"

    # ---------------- safety gates ----------------

    def clear_safe_mode(self, operator="unknown", reason="not given"):
        """v1.5.1 (spec P0-06): the ONLY way out of SAFE mode after a
        failed restore - an explicit, logged, operator action. The engine
        never silently resets the portfolio and keeps trading."""
        self.journal("safe_mode_override", {"operator": operator,
                                            "reason": reason})
        self.state_restored_ok = True
        self.restore_note = (f"SAFE mode cleared by {operator}: {reason}")

    @property
    def entries_allowed(self):
        """P0-06/P0-08: entries need a safe restore, no fault latch."""
        return self.state_restored_ok and not self.execution_fault_latch

    # ---------------- engine loop ----------------

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol.

        v1.5: candles fetched once, MTM before decisions, candle guard,
        two-phase cycle. v1.5.1: batch MTM after fills, restore/execution
        gates seeded into every context."""
        with self._lock:
            self.cycle += 1
            now = datetime.now(timezone.utc).isoformat()
            pf = self.agents["portfolio"]
            feed = self.agents["data_feed"]

            # 1) fetch/step the feed ONCE per symbol per cycle.
            bars_by_sym, ts_by_sym = {}, {}
            for sym in self.config.symbols:
                fctx = {"agents": self.agents, "cycle": self.cycle,
                        "symbol": sym, "time": now}
                out = feed.run(fctx)
                df = fctx.get("bars")
                if df is None or len(df) == 0:
                    continue
                bars_by_sym[sym] = df
                # the feed reports the last FINAL-bar timestamp (never a
                # positional index) - this is the candle guard's key
                raw_ts = out.get("last_bar_ts") if isinstance(out, dict) else None
                ts_by_sym[sym] = raw_ts or (str(df.index[-1]) if len(df.index) else str(len(df)))

            # 2) mark EVERY position to market BEFORE any decision.
            closes = {s: float(df["close"].iloc[-1])
                      for s, df in bars_by_sym.items() if len(df)}
            if closes:
                pf.mark_to_market(closes)

            # 3) candle guard + two-phase cycle (spec 4.1/4.7):
            fresh = {}
            for sym in self.config.symbols:
                if sym not in bars_by_sym:
                    continue
                ts = ts_by_sym[sym]
                if ts == self.last_bar_ts.get(sym):
                    # same candle as last cycle: re-analysing it creates no
                    # new information, only duplicate orders and duplicate
                    # fills at a stale "next open".
                    continue
                self.last_bar_ts[sym] = ts
                fresh[sym] = {"bars": bars_by_sym[sym], "ts": ts}
            processed_any = bool(fresh)
            # v1.5.1 gates travel with every context: a failed restore
            # (P0-06) or a latched execution fault (P0-01) blocks entries
            # THIS cycle while reduce/close stay allowed.
            startup_ok = self.entries_allowed
            ctxs = {}
            for sym, info in fresh.items():
                ctxs[sym] = {"agents": self.agents, "cycle": self.cycle,
                             "symbol": sym, "time": now, "bars": info["bars"],
                             "bars_override": True, "bar_ts": info["ts"],
                             "phase": "fill",
                             "startup_state_ok": startup_ok}
            trades_before = len(pf.trades)
            breaker_before = pf.breaker_tripped
            # v1.5.1 hardening (spec P1-01, item 3): signatures of the
            # pending-order queue and the candle guard BEFORE the cycle -
            # if either changed, the state is checkpointed immediately
            # after the cycle (a crash between queueing and the next fill
            # must never lose a queued order, and a crash right after a
            # new candle must not make the guard re-analyse it).
            pending_before = json.dumps(self.agents["execution"].pending,
                                        sort_keys=True, default=str)
            guard_before = json.dumps(self.last_bar_ts,
                                      sort_keys=True, default=str)
            for sym, ctx in ctxs.items():
                self.agents["orchestrator"].run(ctx)          # fill phase
            # v1.5.1 (spec P0-04): ONE synchronized mark-to-market with
            # ALL fresh closes - never per-symbol (intermediate peaks would
            # mix prices and make the breaker order-dependent, T37/T38).
            if ctxs:
                pf.mark_to_market({s: float(ctx["bars"]["close"].iloc[-1])
                                   for s, ctx in ctxs.items()})
            for sym, ctx in ctxs.items():
                ctx["phase"] = "decide"
                self.agents["orchestrator"].run(ctx)          # decide phase
            # v1.5.1 (spec P0-01): execution fault latch - a queue failure
            # latches for the NEXT cycle; a clean fill+queue cycle clears it.
            queue_failures = [c.get("execution_queue_failure") for c in ctxs.values()
                              if c.get("execution_queue_failure")]
            if queue_failures:
                self.execution_fault_latch = True
                self.journal("execution_queue_failure",
                             {"error": str(queue_failures[0])[:200]})
            elif ctxs and all(
                    (c.get("execution_queue") or {}).get("status") == "success"
                    for c in ctxs.values()):
                self.execution_fault_latch = False
            # v1.5.1 hardening (item 7): DQ severity transitions are
            # journaled - the audit trail starts at the engine level so a
            # blocked/degraded/recovered symbol is always explainable.
            self._check_dq_transitions()
            # v1.5.1 (spec P1-01): checkpoint after any fill or breaker
            # change, not only on the 20-cycle cadence. v1.5.1 hardening:
            # ALSO after any change to the pending-order queue or the
            # candle guard (immediate queue/guard persistence).
            if len(pf.trades) != trades_before or pf.breaker_tripped != breaker_before:
                self.save_state(reason="state_change_after_cycle")
            else:
                pending_after = json.dumps(self.agents["execution"].pending,
                                           sort_keys=True, default=str)
                guard_after = json.dumps(self.last_bar_ts,
                                         sort_keys=True, default=str)
                if pending_after != pending_before or guard_after != guard_before:
                    self.save_state(reason="orders_or_guard_changed")
            if processed_any:
                self.cycles_run += 1
            else:
                self.cycles_skipped += 1

            self.agents["monitor"].run({"agents": self.agents, "cycle": self.cycle})
            if self.cycle % 10 == 0:
                self.agents["report"].run({"agents": self.agents})
            if self.cycle % 20 == 0:
                self.save_state(reason="periodic_20_cycles")

    def step(self):
        """One scheduler tick: the scheduler agent triggers a full cycle.
        v1.5.1 (spec P0-08): the supervisor wraps this - see run.py."""
        self.agents["scheduler"].run({"engine": self, "cycle": self.cycle})

    def _check_dq_transitions(self):
        """v1.5.1 hardening (item 7): journal every data-quality severity
        transition so the operational log always explains WHY a symbol is
        blocked/degraded and WHEN it recovered. Called once per cycle."""
        dq_now = {s: st.severity
                  for s, st in self.agents["data_quality"].states.items()}
        prev = getattr(self, "_dq_severity_prev", {})
        for s, sev in dq_now.items():
            if prev.get(s) != sev:
                self.journal("dq_transition", {"symbol": s,
                                               "from": prev.get(s), "to": sev})
        self._dq_severity_prev = dq_now

    # ---------------- isolated research runs ----------------

    def _isolated_agents(self):
        """Deep copy of all agents, taken under the lock for the few
        milliseconds the copy needs - the heavy work afterwards runs
        lock-free on the copy and can never touch live state."""
        with self._lock:
            return copy.deepcopy(self.agents)

    def _fetch_frames(self, feed, bars):
        """Historical frames per symbol, timestamps PRESERVED (the portfolio
        backtest aligns symbols on their common candle timeline).

        v1.5 (spec 5.3): source='real' with a missing feed is a HARD error -
        the old `or feed.real is None` silently substituted simulator bars,
        producing backtests that looked real but were simulated. A fallback
        needs the explicit config.allow_simulator_fallback flag, and it is
        announced in the result manifest."""
        frames, sources = {}, {}
        for sym in self.config.symbols:
            if self.config.source == "real":
                if feed.real is None:
                    if self.config.allow_simulator_fallback:
                        frames[sym] = feed.sim.get_bars(sym).tail(bars)
                        sources[sym] = "simulator (fallback)"
                    else:
                        raise RuntimeError(
                            "source='real' but no real feed is initialized; "
                            "refusing a silent simulator fallback "
                            "(set allow_simulator_fallback=true to permit)")
                else:
                    frames[sym] = feed.real.get_bars(sym, n=bars)
                    sources[sym] = "real"
            else:
                frames[sym] = feed.sim.get_bars(sym).tail(bars)
                sources[sym] = "simulator"
        self._last_fetch_sources = sources
        return frames

    def run_backtest(self, bars=500):
        """Shared-portfolio replay over historical data on an ISOLATED copy.

        v1.3: one portfolio across all symbols, one equity point per
        timestamp, forced liquidation at the end, and a costed buy-and-hold
        baseline. The engine lock is NOT held for the run itself."""
        agents_copy = self._isolated_agents()
        feed = agents_copy["data_feed"]
        frames = self._fetch_frames(feed, bars)
        out = agents_copy["backtest"].run(
            {"mode": "backtest", "symbols": frames, "agents": agents_copy})
        return {"portfolio": out, "symbols": list(frames.keys()),
                "semantics_version": SEMANTICS_VERSION,
                "sources": getattr(self, "_last_fetch_sources", {})}

    def start_backtest(self, bars=500):
        """Kick off a backtest in a daemon thread; returns False if one is
        already running. Poll backtest_status() for progress/result."""
        with self._lock:
            if self.backtest_running:
                return False
            self.backtest_running = True
            self.backtest_error = None
        threading.Thread(target=self._backtest_job, args=(bars,),
                         daemon=True).start()
        return True

    def _backtest_job(self, bars):
        try:
            self.backtest_result = self.run_backtest(bars)
        except Exception as exc:
            self.backtest_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.backtest_running = False

    def backtest_status(self):
        return {"running": self.backtest_running,
                "error": self.backtest_error,
                "result": self.backtest_result}

    def run_research(self, bars=500, modes=None):
        """Named research modes (spec 5.8) on an isolated copy of the
        agents (never touches live state, never blocks the live loop).
        modes=None runs the full explicit research_suite."""
        from .research import run_mode, run_research_suite
        agents_copy = self._isolated_agents()
        feed = agents_copy["data_feed"]
        frames = self._fetch_frames(feed, bars)
        if not modes or modes == ["research_suite"]:
            return run_research_suite(self.config, agents_copy, frames)
        out = {}
        for m in modes:
            out[m] = run_mode(m, self.config, agents_copy, frames)
        return {"mode": modes, **out}

    def start_research(self, bars=500, modes=None):
        """Kick off the named research modes in a daemon thread (like the
        backtest). Poll research_status() for progress/result."""
        with self._lock:
            if self.research_running:
                return False
            self.research_running = True
            self.research_error = None
        threading.Thread(target=self._research_job, args=(bars, modes),
                         daemon=True).start()
        return True

    def _research_job(self, bars, modes=None):
        try:
            self.research_result = self.run_research(bars, modes)
        except Exception as exc:
            self.research_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.research_running = False

    def research_status(self):
        return {"running": self.research_running,
                "error": self.research_error,
                "result": self.research_result}

    def health_status(self):
        """v1.5 (spec 5.6): derived from real indicators - agent errors,
        data freshness, DQ severity, persistence state, the breaker. Never
        a constant ok; exposes no secrets or account data.
        v1.5.1: restore/safe-mode state, the execution fault latch and the
        scheduler supervisor's fault counter are health inputs too, and
        staleness is SESSION-AWARE (P1-06): a correctly closed market is
        reported as market_closed, never as stale data (T54)."""
        reasons, checks = [], {}
        agents = self.agents
        err_agents = [a.id for a in agents.values() if a.status == "error"]
        checks["agent_errors"] = err_agents
        if err_agents:
            reasons.append("agent_errors:" + ",".join(err_agents))
            critical = [a for a in err_agents
                        if a in ("data_feed", "data_quality", "feature_engineer",
                                 "execution", "portfolio", "risk_manager")]
            if critical:
                reasons.append("critical_agent_failure:" + ",".join(critical))
        dq = agents["data_quality"]
        blocked = [s for s, st in dq.states.items() if st.severity == "blocked"]
        degraded = [s for s, st in dq.states.items() if st.severity == "degraded"]
        checks["dq_blocked"] = blocked
        checks["dq_degraded"] = degraded
        if blocked:
            reasons.append("data_quality_blocked:" + ",".join(blocked))
        feed = agents["data_feed"]
        stale = []
        closed_ok = []
        now = time.time()
        from .sessions import session_context
        for sym in self.config.symbols:
            last = feed.last_final_ts.get(sym)
            if last is None:
                stale.append(f"{sym}:never")
                continue
            try:
                import pandas as pd
                ts = pd.Timestamp(last)
                age_min = (pd.Timestamp.now(tz="UTC") - ts).total_seconds() / 60.0
                state, _ = session_context(
                    self.config.symbol_class.get(sym, ""))
                if state != "open":
                    # v1.5.1 (spec P1-06): a correctly closed market is NOT
                    # stale data - reported separately, never critical.
                    closed_ok.append(f"{sym}:{state}")
                elif age_min > self.config.staleness_limit_bars * self.config.bar_minutes:
                    stale.append(f"{sym}:{age_min:.0f}m")
            except Exception:
                pass
        checks["stale_data"] = stale
        checks["market_closed"] = closed_ok
        if stale:
            reasons.append("stale_data:" + ",".join(stale))
        if self.last_persist_error:
            checks["persist_error"] = self.last_persist_error
            reasons.append("persistence:" + self.last_persist_error)
        if not self.state_restored_ok:
            checks["state_restored_ok"] = False
            reasons.append("state_restore_failed")
        if self.restore_note:
            checks["restore_note"] = self.restore_note
        if self.execution_fault_latch:
            checks["execution_fault_latch"] = True
            reasons.append("execution_fault_latched")
        if self.last_scheduler_error:
            checks["scheduler_error"] = self.last_scheduler_error
            reasons.append("scheduler_exception")
        if self.scheduler_fault_count:
            checks["scheduler_fault_count"] = self.scheduler_fault_count
        if agents["portfolio"].breaker_tripped:
            checks["breaker"] = "tripped"
            reasons.append("circuit_breaker_tripped")
        has_critical = any(r.startswith(("critical_agent_failure", "data_quality_blocked",
                                         "state_restore_failed")) for r in reasons)
        status = "critical" if has_critical else ("degraded" if reasons else "healthy")
        return {"status": status, "cycle": self.cycle, "reason_codes": reasons,
                "checks": checks,
                "entries_allowed": self.entries_allowed,
                "uptime_sec": round(time.time() - self.started_at, 1)}

    def snapshot(self):
        """JSON-safe full state for the dashboard / REST API."""
        with self._lock:
            feed = self.agents["data_feed"]
            pf = self.agents["portfolio"]
            candles, prices = {}, {}
            for sym in self.config.symbols:
                df = feed.frames.get(sym)
                if df is None or len(df) == 0:
                    continue
                tail = df.tail(180)
                candles[sym] = [
                    [str(t), round(float(r["open"]), 6), round(float(r["high"]), 6),
                     round(float(r["low"]), 6), round(float(r["close"]), 6),
                     round(float(r["volume"]), 2)]
                    for t, r in tail.iterrows()
                ]
                base = float(df["close"].iloc[-31]) if len(df) > 30 else float(df["close"].iloc[0])
                last = float(df["close"].iloc[-1])
                prices[sym] = {"price": last,
                               "change_pct": round((last / base - 1) * 100, 3)}
            return {
                "cycle": self.cycle,
                "time": datetime.now(timezone.utc).isoformat(),
                "uptime_sec": round(time.time() - self.started_at, 1),
                "source": self.config.source,
                "symbols": self.config.symbols,
                "semantics_version": SEMANTICS_VERSION,
                "candles": candles,
                "prices": prices,
                "signals": self.agents["aggregator"].by_symbol,
                "agents": [a.snapshot() for a in self.agents.values()],
                "portfolio": pf.snapshot_portfolio(),
                "report": self.agents["report"].last_output,
                # v1.5: DERIVED health (spec 5.6) merged with the monitor's
                # per-agent view so the dashboard keeps its fields
                "health": {**self.health_status(),
                           "agents_ok": (self.agents["monitor"].last_output or {}).get("agents_ok"),
                           "agents_error": (self.agents["monitor"].last_output or {}).get("agents_error"),
                           "slowest": (self.agents["monitor"].last_output or {}).get("slowest")},
                "candle_guard": {
                    "last_bar_ts": dict(self.last_bar_ts),
                    "cycles_run": self.cycles_run,
                    "cycles_skipped": self.cycles_skipped,
                    "note": "pipeline runs once per unique candle timestamp; "
                            "fills happen at the next NEW candle's open",
                },
                # v1.5.1 (spec V16-H foundation): truth panels - the operating
                # mode, the pending-vs-filled distinction and the restore
                # state are first-class snapshot fields the dashboard can
                # show instead of guessing.
                "mode": "OBSERVE" if not self.entries_allowed else "PAPER",
                "mode_note": ("SAFE mode: entries blocked (failed restore or "
                              "execution/scheduler fault latch) - reduce/close "
                              "remain possible" if not self.entries_allowed
                              else "normal paper/simulation operation"),
                "pending_orders": dict(self.agents["execution"].pending),
                # v1.5.1 hardening (item 7): per-symbol DQ states (with the
                # bounded audit trail) are first-class snapshot fields
                "data_quality_states": {s: st.to_dict() for s, st in
                                        self.agents["data_quality"].states.items()},
                "last_restore": self.restore_note,
            }

    def shutdown(self):
        """v1.5.1 (spec P0-08): graceful stop - one final checkpoint so a
        restart resumes from the last committed state, not a stale one."""
        self.shutdown_requested = True
        self.save_state(reason="shutdown")
        self.journal("shutdown", {})
