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

v1.5.2-RC-03.1 (spec TIL-v1.5.2-RC031-EE-02):
- P0-01 FINALITY TRI-STATE: the engine classifies is_final STRICTLY
  (True->final, False->provisional, MISSING/None/wrong-type->unknown)
  and only a PROVEN-final candle may be committed - the absence of
  finality proof is never promoted to proof (the old code refused only
  `is_final is False`, so a MISSING field passed and was injected as
  feed_finality="final").
- P0-02 ATOMIC QUARANTINE: a candidate DQ refused AFTER classification
  is removed from the commit set with one atomic per-candidate rollback
  (guard, watermark, counters, feed finality tracker) and recorded in
  the PERSISTENT rejected_candidates ledger (schema v7, restoreable);
  it never reaches processed_events, the mark barrier or the decide
  phase.
- P1-04: the quarantine facts are first-class health facts and the
  health feed_finality shows the tri-state (never a default true).
"""
import copy
import json
import math
import os
import re
import shutil
import threading
import time
import traceback
from datetime import datetime, timezone

import pandas as pd

from .config import SEMANTICS_VERSION


# ------------------------------------------------------------------
# v1.5.2 Final Integrity Closure (spec FIC-06): the validation helpers
# moved to engine/validation.py - THE shared module used by the engine
# AND DataQualityState.from_dict (no scattered float()/int() casts).
# The historical engine-level names stay importable for compatibility.
# ------------------------------------------------------------------

from .validation import (_finite_int, _finite_num, _iso_utc, _norm_ts,  # noqa: F401
                         _parse_ts_str, _reject_json_constant, _strict_bool,
                         EVENT_ID_VERSION, make_event_id, migrate_legacy_event_id,
                         parse_event_id)

_FILL_ID_RE = re.compile(r"^F(\d{6,})$")
_TRADE_ID_RE = re.compile(r"^T(\d{4,})$")


# v1.5.2-RC-03.1 (spec RC031-P0-01 3.2): the DECLARED finality tri-state.
# is_final is True  -> "final"      (explicit provider/contract declaration)
# is_final is False -> "provisional" (explicit not-yet-complete declaration)
# ANYTHING ELSE     -> "unknown"    (missing / None / "true" / "false" /
#                                    "yes" / "no" / 1 / 0 / [] / {} - a
#                                    wrong type is NEVER coerced to bool;
#                                    the absence of proof is not proof).
# There is NO implicit upgrade from unknown to final in the engine, DQ,
# replay or any test helper (spec rule 4). The ONLY exception is a
# DECLARED replay (execution_mode="replay" in the config) whose documented
# contract proves the loaded historical records are complete candles -
# that exception is a declared contract, never a guess from a missing
# is_final field (spec rule 5).
_FINALITY_FINAL = "final"
_FINALITY_PROVISIONAL = "provisional"
_FINALITY_UNKNOWN = "unknown"


def _classify_finality(raw):
    """RC031-P0-01: the strict tri-state classifier. Only the Python
    booleans True/False carry finality information; every other value
    (including the integers 1/0, the strings "true"/"false" and any
    container) is UNKNOWN - never coerced, never defaulted."""
    if raw is True:
        return _FINALITY_FINAL
    if raw is False:
        return _FINALITY_PROVISIONAL
    return _FINALITY_UNKNOWN


def _event_id(symbol, bar_ts, timeframe):
    """v1.5.2 Final Integrity Closure (spec FIC-02): the STABLE identity
    of one market event - evt:v2|SYMBOL|TIMEFRAME|TIMESTAMP. The
    timeframe is MANDATORY (no default): the old `timeframe="1m"` default
    silently stamped a 5m/15m/60m event with a 1m identity whenever a
    caller forgot the argument (spec 4.1). The timestamp is normalised
    to UTC so naive/aware equivalents share ONE identity. `ts` is
    stringified so the key is JSON-stable."""
    return make_event_id(symbol, bar_ts, timeframe)


def _preserve_corrupt_state(path, note):
    """Spec P0-01 3.2w: a refused state file is NEVER silently overwritten
    - a timestamped diagnostic copy is kept next to it (best effort; a
    failed copy is recorded but does not crash the startup path)."""
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dst = f"{path}.corrupt-{stamp}"
        shutil.copyfile(path, dst)
        return dst
    except OSError:
        return None

# v1.5.1 (spec P0-05): schema 2 = v1.5 state; schema 3 = v1.5.1 (adds
# last_bar_ts, dq_states, regime_state, fault latches). The v2 -> v3
# migration is explicit: the new fields simply default to empty. Any
# other version is refused (no partial restore, trading stays blocked).
# v1.5.2 (spec P0-08/P0-13): schema 4 adds the idempotency ledger
# (processed_events) and the v1.5.2 semantics identity.
# v1.5.2 Final Integrity Closure (spec FIC-01/02/12): schema 5 adds the
# monotonic per-(symbol,timeframe) bar WATERMARKS, the event counters
# and the execution order_seq; the persisted event ids are explicitly
# re-encoded from the legacy 3-field format to the versioned evt:v2
# identity (lossless - same three fields, timestamp re-normalised UTC).
# All migrations are explicit; anything else is refused (SAFE mode).
# v1.5.2-RC-03.1 (spec RC031-P0-02 4.6): schema 7 adds the PERSISTENT
# rejected_candidates quarantine ledger - a candidate refused by DQ
# AFTER classification (stale/blocked/non-final) is recorded with its
# full identity and refusal reasons, survives restarts (evidence is
# restoreable), and is NEVER written into processed_events (a refused
# candidate is not a processed commercial event).
STATE_SCHEMA_VERSION = 7
MIGRATIONS = {
    2: "v2->v7: add last_bar_ts/dq_states/regime_state/latches/processed_events (defaults)",
    3: "v3->v7: add processed_events idempotency ledger (defaults)",
    4: "v4->v7: event ids re-encoded to evt:v2 (lossless, explicit) + "
       "bar_watermarks/event counters/order_seq added (defaults)",
    5: "v5->v7: add last_committed_feed_meta + last_mark_ts (defaults) "
       "[v1.5.2-RC-02: mark barrier + attempt/committed metadata]",
    6: "v6->v7: add rejected_candidates quarantine ledger (defaults) "
       "[RC-03.1 P0-02: post-DQ refusal evidence is persistent]",
}
# v1.5.2 (spec P0-13): semantics strings of PREVIOUS engines whose state
# is migrated EXPLICITLY (positions/ledger preserved, pending orders
# cancelled - see _load_state). Any OTHER semantics string is unknown ->
# SAFE mode.
PREV_SEMANTICS = {
    "v1.5.1-staged-risk-decision-batch-mtm-leg-lifecycle-fail-closed-quorum",
    # v1.5.2 Final Integrity Closure (spec FIC-12): the semantics this
    # closure REPLACES. Its states migrate EXPLICITLY (positions/ledger
    # preserved; event ids re-encoded to evt:v2; watermarks seeded from
    # the migrated last_committed events; pending orders preserved - the
    # v1.5.2 provenance contract still applies to them).
    "v1.5.2-event-clock-fill-provenance-calendar-gates-transactional-cycle",
    # v1.5.2-RC-02 (spec P1-03/P0-01): the semantics this RC batch
    # REPLACES. Its states migrate EXPLICITLY (positions/ledger/counters
    # preserved; pending orders CANCELLED - the eligibility-contract and
    # session-deferral semantics change fill eligibility, so pre-RC-02
    # queued orders are unprovable under the new contract; journaled).
    "v1.5.2-integrity-closure-evt-v2-identity-watermark-"
    "failclosed-calendar-transactional-commit",
    # v1.5.2-RC-03 (the batch this RC-03.1 closure REPLACES). Its states
    # migrate EXPLICITLY to schema v7 (positions/ledger/counters
    # preserved; pending orders CANCELLED - the RC-03.1 finality
    # tri-state and stop-evaluation gate change fill eligibility, so
    # pre-RC-03.1 queued orders are unprovable under the new contract;
    # journaled) and the rejected_candidates ledger starts empty.
    "v1.5.2-rc03-execution-eligibility-stale-fill-"
    "barrier-finality-tristate-session-ttl",
}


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
        self.last_scheduler_error = None     # HISTORICAL record (kept after recovery)
        # v1.5.2 (spec P0-04): the scheduler's health is THREE separate
        # facts - the historical last error (audit trail), the ACTIVE
        # fault state (is the scheduler in trouble RIGHT NOW) and the
        # recovery state (when did the last clean tick happen). health()
        # degrades on the ACTIVE state only; the history stays visible.
        self.scheduler_fault_active = False
        self.last_scheduler_success_ts = None
        self.last_scheduler_error_ts = None
        self.scheduler_recovery_ts = None
        self.shutdown_requested = False      # P0-08: graceful stop signal
        self.research_running = False
        self.research_result = None
        self.research_error = None
        # v1.5.2 (spec P0-08): cycle-transaction state.
        # - processed_events: idempotency ledger, event_id -> commit ts
        #   (bounded to 2000); a committed market event is NEVER
        #   re-processed on retry, in-process or after restart.
        # - durable_commit_pending: a cycle that committed in memory but
        #   FAILED to persist blocks OPEN/INCREASE/REVERSE until a
        #   snapshot lands on disk (spec 2.3 "سياسة فشل الحفظ").
        self.processed_events = {}
        self.durable_commit_pending = False
        # v1.5.2 Final Integrity Closure (spec FIC-01): the LONG-TERM
        # ordering barrier per (symbol, timeframe) - "sym|tf" -> ISO UTC
        # ts of the last COMMITTED event. Unlike the bounded
        # processed_events ledger (rotated at 2000), the watermark NEVER
        # forgets: an old event re-arriving after ledger rotation is
        # still rejected as LATE. It advances only inside the cycle
        # transaction (rolled back on abort, persisted with the state).
        self.bar_watermarks = {}
        # FIC-01 3.3.8: the event classification counters are first-class
        # health facts (totals over the engine's lifetime).
        self.event_counters = {"new": 0, "duplicate": 0, "late": 0,
                               "invalid": 0, "revision": 0}
        # FIC-05: cycle-transaction identity + commit/abort bookkeeping.
        self.cycle_attempts_total = 0
        self.cycle_aborts_total = 0
        self.post_commit_errors_total = 0
        self.cycle_transaction_status = "idle"
        self.last_transaction_id = None
        self.last_commit_ts = None
        self.last_durable_commit_ts = None
        self.last_abort = None
        self.last_feed_meta = {}
        # v1.5.2-RC-02 (spec P1-01): ATTEMPT vs COMMITTED feed metadata -
        # the attempt record is telemetry (labelled as such in health);
        # last_committed_feed_meta is updated ONLY at the commit boundary
        # and participates in the transaction snapshot/rollback.
        self.last_attempt_feed_meta = {}
        self.last_committed_feed_meta = {}
        self.last_attempt_status = None
        # v1.5.2-RC-02 (spec 5.3 Phase F / 5.4): the MARK BARRIER facts -
        # marked (eligible prices only) vs held_last_valid (no eligible
        # candle this cycle). A rejected candle never refreshes a mark.
        self.mark_status = "never_marked"
        self.last_mark_ts = None
        self.last_rejections = {}     # symbol -> last rejection record
        # v1.5.2-RC-02 (spec P1-05): cycles refused by the bus guard.
        self.bus_guard_refusals = 0
        # v1.5.2-RC-03.1 (spec RC031-P0-02 4.3/4.6): the QUARANTINE ledger -
        # event_id -> refusal record for candidates that DQ refused AFTER
        # the engine classification (guard/watermark were already staged).
        # An atomic per-candidate rollback restores the classification
        # state, the record persists (schema v7), and the event NEVER
        # enters processed_events (4.4: a refused candidate is not a
        # processed commercial event). Bounded like processed_events.
        self.rejected_candidates = {}
        self.quarantined_total = 0
        self._txn_committed = False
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
                # v1.5.2 (spec P0-01): STRICT decode - NaN/Infinity/-Infinity
                # literals abort the load instead of becoming float values.
                st = json.load(f, parse_constant=_reject_json_constant)
        except (OSError, ValueError):
            self.state_restored_ok = False
            self.restore_note = "state file corrupt - SAFE mode"
            self.last_persist_error = "state file corrupt - starting fresh"
            _preserve_corrupt_state(path, self.restore_note)
            return
        # v1.5.2 (spec P0-10, stage A - Decode): a syntactically VALID JSON
        # document that is not a JSON OBJECT (null / [] / "" / 0 / false /
        # an empty file reaching here as EOF) must refuse the restore and
        # enter SAFE mode - the old code called st.get() straight away and
        # crashed the engine construction with an unhandled AttributeError
        # (T130).
        if not isinstance(st, dict):
            self.state_restored_ok = False
            self.restore_note = (f"state file top-level type is "
                                 f"{type(st).__name__}, expected object - SAFE mode")
            self.last_persist_error = "state file is not a JSON object - starting fresh"
            _preserve_corrupt_state(path, self.restore_note)
            return
        try:
            schema = _finite_int(st.get("schema_version", -1), "schema_version",
                                 allow_negative=True)
        except (TypeError, ValueError):
            self.state_restored_ok = False
            self.restore_note = "state schema_version unreadable - SAFE mode"
            _preserve_corrupt_state(path, self.restore_note)
            return
        if schema != STATE_SCHEMA_VERSION:
            if schema in MIGRATIONS:
                self.restore_note = f"migrated: {MIGRATIONS[schema]}"
            else:
                self.state_restored_ok = False
                self.restore_note = (f"unknown schema_version {schema} "
                                     f"(expected {STATE_SCHEMA_VERSION}) - SAFE mode")
                return
        # v1.5.2 (spec P0-13): EXPLICIT semantics migration (4.4 Option B).
        # v1.5.2 changed fill eligibility (future-signal fill guard, event
        # clock as-of separation, fill provenance contract), so results
        # across the boundary are NOT comparable - the version is bumped
        # and v1.5.1 states migrate EXPLICITLY:
        # - positions, ledger, equity, counters: PRESERVED untouched
        #   (7.3: a position is never deleted because of a version bump);
        # - pending orders: CANCELLED - v1.5.1 orders carry no event_id /
        #   order_id provenance, which the v1.5.2 fill-eligibility and
        #   idempotency contract requires; replaying them would be an
        #   unprovable fill. The cancellation is journaled and visible in
        #   restore_note (never a silent decision).
        file_semantics = st.get("semantics_version")
        migrated_semantics = False
        if file_semantics != SEMANTICS_VERSION:
            if file_semantics in PREV_SEMANTICS:
                migrated_semantics = True
                self.restore_note = (
                    "migrated: v1.5.1 -> v1.5.2 semantics (positions/ledger "
                    "preserved; pending orders CANCELLED - they predate the "
                    "v1.5.2 fill-provenance contract)")
            else:
                self.state_restored_ok = False
                self.restore_note = ("semantics_version mismatch: file "
                                     f"{file_semantics!r} vs engine "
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
        # v1.5.2 (spec P0-01): EVERY numeric field passes through the
        # central validators - no scattered float()/int() casts, which
        # silently accept NaN/Infinity/bools. Pending-order quantities
        # must be POSITIVE (the side travels in its own field); position
        # quantities stay signed (the sign IS the side). Ledger ids are
        # checked against the sequence counters and for duplicate open
        # lifecycles; equity-curve and timestamps are checked for order.
        try:
            staged = {}
            staged["cycle"] = _finite_int(st.get("cycle", 0), "cycle")
            staged["cash"] = _finite_num(st.get("cash"), "cash")
            staged["peak_equity"] = _finite_num(st.get("peak_equity"), "peak_equity")
            staged["trade_seq"] = _finite_int(st.get("trade_seq", 0), "trade_seq")
            staged["fill_seq"] = _finite_int(st.get("fill_seq", 0), "fill_seq")
            staged["positions"] = st.get("positions", {})
            if not isinstance(staged["positions"], dict):
                raise ValueError("positions must be a dict")
            # v1.5.2 (spec P0-10, stage C - Normalize): the VALIDATED value
            # is stored, not just checked - the old code validated qty/avg
            # and then kept the ORIGINAL (possibly string) values in the
            # staged state (T132).
            normalized_positions = {}
            for s, p in staged["positions"].items():
                if not isinstance(p, dict):
                    raise ValueError(f"position {s} must be a dict")
                # signed quantity: the sign IS the side (portfolio contract)
                np_ = dict(p)
                np_["qty"] = _finite_num(p.get("qty", 0.0), f"positions[{s}].qty")
                np_["avg"] = _finite_num(p.get("avg", 0.0), f"positions[{s}].avg",
                                         allow_zero=False)
                if p.get("stop_price") is not None:
                    np_["stop_price"] = _finite_num(p.get("stop_price"),
                                                    f"positions[{s}].stop_price")
                normalized_positions[s] = np_
            staged["positions"] = normalized_positions
            staged["trades"] = list(st.get("trades", []))
            open_trade_ids = set()
            normalized_trades = []
            for i, t in enumerate(staged["trades"]):
                if not isinstance(t, dict):
                    raise ValueError("trade ledger records must be dicts")
                kind = t.get("kind")
                if kind is not None and kind not in ("open", "close", "add"):
                    raise ValueError(f"trades[{i}] has unknown kind {kind!r}")
                nt = dict(t)
                for k in ("qty", "price", "commission", "realized_pnl"):
                    if t.get(k) is not None:
                        nt[k] = _finite_num(t.get(k), f"trades[{i}].{k}")
                fid = t.get("fill_id")
                if fid is not None:
                    m = _FILL_ID_RE.match(str(fid))
                    if not m:
                        raise ValueError(f"trades[{i}] has malformed fill_id {fid!r}")
                    if int(m.group(1)) > staged["fill_seq"]:
                        raise ValueError(
                            f"trades[{i}] references fill {fid} beyond fill_seq "
                            f"{staged['fill_seq']} (fill_seq regression)")
                tid = t.get("trade_id")
                if tid is not None:
                    m = _TRADE_ID_RE.match(str(tid))
                    if not m:
                        raise ValueError(f"trades[{i}] has malformed trade_id {tid!r}")
                    if int(m.group(1)) > staged["trade_seq"]:
                        raise ValueError(
                            f"trades[{i}] references trade {tid} beyond trade_seq "
                            f"{staged['trade_seq']} (trade_seq regression)")
                    if kind == "open":
                        if tid in open_trade_ids:
                            raise ValueError(
                                f"trades[{i}]: trade {tid} opened twice - "
                                "a trade must have exactly one open record")
                        open_trade_ids.add(tid)
                if t.get("time") is not None:
                    _parse_ts_str(t["time"], f"trades[{i}].time")
                normalized_trades.append(nt)
            staged["trades"] = normalized_trades
            staged["last_price"] = {}
            for s, v in st.get("last_price", {}).items():
                staged["last_price"][s] = _finite_num(v, f"last_price[{s}]")
            # v1.5.2 (spec P0-10): a persisted BOOLEAN accepts true/false
            # only - bool("false") is True in Python, so the old
            # bool(st.get(...)) silently armed the breaker from the STRING
            # "false" (T131).
            staged["breaker_tripped"] = _strict_bool(st.get("breaker_tripped", False),
                                                     "breaker_tripped")
            staged["equity_curve"] = list(st.get("equity_curve", []))
            prev_ts = None
            normalized_curve = []
            for i, p in enumerate(staged["equity_curve"]):
                if not isinstance(p, dict):
                    raise ValueError("equity_curve records must be dicts")
                np_ = dict(p)
                np_["equity"] = _finite_num(p.get("equity", 0.0),
                                            f"equity_curve[{i}].equity")
                t = p.get("t")
                if isinstance(t, str) and "(terminal)" not in t:
                    ts_i = _norm_ts(t, f"equity_curve[{i}].t")
                    if prev_ts is not None and ts_i < prev_ts:
                        raise ValueError(
                            f"equity_curve[{i}] goes back in time ({t})")
                    prev_ts = ts_i
                normalized_curve.append(np_)
            staged["equity_curve"] = normalized_curve
            staged["pending_orders"] = st.get("pending_orders", {})
            if not isinstance(staged["pending_orders"], dict):
                raise ValueError("pending_orders must be a dict")
            if migrated_semantics:
                # v1.5.2 (spec P0-13, 7.3): the EXPLICIT v1.5.1 migration
                # policy - old pending orders are CANCELLED (no event_id /
                # order_id provenance), positions and ledger preserved.
                staged["pending_orders"] = {}
            normalized_pending = {}
            for s, o in staged["pending_orders"].items():
                if not isinstance(o, dict):
                    raise ValueError(f"pending order {s} must be a dict")
                if o.get("side") not in ("buy", "sell"):
                    raise ValueError(f"pending order {s} has invalid side")
                # v1.5.2 note on the field contract (spec P0-01 3.2c): the
                # risk manager queues "target" orders whose qty is a SIGNED
                # TARGET position quantity (side is derived from its sign,
                # agent_17 line "side: buy if target > 0 else sell"), so a
                # negative qty is legitimate here - the doc's positivity
                # rule applies only when qty is a pure size. Only finite
                # and non-zero are enforced (a zero target is dead weight).
                no_ = dict(o)
                no_["qty"] = _finite_num(o.get("qty"),
                                         f"pending_orders[{s}].qty",
                                         allow_zero=False)
                if o.get("ref_price") is not None:
                    no_["ref_price"] = _finite_num(o.get("ref_price"),
                                                   f"pending_orders[{s}].ref_price")
                if o.get("stop_dist") is not None:
                    no_["stop_dist"] = _finite_num(o.get("stop_dist"),
                                                   f"pending_orders[{s}].stop_dist",
                                                   allow_negative=False)
                if o.get("signal_ts") is not None:
                    _parse_ts_str(o["signal_ts"], f"pending_orders[{s}].signal_ts")
                normalized_pending[s] = no_
            staged["pending_orders"] = normalized_pending
            staged["last_final_ts"] = {s: t for s, t in st.get("last_final_ts", {}).items()}
            if not isinstance(staged["last_final_ts"], dict):
                raise ValueError("last_final_ts must be a dict")
            for s, t in staged["last_final_ts"].items():
                _parse_ts_str(t, f"last_final_ts[{s}]")
            staged["last_bar_ts"] = {s: t for s, t in st.get("last_bar_ts", {}).items()}
            if not isinstance(staged["last_bar_ts"], dict):
                raise ValueError("last_bar_ts must be a dict")
            for s, t in staged["last_bar_ts"].items():
                _parse_ts_str(t, f"last_bar_ts[{s}]")
                if s in staged["last_final_ts"]:
                    # v1.5.2 (spec P0-10, T134): naive timestamps are
                    # NORMALISED to UTC (the documented historical
                    # convention) and then compared - the old
                    # `except TypeError: behind = False` silently accepted
                    # an incomparable naive/aware pair as "not behind".
                    behind = (_norm_ts(t, f"last_bar_ts[{s}]")
                              < _norm_ts(staged["last_final_ts"][s],
                                         f"last_final_ts[{s}]"))
                    if behind:
                        raise ValueError(
                            f"{s}: last_bar_ts precedes last_final_ts - "
                            "inconsistent guard timeline")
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
                # v1.5.2 (spec P0-10): an INTEGER counter is not bool() and
                # not a fractional float - the strict validator rejects
                # True/1.5 and stores the NORMALIZED value (T133).
                rs["since"] = _finite_int(rs.get("since", 0),
                                          f"regime_state[{s}].since")
            # v1.5.2 (spec P0-08): the idempotency ledger - committed
            # event ids travel with the state (bounded), so a retry
            # after a restart can never re-process a committed event.
            # FIC-02 4.3.5/4.3.6 + FIC-12: every id must match the
            # versioned evt:v2 identity; LEGACY 3-field ids from older
            # deployments are re-encoded EXPLICITLY (lossless migration,
            # journaled + noted - never a silent reinterpretation) and
            # any id matching NEITHER format refuses the whole restore.
            staged["processed_events"] = st.get("processed_events", {})
            if not isinstance(staged["processed_events"], dict):
                raise ValueError("processed_events must be a dict")
            migrated_events = {}
            legacy_ids = 0
            for eid, tsv in staged["processed_events"].items():
                _parse_ts_str(str(tsv), f"processed_events[{eid}]")
                try:
                    parse_event_id(eid)
                    migrated_events[eid] = tsv
                except ValueError:
                    new_eid = migrate_legacy_event_id(eid)
                    legacy_ids += 1
                    migrated_events[new_eid] = tsv
            staged["processed_events"] = migrated_events
            staged["legacy_event_ids"] = legacy_ids
            # FIC-01: the persisted WATERMARKS (per sym|tf). A state file
            # without them (legacy) seeds them from the migrated ledger
            # (the last committed event per stream) so pre-migration
            # events can never re-enter as NEW.
            staged["bar_watermarks"] = st.get("bar_watermarks", {})
            if not isinstance(staged["bar_watermarks"], dict):
                raise ValueError("bar_watermarks must be a dict")
            for key, tsv in staged["bar_watermarks"].items():
                if not isinstance(key, str) or "|" not in key:
                    raise ValueError("bar_watermarks keys must be sym|tf")
                _parse_ts_str(str(tsv), f"bar_watermarks[{key}]")
            if not staged["bar_watermarks"] and migrated_events:
                seeded = {}
                for eid in migrated_events:
                    _, sym, tf, iso_ts = parse_event_id(eid)
                    key = f"{sym}|{tf}"
                    if key not in seeded or iso_ts > seeded[key]:
                        seeded[key] = iso_ts
                staged["bar_watermarks"] = seeded
            # FIC-01 3.3.8: the classification counters travel with the
            # state (totals, never reset by a restart).
            staged["event_counters"] = st.get("event_counters", {})
            if not isinstance(staged["event_counters"], dict):
                raise ValueError("event_counters must be a dict")
            counters = {"new": 0, "duplicate": 0, "late": 0,
                        "invalid": 0, "revision": 0}
            for k, v in staged["event_counters"].items():
                if k not in counters:
                    raise ValueError(f"event_counters has unknown key {k!r}")
                counters[k] = _finite_int(v, f"event_counters[{k}]")
            staged["event_counters"] = counters
            # FIC-04: the execution ORDER seq persists with the state -
            # order ids never repeat across restarts or migrations.
            staged["order_seq"] = _finite_int(st.get("order_seq", 0), "order_seq")
            # v1.5.2-RC-02 (spec P1-01): the committed feed metadata is a
            # dict of symbol -> metadata dict; anything else refuses.
            staged["last_committed_feed_meta"] = st.get(
                "last_committed_feed_meta", {})
            if not isinstance(staged["last_committed_feed_meta"], dict):
                raise ValueError("last_committed_feed_meta must be a dict")
            for s, m in staged["last_committed_feed_meta"].items():
                if not isinstance(m, dict):
                    raise ValueError(
                        f"last_committed_feed_meta[{s}] must be a dict")
            # v1.5.2-RC-02 (spec 5.4): the last accepted mark timestamps.
            staged["last_mark_ts"] = st.get("last_mark_ts", {})
            if not isinstance(staged["last_mark_ts"], dict):
                raise ValueError("last_mark_ts must be a dict")
            for s, t in staged["last_mark_ts"].items():
                _parse_ts_str(str(t), f"last_mark_ts[{s}]")
            # v1.5.2-RC-03.1 (spec RC031-P0-02 4.6): the rejected_candidates
            # quarantine ledger travels with the state (evidence must
            # survive a restart - T15). Every record is shape-validated:
            # identity fields, reasons, attempt time, semantics version.
            # Unknown/extra versions refuse the restore (no partial
            # quarantine evidence).
            staged["rejected_candidates"] = st.get("rejected_candidates", {})
            if not isinstance(staged["rejected_candidates"], dict):
                raise ValueError("rejected_candidates must be a dict")
            norm_rej = {}
            for rid, rec in staged["rejected_candidates"].items():
                if not isinstance(rec, dict):
                    raise ValueError(
                        f"rejected_candidates[{rid}] must be a dict")
                for k in ("symbol", "timeframe", "ts", "reason_codes"):
                    if rec.get(k) is None:
                        raise ValueError(
                            f"rejected_candidates[{rid}] missing {k!r}")
                if not isinstance(rec["reason_codes"], (list, tuple)):
                    raise ValueError(
                        f"rejected_candidates[{rid}].reason_codes must be "
                        "a list")
                _parse_ts_str(str(rec["ts"]),
                              f"rejected_candidates[{rid}].ts")
                if rec.get("attempt_time") is not None:
                    _parse_ts_str(str(rec["attempt_time"]),
                                  f"rejected_candidates[{rid}].attempt_time")
                norm_rej[str(rid)] = rec
            staged["rejected_candidates"] = norm_rej
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # inconsistent state: refuse to resume trading from it (P0-06)
            # and keep a diagnostic copy of the refused file (spec P0-01)
            self.state_restored_ok = False
            self.restore_note = f"inconsistent state discarded: {exc} - SAFE mode"
            self.last_persist_error = f"inconsistent state discarded: {exc}"
            kept = _preserve_corrupt_state(path, self.restore_note)
            if kept:
                self.restore_note += f" [diagnostic copy: {os.path.basename(kept)}]"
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
        self.processed_events = dict(staged.get("processed_events", {}))
        self.bar_watermarks = dict(staged.get("bar_watermarks", {}))
        self.event_counters = dict(staged.get("event_counters", {}))
        self.agents["execution"].order_seq = staged.get("order_seq", 0)
        self.last_committed_feed_meta = dict(
            staged.get("last_committed_feed_meta", {}))
        pf.last_mark_ts = dict(staged.get("last_mark_ts", {}))
        self.rejected_candidates = dict(
            staged.get("rejected_candidates", {}))
        if migrated_semantics:
            self.journal("pending_orders_cancelled",
                         {"reason": "v1.5.1 -> v1.5.2 semantics migration",
                          "symbols": sorted(st.get("pending_orders", {}) or {})})
        if staged.get("legacy_event_ids"):
            # FIC-02/FIC-12: the explicit, journaled ledger migration
            self.journal("event_ids_migrated",
                         {"count": staged["legacy_event_ids"],
                          "to_format": EVENT_ID_VERSION})
            self.restore_note = (self.restore_note or "")
            self.restore_note += (f" [migrated {staged['legacy_event_ids']} "
                                  f"legacy event ids to {EVENT_ID_VERSION}]")
        if self.restore_note is None:
            self.restore_note = f"state restored (schema v{STATE_SCHEMA_VERSION})"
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
            # v1.5.2 (spec P0-08): the idempotency ledger persists with the
            # state (bounded to the most recent 500 events) so a committed
            # event is never re-processed after a restart (T115/T142).
            "processed_events": dict(list(self.processed_events.items())[-2000:]),
            # FIC-01: the watermark barrier + the event counters travel
            # with the state - a restart never forgets the ordering.
            "bar_watermarks": {k: str(t) for k, t in self.bar_watermarks.items()},
            "event_counters": dict(self.event_counters),
            # FIC-04: the order-id counter persists (fills never repeat
            # order ids across restarts, symmetric with fill_seq).
            "order_seq": self.agents["execution"].order_seq,
            # v1.5.2-RC-02 (spec P1-01): the COMMITTED feed metadata and
            # the last accepted mark timestamps travel with the state -
            # a restart never mistakes attempt metadata for committed.
            "last_committed_feed_meta": self.last_committed_feed_meta,
            "last_mark_ts": {s: str(t) for s, t in
                             self.agents["portfolio"].last_mark_ts.items()},
            # v1.5.2-RC-03.1 (spec RC031-P0-02 4.6): the quarantine ledger
            # persists (bounded) - a restart never loses the refusal
            # evidence that prevents re-processing a refused candidate.
            "rejected_candidates": dict(
                list(self.rejected_candidates.items())[-1000:]),
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
