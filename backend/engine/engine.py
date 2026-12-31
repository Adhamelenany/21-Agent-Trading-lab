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

v1.5.2-RC-03.2 (spec TIL-v1.5.2-RC032-QVC-03):
- P0-01 QUARANTINE IDEMPOTENCY: the engine consults the persistent
  rejected_candidates ledger AND the permanent quarantine TOMBSTONES at
  the START of classification, BEFORE DQ. A re-delivered quarantined
  event without a NEW revision_id is refused fail-closed as
  quarantined_duplicate (no DQ, no analysis, no re-quarantine); a new,
  distinct revision_id opens the explicit_revision_revalidation path
  ONCE per revision (the attempt chain is preserved - the first refusal
  record is never deleted); a price change alone never reopens a
  quarantined event.
- P0-02 DURABLE QUARANTINE: a quarantine ledger change alone is a named
  save trigger (quarantine_ledger_changed) - the refusal evidence lands
  on disk in the SAME run_cycle() that quarantined the event, without
  any manual save; the journal distinguishes event_quarantined_after_dq
  from quarantine_checkpoint.
- P0-03 ATTEMPT-CONFLICT TRUTH: the feed adapter OWNS the
  attempt_conflict declaration (state/source/attempt ids/payload
  fingerprints) inside bar_meta; the engine passes it through; DQ reads
  the declared state - a missing/unprovable value is UNKNOWN (never
  clear), and conflicted/unknown events FAIL event_acceptance_eligible
  (the new first-class fact) and are quarantined by the barrier -
  bool(None) can never turn absent evidence into 'no conflict'.
- P1-04 TRUTH TABLE: the quarantine barrier keys on
  event_acceptance_eligible (not mark_eligible alone); the contract
  facts and their dependency rules are documented in
  docs/ARCHITECTURE.md (Truth Table) and enforced by tests.
- SCHEMA v8: revision history + permanent tombstones + redelivery
  counters travel with the state (explicit v7->v8 migration).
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
STATE_SCHEMA_VERSION = 9
MIGRATIONS = {
    2: "v2->v9: add last_bar_ts/dq_states/regime_state/latches/processed_events (defaults)",
    3: "v3->v9: add processed_events idempotency ledger (defaults)",
    4: "v4->v9: event ids re-encoded to evt:v2 (lossless, explicit) + "
       "bar_watermarks/event counters/order_seq added (defaults)",
    5: "v5->v9: add last_committed_feed_meta + last_mark_ts (defaults) "
       "[v1.5.2-RC-02: mark barrier + attempt/committed metadata]",
    6: "v6->v9: add rejected_candidates quarantine ledger (defaults) "
       "[RC-03.1 P0-02: post-DQ refusal evidence is persistent]",
    # v1.5.2-RC-03.2 (spec RC032-P0-01 4.3/4.6): schema 8 extends the
    # quarantine ledger with the REVISION HISTORY (seen_revision_ids,
    # attempt/revalidation counters, first/last attempt timestamps) and
    # adds the PERMANENT quarantine tombstones + redelivery counters -
    # the bounded detail ledger may rotate, the tombstones never forget.
    7: "v7->v9: quarantine ledger revision history (defaults for legacy "
       "records) + permanent quarantine tombstones + redelivery "
       "counters (defaults)",
    # v1.7-closure P0-07: schema 9 adds the versioned durable
    # strategy_delivery_outbox (strategy event id -> delivery state +
    # the full engine order content) so a crash between the engine
    # commit and the paper mirror never loses or duplicates an order.
    8: "v8->v9: add versioned strategy_delivery_outbox (defaults empty) "
       "[v1.7 P0-07: durable cross-store strategy delivery]",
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
    # v1.5.2-RC-03.1 (the batch this RC-03.2 closure REPLACES). Its
    # states migrate EXPLICITLY to schema v8: the quarantine ledger
    # records gain their revision-history defaults, the tombstones start
    # empty (v7 had no revision policy - every persisted record's
    # revision_id is seeded into seen_revision_ids by the migration).
    "v1.5.2-rc031-finality-tristate-quarantine-"
    "stop-gate-multiplier-path-a",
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
                               "invalid": 0, "revision": 0,
                               "quarantine_redelivery": 0,
                               "quarantine_revisions": 0}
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
        # v1.5.2-RC-03.2 (spec RC032-P0-01 4.4): PERMANENT quarantine
        # tombstones - when the bounded detail ledger rotates an old
        # record out, the tombstone (event_id -> minimal identity + seen
        # revisions) survives FOREVER, so a rotated-out quarantined event
        # can never silently re-enter the classification path.
        self.quarantine_tombstones = {}
        # RC032-P0-02 5.2: the named durable-quarantine facts.
        self.quarantine_ledger_last_changed_at = None
        self.quarantine_last_reason = None
        self.quarantine_last_event_id = None
        # RC032-P0-01 T09: MANUAL revalidation authorizations - the ONLY
        # non-provider path back into classification, and it requires an
        # operator identity + reason + audit record (rule: no implicit
        # exception is ever created).
        self.manual_revalidations = {}
        # v1.7 P0-07: durable strategy delivery outbox (event_id ->
        # delivery record). Versioned in the persisted state; pending
        # records are never evicted by the bound.
        self.strategy_delivery_outbox = {}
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
                        "invalid": 0, "revision": 0,
                        # v1.5.2-RC-03.2: the quarantine redelivery /
                        # revision counters travel with the state too.
                        "quarantine_redelivery": 0,
                        "quarantine_revisions": 0}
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
            # v1.5.2-RC-03.2 (spec 8.3): the MARK BARRIER facts are
            # decision-state - a restart restores them exactly.
            staged["mark_status"] = st.get("mark_status", "never_marked")
            if staged["mark_status"] not in ("never_marked", "marked",
                                             "held_last_valid"):
                raise ValueError("mark_status is not a known state")
            staged["engine_last_mark_ts"] = st.get("engine_last_mark_ts")
            if staged["engine_last_mark_ts"] is not None:
                _parse_ts_str(str(staged["engine_last_mark_ts"]),
                              "engine_last_mark_ts")
            # v1.5.2-RC-03.1 (spec RC031-P0-02 4.6): the rejected_candidates
            # quarantine ledger travels with the state (evidence must
            # survive a restart - T15). Every record is shape-validated:
            # identity fields, reasons, attempt time, semantics version.
            # Unknown/extra versions refuse the restore (no partial
            # quarantine evidence).
            # v1.5.2-RC-03.2 (spec RC032-P0-01 4.3/4.6 + 19): the record
            # gains its REVISION HISTORY; a v7 record (schema migration)
            # receives SAFE defaults - a legacy record is never re-read as
            # an accepted event and its declared revision_id (if any) is
            # seeded into seen_revision_ids. Non-string revision ids are
            # stringified (never trusted as proof), oversized ones are
            # truncated; the validation is strict - a malformed revision
            # history refuses the WHOLE restore.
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
                rec = dict(rec)   # never mutate the parsed file in place
                rev = rec.get("revision_id")
                if rev is not None and not isinstance(rev, str):
                    rev = str(rev)[:60]
                # RC032: the flat revision_id key is kept ONLY when the
                # record carried it (legacy v7) or it is meaningful - a
                # v8 record without one is restored WITHOUT the injected
                # null key, so the restored ledger is byte-identical to
                # the in-memory one.
                if "revision_id" in rec or rev is not None:
                    rec["revision_id"] = rev
                first = rec.get("first_revision_id")
                rec["first_revision_id"] = (str(first)[:60]
                                            if first is not None else rev)
                last = rec.get("last_revision_id")
                rec["last_revision_id"] = (str(last)[:60]
                                           if last is not None else rev)
                seen = rec.get("seen_revision_ids")
                if seen is None:
                    seen = [rev] if rev else []
                if not isinstance(seen, (list, tuple)):
                    raise ValueError(
                        f"rejected_candidates[{rid}].seen_revision_ids "
                        "must be a list")
                norm_seen = []
                for r in seen:
                    if r is None:
                        continue
                    if not isinstance(r, str):
                        r = str(r)
                    if len(r) > 60:
                        r = r[:60]
                    if r not in norm_seen:
                        norm_seen.append(r)
                rec["seen_revision_ids"] = norm_seen
                rec["attempt_count"] = _finite_int(
                    rec.get("attempt_count", 1),
                    f"rejected_candidates[{rid}].attempt_count")
                rec["revalidation_count"] = _finite_int(
                    rec.get("revalidation_count", 0),
                    f"rejected_candidates[{rid}].revalidation_count")
                if rec.get("last_status") is None:
                    rec["last_status"] = "migrated_v7"
                if rec.get("first_attempt_at") is None:
                    rec["first_attempt_at"] = rec.get("attempt_time")
                if rec.get("last_attempt_at") is None:
                    rec["last_attempt_at"] = rec.get("attempt_time")
                for k in ("first_attempt_at", "last_attempt_at"):
                    if rec.get(k) is not None:
                        _parse_ts_str(str(rec[k]),
                                      f"rejected_candidates[{rid}].{k}")
                norm_rej[str(rid)] = rec
            staged["rejected_candidates"] = norm_rej
            # v1.5.2-RC-03.2 (spec RC032-P0-01 4.4): the PERMANENT
            # tombstones - minimal per-event records that survive the
            # detail-ledger rotation. Shape-validated; a corrupt
            # tombstone refuses the restore (no silent re-admission).
            staged["quarantine_tombstones"] = st.get(
                "quarantine_tombstones", {})
            if not isinstance(staged["quarantine_tombstones"], dict):
                raise ValueError("quarantine_tombstones must be a dict")
            norm_tomb = {}
            for tid, tomb in staged["quarantine_tombstones"].items():
                if not isinstance(tomb, dict):
                    raise ValueError(
                        f"quarantine_tombstones[{tid}] must be a dict")
                if tomb.get("last_status") is None:
                    raise ValueError(
                        f"quarantine_tombstones[{tid}] missing last_status")
                seen_t = tomb.get("seen_revision_ids", [])
                if not isinstance(seen_t, (list, tuple)):
                    raise ValueError(
                        f"quarantine_tombstones[{tid}].seen_revision_ids "
                        "must be a list")
                norm_tomb[str(tid)] = {
                    "last_status": str(tomb["last_status"]),
                    "last_attempt_at": tomb.get("last_attempt_at"),
                    "seen_revision_ids": [str(r)[:60] for r in seen_t
                                          if r is not None]}
            staged["quarantine_tombstones"] = norm_tomb
            # RC032-P0-02: the quarantine TOTAL is persisted (a restart
            # never resets the lifetime refusal counter).
            staged["quarantined_total"] = _finite_int(
                st.get("quarantined_total", 0), "quarantined_total")
            # RC032-P0-01 T09: manual revalidation authorizations -
            # shape-validated (operator/reason/timestamps required,
            # used_at optional-but-typed).
            staged["manual_revalidations"] = st.get(
                "manual_revalidations", {})
            if not isinstance(staged["manual_revalidations"], dict):
                raise ValueError("manual_revalidations must be a dict")
            norm_auth = {}
            for aid, auth in staged["manual_revalidations"].items():
                if not isinstance(auth, dict):
                    raise ValueError(
                        f"manual_revalidations[{aid}] must be a dict")
                if not auth.get("operator") or not auth.get("reason"):
                    raise ValueError(
                        f"manual_revalidations[{aid}] missing "
                        "operator/reason")
                for k in ("authorized_at", "used_at"):
                    if auth.get(k) is not None:
                        _parse_ts_str(str(auth[k]),
                                      f"manual_revalidations[{aid}].{k}")
                norm_auth[str(aid)] = dict(auth)
            staged["manual_revalidations"] = norm_auth
            # v1.7 P0-07: the durable strategy delivery outbox. The
            # persisted form is {"version": 1, "entries": {...}}; a
            # legacy/plain mapping is accepted on read, validated entry
            # by entry and re-emitted in the versioned shape.
            box_raw = st.get("strategy_delivery_outbox",
                             {"version": 1, "entries": {}})
            if isinstance(box_raw, dict) and "entries" in box_raw \
                    and "version" in box_raw:
                if box_raw.get("version") != 1:
                    raise ValueError(
                        "strategy_delivery_outbox.version must be 1")
                box_entries = box_raw.get("entries")
            else:
                box_entries = box_raw
            if box_entries is None:
                box_entries = {}
            if not isinstance(box_entries, dict):
                raise ValueError(
                    "strategy_delivery_outbox must be an object")
            norm_box = {}
            for eid, rec in box_entries.items():
                if not isinstance(rec, dict):
                    raise ValueError(
                        f"strategy_delivery_outbox[{eid}] must be a dict")
                ostate = rec.get("state")
                if ostate not in ("delivery_pending", "delivered",
                                  "rejected", "superseded"):
                    raise ValueError(
                        f"strategy_delivery_outbox[{eid}].state is "
                        f"invalid ({ostate!r})")
                if not rec.get("symbol") or not rec.get("client_order_id"):
                    raise ValueError(
                        f"strategy_delivery_outbox[{eid}] missing "
                        "symbol/client_order_id")
                eo = rec.get("engine_order")
                if eo is not None and not isinstance(eo, dict):
                    raise ValueError(
                        f"strategy_delivery_outbox[{eid}].engine_order "
                        "must be a dict")
                if rec.get("created_at") is not None:
                    _parse_ts_str(str(rec.get("created_at")),
                                  f"strategy_delivery_outbox[{eid}]"
                                  ".created_at")
                nrec = dict(rec)
                nrec["event_id"] = str(rec.get("event_id") or eid)
                nrec["state"] = ostate
                norm_box[str(eid)] = nrec
            staged["strategy_delivery_outbox"] = norm_box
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
        self.mark_status = staged.get("mark_status", "never_marked")
        self.last_mark_ts = staged.get("engine_last_mark_ts")
        self.rejected_candidates = dict(
            staged.get("rejected_candidates", {}))
        # v1.5.2-RC-03.2: tombstones + persisted quarantine total
        self.quarantine_tombstones = dict(
            staged.get("quarantine_tombstones", {}))
        self.quarantined_total = staged.get("quarantined_total", 0)
        self.manual_revalidations = dict(
            staged.get("manual_revalidations", {}))
        self.strategy_delivery_outbox = copy.deepcopy(
            staged.get("strategy_delivery_outbox", {}))
        if self.rejected_candidates:
            last_rec = list(self.rejected_candidates.values())[-1]
            self.quarantine_last_event_id = last_rec.get("event_id")
            self.quarantine_last_reason = ((last_rec.get("reason_codes")
                                            or [None])[0])
            self.quarantine_ledger_last_changed_at = \
                last_rec.get("last_attempt_at") or last_rec.get("attempt_time")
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
            # v1.5.2-RC-03.2 (spec 8.3): the ENGINE mark-barrier facts
            # travel with the state - a restart never mistakes a restored
            # mark state for never_marked.
            "mark_status": self.mark_status,
            "engine_last_mark_ts": self.last_mark_ts,
            # v1.5.2-RC-03.1 (spec RC031-P0-02 4.6): the quarantine ledger
            # persists (bounded) - a restart never loses the refusal
            # evidence that prevents re-processing a refused candidate.
            # v1.5.2-RC-03.2: the tombstones + the total travel too - the
            # bounded ledger may rotate, the tombstones never forget.
            "rejected_candidates": dict(
                list(self.rejected_candidates.items())[-1000:]),
            "quarantine_tombstones": dict(self.quarantine_tombstones),
            "quarantined_total": self.quarantined_total,
            # RC032-P0-01 T09: manual revalidation authorizations travel
            # with the state (an authorization survives a restart).
            "manual_revalidations": dict(self.manual_revalidations),
            # v1.7 P0-07: the durable strategy delivery outbox (explicit
            # versioned envelope) travels with the engine state.
            "strategy_delivery_outbox": {
                "version": 1,
                "entries": copy.deepcopy(self.strategy_delivery_outbox)},
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }

    def save_state(self, reason="periodic"):
        """v1.5.1 (spec P1-01): atomic snapshot + a journal checkpoint
        event. Called every 20 cycles AND after any fill/close/flip or
        breaker change (checkpoint_on_change), AND immediately when the
        pending-order queue or the candle guard changed (queue persistence
        - a crash right after queueing must never lose the order), and at
        shutdown.

        v1.5.2 (spec 2.3): returns True/False. A FAILED save sets
        durable_commit_pending (entries blocked until a snapshot lands);
        a SUCCESSFUL save clears it (the in-memory committed state is now
        durably consistent). A checkpoint is journaled ONLY after the
        atomic swap actually succeeded."""
        path = self._state_file
        if not path:
            return True
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self._save_dict(), f, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic swap
            self.last_persist_error = None
            self.durable_commit_pending = False
            # FIC-05: the DURABLE commit moment is a first-class fact.
            self.last_durable_commit_ts = datetime.now(timezone.utc).isoformat()
            self.journal("checkpoint", {"reason": reason})
            return True
        except (OSError, TypeError, ValueError) as exc:
            # FIC-05 7.3: a SERIALIZATION failure (TypeError/ValueError
            # inside json.dump) is a SAVE FAILURE exactly like os.replace
            # failing - it latches durable_commit_pending and is visible
            # in health; it never leaves the flag in a wrong state.
            self.last_persist_error = f"{type(exc).__name__}: {exc}"
            self.durable_commit_pending = True
            self.journal("checkpoint_failed",
                         {"reason": reason,
                          "error": f"{type(exc).__name__}: {exc}"[:200]})
            return False

    # ---------------- safety gates ----------------

    def clear_safe_mode(self, operator="unknown", reason="not given"):
        """v1.5.1 (spec P0-06): the ONLY way out of SAFE mode after a
        failed restore - an explicit, logged, operator action. The engine
        never silently resets the portfolio and keeps trading."""
        self.journal("safe_mode_override", {"operator": operator,
                                            "reason": reason})
        self.state_restored_ok = True
        self.restore_note = (f"SAFE mode cleared by {operator}: {reason}")

    def manual_revalidate(self, event_id, operator, reason):
        """v1.5.2-RC-03.2 (spec RC032-P0-01 rule 4.2.9 / T09): authorize
        ONE manual re-evaluation of a quarantined event WITHOUT a
        provider revision id. Requires BOTH a non-empty operator identity
        AND a non-empty reason; both land in the audit journal and in the
        persisted authorization record. The authorization is single-use:
        the NEXT delivery of this exact event id passes classification
        once, and the consumption is journaled. Nothing else changes -
        the event still has to pass DQ, the barrier and every gate."""
        if not isinstance(operator, str) or not operator.strip() \
                or operator.strip().lower() == "unknown":
            raise ValueError("manual revalidation requires a named operator")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("manual revalidation requires an explicit reason")
        known = (event_id in self.rejected_candidates
                 or event_id in self.quarantine_tombstones)
        if not known:
            raise ValueError(f"event {event_id} is not quarantined - nothing "
                             "to revalidate")
        now = datetime.now(timezone.utc).isoformat()
        auth = {"operator": operator.strip()[:60],
                "reason": reason.strip()[:200],
                "authorized_at": now, "used_at": None}
        self.manual_revalidations[event_id] = auth
        self.journal("manual_revalidation_authorized", {
            "event_id": event_id, "operator": auth["operator"],
            "reason": auth["reason"], "authorized_at": now,
            "single_use": True})
        return dict(auth)

    @property
    def entries_allowed(self):
        """P0-06/P0-08 + v1.5.2 (spec 2.3): entries need a safe restore,
        no fault latch, AND a durably persisted state - a cycle that
        committed in memory while the snapshot failed (durable-commit-
        pending) must not add exposure on top of a state that is not
        provably on disk. Reduce/close stay allowed."""
        return (self.state_restored_ok and not self.execution_fault_latch
                and not self.durable_commit_pending)

    # ---------------- engine loop ----------------

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol.

        v1.5: candles fetched once, MTM before decisions, candle guard,
        two-phase cycle. v1.5.1: batch MTM after fills, restore/execution
        gates seeded into every context.

        v1.5.2 (spec P0-08): EVERY cycle is a bounded TRANSACTION with
        exactly one outcome (2.2):
        - COMMITTED: all stages ran, the portfolio invariants held, the
          events were registered in the idempotency ledger, the state was
          saved (or durable_commit_pending latched the entries);
        - ABORTED: any PRE-COMMIT exception rolls the WHOLE transaction
          back - the candle guard, the watermarks, the feed/simulator
          state + frames, the portfolio (incl. the one-equity-point
          guard), the aggregator votes, the ledger, the pending queue,
          the fill/order id sequences, the DQ states, the regime
          hysteresis and the FULL bus histories - so the same market
          event is re-processed exactly once on the next attempt
          (T110-T115). There is no silent third state where some symbols
          filled while the guard does not reflect it.

        FIC-05 7.2: the transaction has DECLARED phases (BEGIN/COLLECT/
        PROCESS/VALIDATE/PREPARE_COMMIT in _cycle_body, then
        DURABLE_COMMIT = the atomic save, then PUBLISH/OBSERVE). The
        commit boundary is the moment the cycle's events are registered
        in the ledger (engine._txn_committed = True):
        - any failure BEFORE it -> full rollback + cycle_aborted record;
        - any failure AFTER it (save failure -> durable_commit_pending;
          monitor/report/observer failure -> post_commit_observation_error)
          NEVER rolls the committed state back - memory and disk cannot
          be diverged by a monitoring-layer bug (7.1)."""
        with self._lock:
            # v1.5.2-RC-02 (spec P1-05 10.2): the no-unauthorized-
            # subscriber invariant is ENFORCED at cycle start - an
            # external subscriber registered before the transaction would
            # observe events of a cycle that may be aborted. The cycle is
            # REFUSED here, before ANY mutation (no counters, no snapshot,
            # no transaction state change).
            if self.bus.has_unauthorized_subscribers():
                self.bus_guard_refusals += 1
                topics = [t for t, h in self.bus._subs.items()
                          if h and t not in self.bus.allowed_internal_subscribers]
                self.journal("bus_guard_refusal", {
                    "topics": topics,
                    "reason": "unauthorized event-bus subscribers - cycle "
                              "refused before any mutation (spec P1-05)"})
                raise RuntimeError(
                    "cycle refused: unauthorized event-bus subscribers on "
                    f"topics {topics} - declare them in "
                    "bus.allowed_internal_subscribers or remove them "
                    "(spec P1-05; the full Outbox is mandatory before any "
                    "external integration)")
            import uuid
            self.cycle_attempts_total += 1
            self.last_transaction_id = (
                f"txn-{self.cycle + 1}-"
                f"{uuid.uuid4().hex[:8]}")
            self.cycle_transaction_status = "in_progress"
            self._txn_committed = False
            # FIC-04 6.4 (limited alternative path): no subscriber may be
            # registered DURING the transaction - the bus histories are
            # snapshotted/restored by content, and an external subscriber
            # invoked before commit would be an unrollback-able effect.
            self.bus.transaction_active = True
            snap = self._txn_snapshot()
            try:
                self._cycle_body()
            except Exception as exc:
                if self._txn_committed:
                    # POST-COMMIT failure: the cycle's decision stands.
                    self.cycle_transaction_status = "committed"
                    # v1.5.2-RC-02 (spec P1-01): the cycle DID commit - the
                    # observation failure is post-commit only.
                    self.last_attempt_status = {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "transaction_id": self.last_transaction_id,
                        "status": "committed",
                        "post_commit_error": f"{type(exc).__name__}: {exc}"[:160]}
                    self.post_commit_errors_total += 1
                    self.journal("post_commit_observation_error", {
                        "cycle": self.cycle,
                        "transaction_id": self.last_transaction_id,
                        "stage": "observe/publish",
                        "error": f"{type(exc).__name__}: {exc}"[:200],
                        "rolled_back": False})
                    self.bus.transaction_active = False
                    return          # decision unchanged, nothing re-raised
                attempted = snap["cycle"] + 1
                self._txn_rollback(snap)
                self.cycle_aborts_total += 1
                self.cycle_transaction_status = "aborted"
                # v1.5.2-RC-02 (spec P1-01): the attempt status is ABORTED
                # - the attempt metadata stays attempt-only telemetry.
                self.last_attempt_status = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "transaction_id": self.last_transaction_id,
                    "status": "aborted",
                    "error": f"{type(exc).__name__}: {exc}"[:160]}
                self.last_abort = {
                    "cycle": attempted, "ts": datetime.now(timezone.utc).isoformat(),
                    "error": f"{type(exc).__name__}: {exc}"[:200]}
                self.journal("cycle_aborted", {
                    "cycle_attempted": attempted,
                    "transaction_id": self.last_transaction_id,
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                    "rolled_back": True,
                    "rollback_scope": ("engine counters, candle guard, "
                                       "watermarks, portfolio, ledger, "
                                       "pending queue, fill/order ids, "
                                       "feed+frames+simulator, DQ states, "
                                       "regime hysteresis, aggregator votes, "
                                       "bus histories (full content)")})
                self.bus.transaction_active = False
                # FIC-05 7.3: a durable-commit-pending state retries the
                # save on a controlled cadence - an aborted cycle must not
                # starve it (the rolled-back state IS the last committed
                # state, so persisting it is safe).
                if self.durable_commit_pending:
                    self.save_state("durable_commit_retry_after_abort")
                raise
            self.bus.transaction_active = False
            self.cycle_transaction_status = "committed"
            # v1.5.2-RC-02 (spec P1-01): the attempt became a COMMIT.
            self.last_attempt_status = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "transaction_id": self.last_transaction_id,
                "status": "committed"}

    # ---------------- cycle transaction (spec P0-08) ----------------

    def _txn_snapshot(self):
        """Capture EVERY mutable state a cycle can change (spec FIC-04:
        the transaction participant inventory). Audited against the
        actual agents: engine counters + guard + watermarks + idempotency
        ledger + event counters + latches, portfolio (cash/positions/
        ledger/peak/last_price/breaker/trade seq/equity curve AND the
        one-equity-point guard _last_eq_key), execution (pending + fill
        seq AND order seq), data feed (last_final_ts + frames + simulator
        price/drift/RNG/bars), aggregator votes, data-quality states
        (incl. calendar trust and audit trail), regime hysteresis, and
        the FULL CONTENT of the bus histories - never just their lengths
        (a deque(maxlen) that rotates during the cycle loses the popped
        element, so a length-based rollback restores the wrong content).
        BaseAgent telemetry (status/last_output/runs/...) is deliberately
        NOT part of the committed transaction: it is ATTEMPT telemetry
        (FIC-13) - it records the last attempt including failures and is
        labelled as such in BaseAgent.snapshot(), never shown as the
        committed decision state."""
        a = self.agents
        pf, ex = a["portfolio"], a["execution"]
        feed, dq, rg = a["data_feed"], a["data_quality"], a["regime"]
        sim_state = {}
        if getattr(feed, "sim", None) is not None:
            for sym, st in feed.sim.state.items():
                sim_state[sym] = {
                    "price": st["price"], "drift": st["drift"],
                    "rng_state": copy.deepcopy(
                        st["rng"].bit_generator.state),
                    "bars": st["bars"].copy(),
                }
        return {
            "cycle": self.cycle, "cycles_run": self.cycles_run,
            "cycles_skipped": self.cycles_skipped,
            "last_bar_ts": dict(self.last_bar_ts),
            "processed_events": dict(self.processed_events),
            "bar_watermarks": dict(self.bar_watermarks),
            "event_counters": dict(self.event_counters),
            "execution_fault_latch": self.execution_fault_latch,
            "dq_severity_prev": dict(getattr(self, "_dq_severity_prev", {})),
            "pf_cash": pf.cash, "pf_peak": pf.peak_equity,
            "pf_breaker": pf.breaker_tripped,
            "pf_trade_seq": pf._trade_seq,
            "pf_last_eq_key": pf._last_eq_key,
            "pf_positions": copy.deepcopy(pf.positions),
            "pf_trades": list(pf.trades),
            "pf_last_price": dict(pf.last_price),
            "pf_equity_curve": list(pf.equity_curve),
            "ex_pending": copy.deepcopy(ex.pending),
            "ex_fill_seq": ex.fill_seq,
            "ex_order_seq": ex.order_seq,
            # FIC-04: the feed's RAW frames (mutated by every live
            # process() call) - an aborted cycle must not leave a frame
            # of an aborted candle presented as committed data.
            "feed_frames": {s: df.copy() for s, df in feed.frames.items()},
            "feed_last_final_ts": dict(feed.last_final_ts),
            "sim_state": sim_state,
            # FIC-04: the aggregator's per-symbol consensus votes
            "agg_by_symbol": copy.deepcopy(a["aggregator"].by_symbol),
            "dq_states": {s: st.to_dict() for s, st in dq.states.items()},
            "regime_state": copy.deepcopy(rg._state),
            # FIC-04 6.4: FULL bus history CONTENT (not lengths)
            "bus_hist": {t: list(d) for t, d in self.bus.history.items()},
            # v1.5.2-RC-02 (spec P1-01 + 5.3 F): the COMMITTED feed
            # metadata and the mark-barrier facts participate in the
            # transaction - an aborted cycle leaves no partial metadata
            # or mark timestamp behind.
            "last_committed_feed_meta": copy.deepcopy(
                self.last_committed_feed_meta),
            "pf_last_mark_ts": dict(pf.last_mark_ts),
            "mark_status": self.mark_status,
            "last_mark_ts": self.last_mark_ts,
            # v1.5.2-RC-03.1: the quarantine ledger participates in the
            # transaction - an aborted cycle leaves no quarantine record.
            "rejected_candidates": copy.deepcopy(self.rejected_candidates),
            "quarantined_total": self.quarantined_total,
            # v1.5.2-RC-03.2: the tombstones and the durable-quarantine
            # facts participate too (an abort leaves no tombstone trace).
            "quarantine_tombstones": copy.deepcopy(
                self.quarantine_tombstones),
            "quarantine_ledger_last_changed_at":
                self.quarantine_ledger_last_changed_at,
            "quarantine_last_reason": self.quarantine_last_reason,
            "quarantine_last_event_id": self.quarantine_last_event_id,
            "manual_revalidations": copy.deepcopy(
                self.manual_revalidations),
            "strategy_delivery_outbox": copy.deepcopy(
                self.strategy_delivery_outbox),
        }

    def _txn_rollback(self, snap):
        """Restore EVERYTHING the snapshot captured - the aborted cycle
        leaves no partial financial trace (T110/T111)."""
        a = self.agents
        pf, ex = a["portfolio"], a["execution"]
        feed, dq, rg = a["data_feed"], a["data_quality"], a["regime"]
        self.cycle = snap["cycle"]
        self.cycles_run = snap["cycles_run"]
        self.cycles_skipped = snap["cycles_skipped"]
        self.last_bar_ts = dict(snap["last_bar_ts"])
        self.processed_events = dict(snap["processed_events"])
        self.bar_watermarks = dict(snap["bar_watermarks"])
        self.event_counters = dict(snap["event_counters"])
        self.execution_fault_latch = snap["execution_fault_latch"]
        self._dq_severity_prev = dict(snap["dq_severity_prev"])
        pf.cash = snap["pf_cash"]
        pf.peak_equity = snap["pf_peak"]
        pf.breaker_tripped = snap["pf_breaker"]
        pf._trade_seq = snap["pf_trade_seq"]
        pf._last_eq_key = snap["pf_last_eq_key"]
        pf.positions = copy.deepcopy(snap["pf_positions"])
        pf.trades = list(snap["pf_trades"])
        pf.last_price = dict(snap["pf_last_price"])
        pf.equity_curve = list(snap["pf_equity_curve"])
        ex.pending = copy.deepcopy(snap["ex_pending"])
        ex.fill_seq = snap["ex_fill_seq"]
        ex.order_seq = snap["ex_order_seq"]
        feed.frames = {s: df.copy() for s, df in snap["feed_frames"].items()}
        feed.last_final_ts = dict(snap["feed_last_final_ts"])
        if getattr(feed, "sim", None) is not None and snap["sim_state"]:
            for sym, sst in snap["sim_state"].items():
                st = feed.sim.state.get(sym)
                if st is None:
                    continue
                st["price"] = sst["price"]
                st["drift"] = sst["drift"]
                st["rng"].bit_generator.state = copy.deepcopy(sst["rng_state"])
                st["bars"] = sst["bars"].copy()
        a["aggregator"].by_symbol = copy.deepcopy(snap["agg_by_symbol"])
        from .contracts import DataQualityState
        dq.states = {s: DataQualityState.from_dict(d)
                     for s, d in snap["dq_states"].items()}
        rg._state = copy.deepcopy(snap["regime_state"])
        # bus histories (FIC-04 6.4): restore the FULL CONTENT of every
        # topic - a deque(maxlen) rotated during the cycle cannot be
        # repaired by popping to a remembered length.
        for t in list(self.bus.history.keys()):
            self.bus.history[t].clear()
        for t, items in snap["bus_hist"].items():
            self.bus.history[t].clear()
            self.bus.history[t].extend(items)
        # v1.5.2-RC-02 (spec P1-01): the committed feed metadata and the
        # mark-barrier facts roll back with everything else.
        self.last_committed_feed_meta = copy.deepcopy(
            snap["last_committed_feed_meta"])
        pf.last_mark_ts = dict(snap["pf_last_mark_ts"])
        self.mark_status = snap["mark_status"]
        self.last_mark_ts = snap["last_mark_ts"]
        self.rejected_candidates = copy.deepcopy(
            snap.get("rejected_candidates", {}))
        self.quarantined_total = snap.get("quarantined_total", 0)
        # v1.5.2-RC-03.2: tombstones + durable-quarantine facts roll back
        # with everything else.
        self.quarantine_tombstones = copy.deepcopy(
            snap.get("quarantine_tombstones", {}))
        self.quarantine_ledger_last_changed_at = snap.get(
            "quarantine_ledger_last_changed_at")
        self.quarantine_last_reason = snap.get("quarantine_last_reason")
        self.quarantine_last_event_id = snap.get("quarantine_last_event_id")
        self.manual_revalidations = copy.deepcopy(
            snap.get("manual_revalidations", {}))
        self.strategy_delivery_outbox = copy.deepcopy(
            snap.get("strategy_delivery_outbox", {}))

    def _check_cycle_invariants(self):
        """v1.5.2 (spec 2.3 step 4): the final consistency check BEFORE
        commit - a cycle that would commit a non-finite portfolio value
        is aborted, never persisted."""
        pf = self.agents["portfolio"]
        if not math.isfinite(pf.cash):
            raise RuntimeError(f"cycle invariant: non-finite cash {pf.cash!r}")
        for s, p in pf.positions.items():
            for k in ("qty", "avg"):
                v = float(p.get(k, 0.0) or 0.0)
                if not math.isfinite(v):
                    raise RuntimeError(
                        f"cycle invariant: non-finite {k} for {s} ({v!r})")
        for t in pf.trades[-10:]:
            v = float(t.get("price", 0.0) or 0.0)
            if not math.isfinite(v):
                raise RuntimeError(
                    f"cycle invariant: non-finite ledger price ({v!r})")
        eq = pf.equity_value()
        if not math.isfinite(eq):
            raise RuntimeError(f"cycle invariant: non-finite equity {eq!r}")

    def _finality_of(self, feed_meta):
        """v1.5.2-RC-03.1 (spec RC031-P0-01 3.2): the engine-level finality
        tri-state for the candidate's metadata envelope. Returns
        (finality, source_note).

        - explicit True   -> final (declared by the metadata producer);
        - explicit False  -> provisional (declared incomplete);
        - missing/None/any other value -> unknown.

        The SINGLE declared exception: config.execution_mode == "replay"
        with a historical source - the DECLARED replay contract states
        that every loaded record is a complete closed candle (spec rule
        5: the exception is a documented contract, not a guess). It is
        the CONFIG's declared mode that unlocks it, never a missing
        is_final field alone, and never the legacy per-context flag.
        """
        finality = _classify_finality(feed_meta.get("is_final"))
        if finality != _FINALITY_UNKNOWN:
            return finality, "metadata"
        if self.config.execution_mode == "replay":
            # DECLARED replay: the historical source and its documented
            # contract guarantee every loaded record is a COMPLETE
            # candle - the finality exception is the replay contract
            # itself (spec RC031-P0-01 3.2 rule 5), journaled as such.
            return _FINALITY_FINAL, "declared_replay_contract"
        return _FINALITY_UNKNOWN, None

    def _quarantine_candidate(self, sym, ts, timeframe, eid, revision_id,
                              reason_codes, finality, source, now,
                              revalidated=False):
        """v1.5.2-RC-03.1 (spec RC031-P0-02 4.3): ONE atomic refusal of a
        candidate that DQ rejected AFTER the engine classification. The
        caller has already restored last_bar_ts/bar_watermarks and the
        counters; this records the PERMANENT quarantine evidence.

        v1.5.2-RC-03.2 (spec RC032-P0-01 4.3): the record is the FULL
        revision-history model - first/last revision ids, the
        seen_revision_ids chain, attempt/revalidation counters, first/
        last attempt timestamps, last_status and the reason codes. A
        REVALIDATED event (explicit new revision) updates the SAME
        record - the first refusal is never deleted (rule 7). When the
        bounded ledger rotates an old record out, a PERMANENT tombstone
        keeps the event id blocked forever (rule 4.4).

        Side effects:
        - a bounded ledger entry (rejected_candidates, schema v8) with
          the full model above;
        - a journal record (event_quarantined_after_dq);
        - the per-symbol health rejection record (status quarantined_*).
        The event id is NEVER added to processed_events (4.4: a refused
        candidate is not a processed commercial event)."""
        rec = self.rejected_candidates.get(eid)
        rev = (str(revision_id)[:60] if revision_id else None)
        if rec is None:
            rec = {"symbol": sym, "timeframe": timeframe, "ts": ts,
                   "event_id": eid,
                   "first_revision_id": rev, "last_revision_id": rev,
                   "seen_revision_ids": ([rev] if rev else []),
                   "attempt_count": 1, "revalidation_count": 0,
                   "last_status": ("revalidated_refused" if revalidated
                                   else "quarantined_stale"),
                   "reason_codes": list(reason_codes or []),
                   "first_attempt_at": now, "last_attempt_at": now,
                   "source": source, "finality": finality,
                   "semantics_version": SEMANTICS_VERSION}
            self.rejected_candidates[eid] = rec
        else:
            # existing record: preserve the attempt chain, update the
            # latest facts (spec 4.2 rule 7 - the first refusal record
            # is NEVER deleted when a revision arrives).
            # RC032: when the quarantine GATE already recorded this
            # revalidation attempt (last_status
            # explicit_revision_revalidation, stamped THIS attempt), the
            # counters are NOT incremented a second time - the gate is
            # the single counter of record for the revision path.
            gate_counted = (revalidated
                            and rec.get("last_status")
                            == "explicit_revision_revalidation")
            if not gate_counted:
                rec["attempt_count"] = int(rec.get("attempt_count", 1)) + 1
                if rec.get("first_revision_id") is None and rev:
                    rec["first_revision_id"] = rev
                rec["last_revision_id"] = rev or rec.get("last_revision_id")
                if rev and rev not in rec.setdefault("seen_revision_ids",
                                                     []):
                    rec["seen_revision_ids"].append(rev)
                if revalidated:
                    rec["revalidation_count"] = \
                        int(rec.get("revalidation_count", 0)) + 1
            rec["last_status"] = ("revalidated_refused" if revalidated
                                  else "quarantined_stale")
            rec["reason_codes"] = list(reason_codes or
                                       rec.get("reason_codes") or [])
            rec["last_attempt_at"] = now
            rec["source"] = source
            rec["finality"] = finality
            rec["semantics_version"] = SEMANTICS_VERSION
        # bounded detail ledger: the OLDEST record rotates into a
        # PERMANENT tombstone (spec 4.4 option 1) - rotation can never
        # allow the silent re-processing of a refused event.
        while len(self.rejected_candidates) > 1000:
            oldest_id = next(iter(self.rejected_candidates))
            oldest = self.rejected_candidates.pop(oldest_id)
            self.quarantine_tombstones.setdefault(oldest_id, {
                "last_status": oldest.get("last_status"),
                "last_attempt_at": oldest.get("last_attempt_at"),
                "seen_revision_ids": list(
                    oldest.get("seen_revision_ids") or [])})
        self.quarantined_total += 1
        self.quarantine_ledger_last_changed_at = now
        self.quarantine_last_reason = (reason_codes or
                                       ["post_dq_refusal"])[0]
        self.quarantine_last_event_id = eid
        primary = (reason_codes or ["post_dq_refusal"])[0]
        self.journal("event_quarantined_after_dq", {
            "symbol": sym, "timeframe": timeframe, "ts": ts,
            "event_id": eid,
            "revision_id": rev,
            "seen_revision_ids": list(rec["seen_revision_ids"]),
            "attempt_count": rec["attempt_count"],
            "revalidation_count": rec["revalidation_count"],
            "revalidated": bool(revalidated),
            "reason_codes": rec["reason_codes"],
            "source": source, "finality": finality,
            "committed": False,
            "rollback": ("guard/watermark/counters restored; the event "
                         "is NOT in processed_events (RC031-P0-02)"),
            "reason": primary})
        self.last_rejections[sym] = {
            "status": f"quarantined_{primary}", "ts": ts,
            "timeframe": timeframe, "event_id": eid,
            "reason_codes": rec["reason_codes"], "at": now}
        return rec

    def _quarantine_gate(self, sym, ts, timeframe, eid, revision_id, now):
        """v1.5.2-RC-03.2 (spec RC032-P0-01 4.2): the QUARANTINE IDEMPOTENCY
        gate - consulted at the START of classification, BEFORE DQ, for
        any event id that was previously quarantined (ledger OR
        tombstone).

        Returns one of:
        - {"action": "pass"}                never-quarantined event
        - {"action": "refuse", ...}         re-delivery, refused fail-closed
        - {"action": "pass", "revalidated": True}   explicit new revision

        Policy (spec 4.2):
        1. a single-use MANUAL revalidation authorization (operator +
           reason + audit) lets ONE delivery back into classification;
        2. no revision id -> quarantined_duplicate (rule 5: no implicit
           exception, a price change alone is never a new revision);
        3. an already-seen revision id -> quarantined_revision_duplicate;
        4. a NEW distinct revision id -> explicit_revision_revalidation,
           ONCE per revision, attempt chain preserved (rules 3/7).
        """
        if eid not in self.rejected_candidates \
                and eid not in self.quarantine_tombstones:
            return {"action": "pass"}
        auth = self.manual_revalidations.get(eid)
        if auth is not None and auth.get("used_at") is None:
            # T09: consume the single-use manual authorization (journaled)
            auth["used_at"] = now
            self.journal("manual_revalidation_consumed", {
                "event_id": eid, "operator": auth["operator"],
                "reason": auth["reason"],
                "authorized_at": auth["authorized_at"],
                "consumed_at": now})
            return {"action": "pass", "revalidated": True}
        qrec = self.rejected_candidates.get(eid)
        tomb = self.quarantine_tombstones.get(eid)
        seen = set((qrec or {}).get("seen_revision_ids") or []) | \
            set((tomb or {}).get("seen_revision_ids") or [])
        rev = (str(revision_id)[:60] if revision_id else None)
        if not rev:
            return {"action": "refuse", "status": "quarantined_duplicate",
                    "ledger_status": "redelivery_refused",
                    "reason_codes": ["quarantined_no_revision_id"],
                    "reason": ("a quarantined event was re-presented "
                               "without a new revision id - refused "
                               "fail-closed BEFORE DQ (RC032-P0-01)"),
                    "revision_id": None}
        if rev in seen:
            return {"action": "refuse",
                    "status": "quarantined_revision_duplicate",
                    "ledger_status": "revision_duplicate_refused",
                    "reason_codes": ["quarantined_revision_duplicate"],
                    "reason": ("a quarantined event was re-presented with "
                               "an already-seen revision id - refused "
                               "fail-closed BEFORE DQ (RC032-P0-01)"),
                    "revision_id": rev}
        # explicit_revision_revalidation: preserve the attempt chain.
        if qrec is None:
            qrec = {"symbol": sym, "timeframe": timeframe,
                    "ts": ts, "event_id": eid,
                    "first_revision_id": rev, "last_revision_id": rev,
                    "seen_revision_ids": [rev],
                    "attempt_count": int(
                        (tomb or {}).get("attempt_count", 1) or 1) + 1,
                    "revalidation_count": 1,
                    "last_status": "explicit_revision_revalidation",
                    "reason_codes": [],
                    "first_attempt_at": (tomb or {}).get(
                        "last_attempt_at") or now,
                    "last_attempt_at": now,
                    "source": (self.last_feed_meta.get(sym, {})
                               or {}).get("source"),
                    "finality": None,
                    "semantics_version": SEMANTICS_VERSION}
            self.rejected_candidates[eid] = qrec
        else:
            qrec["attempt_count"] = int(qrec.get("attempt_count", 1)) + 1
            qrec["revalidation_count"] = \
                int(qrec.get("revalidation_count", 0)) + 1
            qrec["last_revision_id"] = rev
            if rev not in qrec.setdefault("seen_revision_ids", []):
                qrec["seen_revision_ids"].append(rev)
            qrec["last_status"] = "explicit_revision_revalidation"
            qrec["last_attempt_at"] = now
        self.quarantine_ledger_last_changed_at = now
        self.quarantine_last_event_id = eid
        self.quarantine_last_reason = "explicit_revision_revalidation"
        return {"action": "pass", "revalidated": True}

    def _price_integrity(self, df, sym, timeframe, meta):
        """v1.5.2-RC-02 (spec 5.3 Phase D + 5.2 rules 1-9): the ENGINE-LEVEL
        price-integrity gate on the NEW candidate event's last row -
        BEFORE the mark barrier, the fill phase and any decision. Returns
        (ok, reason). Volume absence is deliberately NOT a price fault
        (spec 5.3 D: missing volume restricts the Volume Agent, it never
        corrupts a valid price)."""
        import pandas as _pd
        if df is None or len(df) == 0:
            return False, "empty_frame"
        for k in ("open", "high", "low", "close"):
            if k not in df.columns:
                return False, f"missing_column:{k}"
        row = df.iloc[-1]
        vals = {}
        for k in ("open", "high", "low", "close"):
            v = row[k]
            try:
                f = float(v)
            except (TypeError, ValueError):
                return False, f"unparseable_{k}"
            if _pd.isna(v) or not math.isfinite(f):
                return False, f"non_finite_{k}"
            if f <= 0:
                return False, f"non_positive_{k}"
            vals[k] = f
        if vals["high"] < max(vals["open"], vals["close"]) \
                or vals["low"] > min(vals["open"], vals["close"]) \
                or vals["high"] < vals["low"]:
            return False, "ohlc_relation_violation"
        # spec 5.2 rule 8: the source/symbol/timeframe identity must match
        # the settings contract - a declared mismatch refuses the event.
        m_sym = meta.get("symbol")
        m_tf = meta.get("timeframe")
        if m_sym is not None and str(m_sym) != str(sym):
            return False, f"meta_symbol_mismatch ({m_sym}!={sym})"
        if m_tf is not None and str(m_tf) != str(timeframe):
            return False, f"meta_timeframe_mismatch ({m_tf}!={timeframe})"
        return True, "ok"

    def _cycle_body(self):
        self.cycle += 1
        now = datetime.now(timezone.utc).isoformat()
        pf = self.agents["portfolio"]
        feed = self.agents["data_feed"]

        # 1) fetch/step the feed ONCE per symbol per cycle.
        #    v1.5.2-RC-02 (spec 5.3 Phase B): this is the COLLECT RAW FEED
        #    phase - the frame, the metadata and the candidate timestamp
        #    land in the ATTEMPT records only. portfolio.last_price and
        #    peak_equity are NOT touched here, and the attempt metadata is
        #    never published to Health as committed data.
        bars_by_sym, ts_by_sym = {}, {}
        # RC031-P0-02 4.3: the feed's finality tracker is an acceptance
        # indicator mutated during the COLLECT phase (the feed agent runs
        # just below) - snapshot it BEFORE the feed runs so a post-DQ
        # quarantine can restore it exactly.
        final_ts_before = dict(self.agents["data_feed"].last_final_ts)
        for sym in self.config.symbols:
            fctx = {"agents": self.agents, "cycle": self.cycle,
                    "symbol": sym, "time": now}
            out = feed.run(fctx)
            df = fctx.get("bars")
            # FIC-01 REVISION detection: the envelope's revision_id (when
            # the provider declares one) travels with the feed output.
            meta = (out or {}).get("bar_meta") or {}
            self.last_feed_meta[sym] = meta
            # v1.5.2-RC-02 (spec P1-01): the ATTEMPT record - labelled
            # attempt telemetry, never shown as the last committed feed.
            self.last_attempt_feed_meta[sym] = {
                "meta": meta,
                "transaction_id": self.last_transaction_id,
                "attempt_ts": now}
            if df is None or len(df) == 0:
                continue
            bars_by_sym[sym] = df
            # the feed reports the last FINAL-bar timestamp (never a
            # positional index) - this is the candle guard's key
            raw_ts = out.get("last_bar_ts") if isinstance(out, dict) else None
            ts_by_sym[sym] = raw_ts or (str(df.index[-1]) if len(df.index) else str(len(df)))

        # 2) v1.5.2-RC-02 (spec P0-01): THE EARLY MARK-TO-MARKET IS REMOVED.
        #    The v1.5.2 cycle marked the portfolio from the RAW last closes
        #    BEFORE classifying the events - a candle about to be rejected
        #    as duplicate/late/revision/invalid had ALREADY moved
        #    last_price, equity_value, peak_equity, the drawdown measure
        #    and the breaker inputs of every other symbol. No unclassified
        #    price reaches the portfolio in this batch: the only
        #    mark_to_market call is the SYNCHRONIZED MARK BARRIER below
        #    (Phase F), fed exclusively by mark-eligible accepted events.
        #    The baselines are captured before any mutation (spec P0-02).
        pending_before = json.dumps(self.agents["execution"].pending,
                                    sort_keys=True, default=str)
        guard_before = json.dumps(self.last_bar_ts,
                                  sort_keys=True, default=str)
        # RC032-P0-02 5.2: the quarantine ledger fingerprint BEFORE the
        # cycle - a change is an independent durable-save trigger.
        quarantine_before = json.dumps(
            [self.rejected_candidates, self.quarantined_total],
            sort_keys=True, default=str)
        trades_before = len(pf.trades)
        breaker_before = pf.breaker_tripped

        # 3) candle guard + idempotency + WATERMARK ordering + event
        #    classification (FIC-01/02, spec 3.2): every candle is first
        #    NORMALISED to an aware UTC stamp, then classified into
        #    NEW | DUPLICATE | LATE | REVISION | INVALID. The watermark
        #    per (symbol, timeframe) is the LONG-TERM ordering barrier -
        #    unlike the bounded processed_events ledger it never forgets,
        #    so a late candle re-arriving after ledger rotation is still
        #    rejected (it never reaches Risk/Execution, never touches
        #    last_bar_ts/watermark, and is counted + journaled).
        timeframe = f"{self.config.bar_minutes:g}m"
        fresh = {}
        event_ids = {}
        # v1.5.2-RC-03.1 (spec RC031-P0-02): the PRE-ATTEMPT classification
        # snapshot per symbol - the values last_bar_ts / bar_watermarks had
        # BEFORE this candidate was staged. A post-DQ quarantine restores
        # them EXACTLY (T10/T11).
        attempt_prev = {}
        for sym in self.config.symbols:
            if sym not in bars_by_sym:
                continue
            raw_ts = ts_by_sym[sym]
            try:
                # FIC-01 3.3.2: normalise BEFORE identity/comparison - a
                # naive and an aware stamp of the same moment produce ONE
                # identity; an unparseable stamp is INVALID, never trusted.
                ts = _iso_utc(raw_ts)
            except (ValueError, TypeError) as exc:
                self.event_counters["invalid"] += 1
                self.journal("event_invalid", {
                    "symbol": sym, "timeframe": timeframe,
                    "raw_ts": str(raw_ts)[:40],
                    "reason": f"unparseable timestamp: {exc}"[:160]})
                continue
            eid = _event_id(sym, ts, timeframe)
            wm_key = f"{sym}|{timeframe}"
            wm = self.bar_watermarks.get(wm_key)
            feed_meta = self.last_feed_meta.get(sym, {})
            revision_id = ((feed_meta.get("finality") or {}).get("revision_id")
                           or feed_meta.get("revision_id"))
            if eid in self.processed_events or ts == self.last_bar_ts.get(sym) \
                    or ts == wm:
                # FIC-01 3.2 DUPLICATE: same identity already committed
                # (or the very candle the guard/watermark sits on) - a
                # no-op: no analysis, no fill, no order, no counter
                # except the duplicate total (T115).
                if revision_id and eid in self.processed_events:
                    # FIC-01 3.2 REVISION policy (documented: REFUSE): the
                    # provider re-declared a candle that was already
                    # committed. It is never processed as a new candle and
                    # never silently re-decided; it is counted + journaled.
                    self.event_counters["revision"] += 1
                    self.last_rejections[sym] = {
                        "status": "revision", "ts": ts,
                        "timeframe": timeframe,
                        "revision_id": str(revision_id)[:60], "at": now}
                    self.journal("event_revision_refused", {
                        "symbol": sym, "timeframe": timeframe, "ts": ts,
                        "revision_id": str(revision_id)[:60],
                        "policy": "refuse (committed candle; no new "
                                  "decision on the same bar)"})
                    continue
                self.event_counters["duplicate"] += 1
                self.last_rejections[sym] = {
                    "status": "duplicate", "ts": ts,
                    "timeframe": timeframe, "at": now}
                continue
            if wm is not None and ts < wm:
                # FIC-01 3.2 LATE: strictly older than the last committed
                # event of this stream - refused from the trading path,
                # the guard and the watermark stay untouched.
                self.event_counters["late"] += 1
                self.last_rejections[sym] = {
                    "status": "late", "ts": ts,
                    "timeframe": timeframe, "watermark": wm, "at": now}
                self.journal("event_late_rejected", {
                    "symbol": sym, "timeframe": timeframe, "ts": ts,
                    "watermark": wm,
                    "reason": "candle older than the last committed event"})
                continue
            # ------------------------------------------------------------------
            # v1.5.2-RC-03.2 (spec RC032-P0-01 4.2): QUARANTINE IDEMPOTENCY.
            # - no NEW provable revision_id -> refused FAIL-CLOSED as
            #   quarantined_duplicate (no DQ, no analysis, no decision,
            #   no re-quarantine, no quarantined_total inflation);
            # - a revision_id equal to (or already seen for) this event ->
            #   refused as quarantined_revision_duplicate;
            # - a NEW distinct revision_id -> the explicit revision
            #   revalidation path, ONCE per revision, with the attempt
            #   chain preserved (the original refusal record is kept);
            # - a price change alone is NEVER a new revision (rule 4);
            # - a missing revision identity never bypasses the block
            #   (rule 5) and no implicit exception exists.
            # ------------------------------------------------------------------
            # ------------------------------------------------------------------
            # v1.5.2-RC-03.2 (spec RC032-P0-01 4.2): THE QUARANTINE GATE.
            # Consulted BEFORE a candidate may reach DQ again.
            # ------------------------------------------------------------------
            revalidated = False
            gate = self._quarantine_gate(sym, ts, timeframe, eid,
                                         revision_id, now)
            if gate["action"] == "refuse":
                self.event_counters["quarantine_redelivery"] += 1
                rec = self.rejected_candidates.get(eid)
                if rec is not None:
                    rec["attempt_count"] = \
                        int(rec.get("attempt_count", 1)) + 1
                    rec["last_attempt_at"] = now
                    rec["last_status"] = gate["ledger_status"]
                self.last_rejections[sym] = {
                    "status": gate["status"], "ts": ts,
                    "timeframe": timeframe, "event_id": eid,
                    "revision_id": gate.get("revision_id"),
                    "reason_codes": gate["reason_codes"], "at": now}
                self.journal("event_quarantined_redelivery_refused", {
                    "symbol": sym, "timeframe": timeframe, "ts": ts,
                    "event_id": eid,
                    "revision_id": gate.get("revision_id"),
                    "reason": gate["reason"], "committed": False})
                continue
            revalidated = gate.get("revalidated", False)
            if revalidated:
                qrec = self.rejected_candidates[eid]
                self.event_counters["quarantine_revisions"] += 1
                self.journal("quarantine_revision_revalidation", {
                    "symbol": sym, "timeframe": timeframe, "ts": ts,
                    "event_id": eid,
                    "revision_id": str(revision_id)[:60],
                    "attempt_count": qrec["attempt_count"],
                    "revalidation_count": qrec["revalidation_count"],
                    "policy": ("explicit revision revalidation path - "
                               "one run per new revision id; the "
                               "original refusal record is preserved "
                               "(RC032-P0-01 rule 3/7)")})
            prev_guard = self.last_bar_ts.get(sym)
            prev_wm = self.bar_watermarks.get(wm_key)
            # RC031-P0-02 4.3: the feed's finality tracker is ALSO an
            # acceptance indicator - the feed agent advanced it during the
            # COLLECT phase (before DQ). A post-DQ quarantine restores it
            # from the PRE-COLLECT snapshot (captured above), or the
            # persisted guard/finality invariant breaks.
            prev_final = final_ts_before.get(sym)
            self.last_bar_ts[sym] = ts
            self.bar_watermarks[wm_key] = ts
            self.event_counters["new"] += 1
            event_ids[sym] = eid
            attempt_prev[sym] = {"guard": prev_guard, "wm": prev_wm,
                                 "wm_key": wm_key, "final": prev_final}
            # v1.5.2-RC-02 (spec 5.3 Phase D): PRICE INTEGRITY + FEED
            # FINALITY run BEFORE the guard/watermark mutation above is
            # allowed to stand for the trading path - a failing candidate
            # is INVALID, its guard/watermark/counters untouched, and it
            # can never reach Mark/Fill/Decision.
            # (The checks below run on the NEW event only - duplicate/
            # late/revision were already refused above.)
            # v1.5.2-RC-03.1 (spec RC031-P0-01): the finality check is the
            # STRICT TRI-STATE - is_final is True proves "final",
            # is_final is False declares "provisional", and a MISSING,
            # null, wrongly-typed or unrecognized value is "unknown"
            # (never coerced, never defaulted). Only finality == "final"
            # may stand as a committed market event.
            ok, reason = self._price_integrity(bars_by_sym[sym], sym,
                                               timeframe, feed_meta)
            finality, fin_note = self._finality_of(feed_meta)
            if not ok or finality != _FINALITY_FINAL:
                # v1.5.2-RC-02 (spec 5.3 Phase C/D): a rejected event must
                # leave NO trace - the guard and the watermark are restored
                # to their EXACT pre-classification values (never popped),
                # the 'new' counter is undone, and the rejection is recorded
                # per symbol (health fact 13.2) + journaled.
                if prev_guard is None:
                    self.last_bar_ts.pop(sym, None)
                else:
                    self.last_bar_ts[sym] = prev_guard
                if prev_wm is None:
                    self.bar_watermarks.pop(wm_key, None)
                else:
                    self.bar_watermarks[wm_key] = prev_wm
                self.event_counters["new"] -= 1
                event_ids.pop(sym, None)
                attempt_prev.pop(sym, None)
                self.event_counters["invalid"] += 1
                if not ok:
                    rej_reason = reason
                else:
                    # RC031-P0-01: a provisional (is_final=false) or
                    # UNKNOWN (missing/null/invalid type) candle is
                    # refused before the portfolio - the absence of
                    # finality proof is NEVER promoted to proof.
                    rej_reason = (f"feed_finality_{finality} "
                                  f"(is_final metadata: {finality}; "
                                  f"source: {fin_note})")
                self.last_rejections[sym] = {
                    "status": "invalid", "reason": rej_reason,
                    "ts": ts, "timeframe": timeframe,
                    "finality": finality, "at": now}
                self.journal("event_invalid", {
                    "symbol": sym, "timeframe": timeframe, "ts": ts,
                    "finality": finality,
                    "reason": rej_reason})
                continue
            fresh[sym] = {"bars": bars_by_sym[sym], "ts": ts,
                          "price_integrity": "valid",
                          "feed_finality": _FINALITY_FINAL,
                          # RC032-P0-03: the feed adapter's OWNED
                          # attempt-conflict declaration travels to DQ.
                          "attempt_conflict":
                              feed_meta.get("attempt_conflict"),
                          "revalidated": revalidated}
        processed_any = bool(fresh)
        # v1.5.1 gates travel with every context: a failed restore
        # (P0-06), a latched execution fault (P0-01) or an unpersisted
        # committed state (v1.5.2 durable-commit-pending) blocks entries
        # THIS cycle while reduce/close stay allowed.
        startup_ok = self.entries_allowed
        ctxs = {}
        for sym, info in fresh.items():
            ctxs[sym] = {"agents": self.agents, "cycle": self.cycle,
                         "symbol": sym, "time": now, "bars": info["bars"],
                         "bars_override": True, "bar_ts": info["ts"],
                         "event_id": event_ids[sym],
                         # FIC-03 5.4.1: the execution mode is EXPLICIT -
                         # derived from the config (spec P1-03 8.3), never
                         # a hard-coded "live" - and the risk manager's
                         # calendar gate is fail-closed for missing trust
                         # ONLY in live mode.
                         "execution_mode": self.config.execution_mode,
                         # v1.5.2-RC-02 (spec 5.3 Phase C/D seeds): the
                         # classification verdicts travel into the DQ
                         # eligibility contract.
                         "event_status": "new",
                         "price_integrity": info["price_integrity"],
                         "feed_finality": info["feed_finality"],
                         # RC032-P0-03: the attempt-conflict declaration
                         # is passed through VERBATIM (the adapter owns
                         # the truth; DQ consumes the declared state -
                         # a missing value is UNKNOWN, never clear).
                         "attempt_conflict": info["attempt_conflict"],
                         "phase": "fill",
                         "startup_state_ok": startup_ok}
        for sym, ctx in ctxs.items():
            self.agents["orchestrator"].run(ctx)          # fill phase
        # v1.5.2-RC-03.1 (spec RC031-P0-02 4.2/4.3): THE QUARANTINE BARRIER.
        # A candidate that DQ refused AFTER classification (stale vs the DQ
        # clock, blocked severity, non-final, empty frame, unresolved
        # conflict) is removed from the commit set with ONE atomic rollback:
        # the guard, the watermark and the 'new' counter return to their
        # pre-attempt values, the event id never reaches processed_events,
        # and the refusal is recorded permanently (rejected_candidates,
        # schema v7) + journaled (event_quarantined_after_dq). The mark
        # barrier and the DECIDE phase never see the refused candidate
        # (spec 4.3: no Mark/Fill/Stop/Entry from a rejected candidate; the
        # default is to keep it OFF the operational decision path).
        # Multi-symbol isolation (4.5): the rollback is PER-CANDIDATE - a
        # refused symbol never undoes another symbol's acceptance (T18).
        for sym in list(ctxs.keys()):
            contract = ctxs[sym].get("data_quality_contract")
            # v1.5.2-RC-03.2 (spec P1-04): the barrier keys on
            # EVENT ACCEPTANCE (the truth-table fact) - never on
            # mark_eligible alone. A missing contract OR a missing/
            # false acceptance fact rejects (fail-closed): the event
            # never reaches Mark/Decide/Commit.
            rejected = (not isinstance(contract, dict)
                        or contract.get("event_acceptance_eligible")
                        is not True)
            if not rejected:
                continue
            prev = attempt_prev.get(sym, {})
            eid = event_ids.pop(sym, None)
            reasons = list((contract or {}).get("reason_codes")
                           or ["contract_missing"])
            if isinstance(contract, dict) and \
                    contract.get("event_acceptance_eligible") is True:
                reasons = ["contract_missing"]
            if prev.get("guard") is None:
                self.last_bar_ts.pop(sym, None)
            else:
                self.last_bar_ts[sym] = prev["guard"]
            if prev.get("wm") is None:
                self.bar_watermarks.pop(prev.get("wm_key") or
                                        f"{sym}|{timeframe}", None)
            else:
                self.bar_watermarks[prev["wm_key"]] = prev["wm"]
            if prev.get("final") is None:
                self.agents["data_feed"].last_final_ts.pop(sym, None)
            else:
                self.agents["data_feed"].last_final_ts[sym] = prev["final"]
            self.event_counters["new"] -= 1
            attempt_prev.pop(sym, None)
            feed_meta = self.last_feed_meta.get(sym, {})
            revision_id = ((feed_meta.get("finality") or {}).get("revision_id")
                           or feed_meta.get("revision_id"))
            if isinstance(contract, dict):
                fin = contract.get("feed_finality")
                src = contract.get("feed_source")
            else:
                fin = _classify_finality(feed_meta.get("is_final"))
                src = feed_meta.get("source")
            if fin not in (_FINALITY_FINAL, _FINALITY_PROVISIONAL,
                           _FINALITY_UNKNOWN):
                fin = _FINALITY_UNKNOWN
            self._quarantine_candidate(
                sym, ctxs[sym].get("bar_ts"), timeframe, eid, revision_id,
                reasons, fin, src, now,
                revalidated=bool(
                    (fresh.get(sym) or {}).get("revalidated")))
            ctxs.pop(sym, None)
        # a quarantined candidate was never accepted: the cycle "processed"
        # something only if at least one accepted event remains (spec 4.3).
        processed_any = bool(event_ids)
        # v1.5.2-RC-02 (spec 5.3 Phase F): THE SYNCHRONIZED MARK BARRIER.
        # ONE mark_to_market per cycle, fed ONLY by the symbols whose DQ
        # eligibility contract says mark_eligible (accepted event + proven
        # price integrity + final candle + non-blocked DQ). A duplicate/
        # late/revision/invalid/provisional price NEVER enters here; a
        # symbol without an eligible candle HOLDS its last valid mark
        # (held_last_valid), and one symbol's rejection can never move
        # the valuation of the others.
        # MARK BARRIER: mark-eligible == event-ACCEPTED (RC-03.2 truth
        # table: an accepted event may mark; a refused one never does).
        mark_prices = {}
        for s, ctx in ctxs.items():
            contract = ctx.get("data_quality_contract") or {}
            if contract.get("event_acceptance_eligible") is True:
                mark_prices[s] = float(ctx["bars"]["close"].iloc[-1])
        if mark_prices:
            pf.mark_to_market(mark_prices, ts=now)
            self.mark_status = "marked"
            self.last_mark_ts = now
        else:
            # spec 5.4: no eligible price -> hold the last accepted mark;
            # its age is a health fact (mark_age_sec), never silently
            # refreshed and never replaced by a rejected candidate.
            self.mark_status = "held_last_valid"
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

        # v1.5.2 (spec P0-08): COMMIT POINT - every stage succeeded and
        # the portfolio invariants held; register the cycle's market
        # events in the idempotency ledger (bounded to 2000 - spec 8.3:
        # rotation must not drop evidence a 300-cycle audit still
        # traces) and journal the commit. From here a retry is a NO-OP
        # for these events.
        self._check_cycle_invariants()
        committed_ids = list(event_ids.values())
        for eid in committed_ids:
            self.processed_events[eid] = now
        # v1.5.2-RC-03.2 (spec RC032-P0-01 rule 3/7): a REVALIDATED event
        # that passed every gate closes its quarantine chain explicitly -
        # the original refusal record STAYS (never deleted) with the
        # final status revalidated_accepted.
        for sym, info in fresh.items():
            if not info.get("revalidated"):
                continue
            rec = self.rejected_candidates.get(event_ids.get(sym))
            if rec is not None:
                rec["last_status"] = "revalidated_accepted"
        while len(self.processed_events) > 2000:
            self.processed_events.pop(next(iter(self.processed_events)))
        # v1.5.2-RC-02 (spec P1-01): at the SAME commit boundary the
        # attempt metadata of the accepted events becomes the COMMITTED
        # metadata - never before (an abort would leak it), never after
        # (an observation failure must not promote attempt data).
        for s in event_ids:
            m = self.last_attempt_feed_meta.get(s) or {}
            self.last_committed_feed_meta[s] = copy.deepcopy(m.get("meta") or {})
        self.journal("cycle_committed", {"events": committed_ids,
                                         "cycle": self.cycle,
                                         "transaction_id":
                                             self.last_transaction_id})
        # FIC-05: THE COMMIT BOUNDARY. Everything before this point is
        # pre-commit (a failure rolls the whole transaction back);
        # everything after (durable save, monitor, report) can no longer
        # roll the in-memory committed state back - a save failure
        # latches durable_commit_pending, an observation failure is
        # recorded as post_commit_observation_error.
        self._txn_committed = True
        self.last_commit_ts = now

        # v1.5.1 (spec P1-01): checkpoint after any fill or breaker
        # change, not only on the 20-cycle cadence.
        # v1.5.2 (spec P0-02): the checkpoint triggers are NAMED and
        # centralised - the candle guard change alone is a sufficient
        # trigger (bar_guard_advanced), the pending queue change alone
        # is one (pending_order_changed). The save happens only at the
        # END of a successful cycle, so a cycle that fails mid-way
        # never persists a guard that jumped over an unprocessed event.
        # v1.5.2 (spec 2.3): a durable-commit-pending state retries the
        # save EVERY cycle until a snapshot lands (T113).
        triggers = []
        if len(pf.trades) != trades_before or pf.breaker_tripped != breaker_before:
            triggers.append("state_change")
        if json.dumps(self.agents["execution"].pending,
                      sort_keys=True, default=str) != pending_before:
            triggers.append("pending_order_changed")
        if json.dumps(self.last_bar_ts,
                      sort_keys=True, default=str) != guard_before:
            triggers.append("bar_guard_advanced")
        # v1.5.2-RC-03.2 (spec RC032-P0-02 5.2): the QUARANTINE ledger is
        # an INDEPENDENT save trigger - fingerprint the ledger + total at
        # cycle start, compare at the commit boundary. A quarantine alone
        # (no fill, no mark, no guard movement) MUST persist the refusal
        # evidence in the same run_cycle() that produced it.
        quarantine_after = json.dumps(
            [self.rejected_candidates, self.quarantined_total],
            sort_keys=True, default=str)
        if quarantine_after != quarantine_before:
            triggers.append("quarantine_ledger_changed")
        if triggers or self.durable_commit_pending:
            reason = "+".join(triggers) or "durable_commit_retry"
            saved = self.save_state(reason=reason)
            if "quarantine_ledger_changed" in triggers:
                # spec 5.2: the journal DISTINGUISHES the quarantine
                # checkpoint from the per-event quarantine record.
                self.journal("quarantine_checkpoint", {
                    "reason": reason,
                    "saved": bool(saved),
                    "ledger_size": len(self.rejected_candidates),
                    "tombstones": len(self.quarantine_tombstones),
                    "quarantined_total": self.quarantined_total,
                    "last_event_id": self.quarantine_last_event_id,
                    "durable_commit_pending": self.durable_commit_pending})
        if processed_any:
            self.cycles_run += 1
        else:
            self.cycles_skipped += 1

        # observational layers (health snapshot, periodic report) run
        # AFTER the commit - they read committed state only.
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
        reported as market_closed, never as stale data (T54).
        v1.5.2-RC-03.1: the quarantine facts (rejected_candidates ledger,
        quarantined_events_total) are first-class health facts and the
        committed feed finality is shown as the STRICT tri-state (a
        missing is_final is unknown, never a defaulted true)."""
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
        calendar_unknown = []
        calendar_unproven = []
        now = time.time()
        from .sessions import session_assessment
        for sym in self.config.symbols:
            last = feed.last_final_ts.get(sym)
            if last is None:
                stale.append(f"{sym}:never")
                continue
            try:
                import pandas as pd
                ts = pd.Timestamp(last)
                age_min = (pd.Timestamp.now(tz="UTC") - ts).total_seconds() / 60.0
                # v1.5.2 (spec P0-09/T125): the SINGLE structured
                # assessment drives the health facts - calendar_unproven
                # (partial/unknown trust) is reported as its OWN reason,
                # described as missing calendar EVIDENCE, never as corrupt
                # OHLC or stale data (3.7).
                ass = session_assessment(self.config.symbol_class.get(sym, ""))
                trust = ass["calendar_trust"]
                if trust == "unknown":
                    calendar_unknown.append(sym)
                    calendar_unproven.append(f"{sym}:no_template")
                    continue
                if trust == "partial":
                    calendar_unproven.append(f"{sym}:outside_holiday_coverage")
                if ass["state"] != "open":
                    # v1.5.1 (spec P1-06): a correctly closed market is NOT
                    # stale data - reported separately, never critical.
                    closed_ok.append(f"{sym}:{ass['state']}")
                elif age_min > self.config.staleness_limit_bars * self.config.bar_minutes:
                    stale.append(f"{sym}:{age_min:.0f}m")
            except Exception:
                pass
        checks["stale_data"] = stale
        checks["market_closed"] = closed_ok
        checks["calendar_unknown"] = calendar_unknown
        checks["calendar_unproven"] = calendar_unproven
        if calendar_unproven:
            reasons.append("calendar_unproven:" + ",".join(calendar_unproven))
        if stale:
            reasons.append("stale_data:" + ",".join(stale))
        if self.last_persist_error:
            checks["last_persist_error"] = self.last_persist_error
            reasons.append("persistence:" + self.last_persist_error)
        if self.durable_commit_pending:
            checks["durable_commit_pending"] = True
            reasons.append("durable_commit_pending")
        if not self.state_restored_ok:
            checks["state_restored_ok"] = False
            reasons.append("state_restore_failed")
        if self.restore_note:
            checks["restore_note"] = self.restore_note
        if self.execution_fault_latch:
            checks["execution_fault_latch"] = True
            reasons.append("execution_fault_latched")
        # v1.5.2 Final Integrity Closure (FIC-05/13/14): the cycle
        # transaction, the event classification counters and the
        # attempt-vs-committed distinction are INDEPENDENT health facts.
        checks["cycle_transaction_status"] = self.cycle_transaction_status
        checks["cycle_attempts_total"] = self.cycle_attempts_total
        checks["committed_cycle_count"] = self.cycles_run
        if self.last_abort:
            checks["last_abort"] = self.last_abort
        if self.cycle_aborts_total:
            checks["cycle_aborts_total"] = self.cycle_aborts_total
        if self.post_commit_errors_total:
            checks["post_commit_errors_total"] = self.post_commit_errors_total
        if self.last_transaction_id:
            checks["last_transaction_id"] = self.last_transaction_id
        if self.last_commit_ts:
            checks["last_commit_ts"] = self.last_commit_ts
        if self.last_durable_commit_ts:
            checks["last_durable_commit_ts"] = self.last_durable_commit_ts
        checks["late_events_total"] = self.event_counters.get("late", 0)
        checks["duplicate_events_total"] = self.event_counters.get("duplicate", 0)
        checks["invalid_events_total"] = self.event_counters.get("invalid", 0)
        checks["revision_events_total"] = self.event_counters.get("revision", 0)
        checks["new_events_total"] = self.event_counters.get("new", 0)
        # v1.5.2-RC-03.1 (spec RC031-P0-02): the quarantine facts are
        # first-class health facts - a refused candidate is visible,
        # counted, and traceable (the last records are in the snapshot).
        checks["quarantined_events_total"] = self.quarantined_total
        if self.rejected_candidates:
            last_rej = list(self.rejected_candidates.items())[-5:]
            checks["rejected_candidates_last"] = {
                k: {"symbol": v.get("symbol"), "ts": v.get("ts"),
                    "reason_codes": v.get("reason_codes"),
                    "finality": v.get("finality")}
                for k, v in last_rej}
        # v1.5.2-RC-03.2 (spec 18): the DURABLE QUARANTINE + attempt-
        # conflict facts - enough to understand what happened without
        # reading raw logs. The declared UNKNOWN conflict state is shown
        # as unknown, never as clear.
        checks["quarantine_redeliveries_total"] = \
            self.event_counters.get("quarantine_redelivery", 0)
        checks["quarantine_revisions_seen_total"] = \
            self.event_counters.get("quarantine_revisions", 0)
        checks["quarantine_tombstones_total"] = \
            len(self.quarantine_tombstones)
        if self.quarantine_ledger_last_changed_at:
            checks["quarantine_ledger_last_changed_at"] = \
                self.quarantine_ledger_last_changed_at
        if self.quarantine_last_reason:
            checks["quarantine_last_reason"] = self.quarantine_last_reason
        if self.quarantine_last_event_id:
            checks["quarantine_last_event_id"] = \
                self.quarantine_last_event_id
        checks["quarantine_persistence_status"] = (
            "pending" if self.durable_commit_pending else "ok")
        # attempt_conflict_state per symbol: from the COMMITTED feed
        # metadata (never attempt telemetry shown as committed truth).
        ac_states, ac_sources = {}, {}
        for s, m in self.last_committed_feed_meta.items():
            ac = (m or {}).get("attempt_conflict") or {}
            ac_states[s] = ac.get("state") or "unknown"
            ac_sources[s] = ac.get("source")
        if ac_states:
            checks["attempt_conflict_state"] = ac_states
            checks["attempt_conflict_source"] = ac_sources
        # last_eligibility per symbol (incl. event_acceptance_eligible)
        dq_contract_state = getattr(
            agents["data_quality"], "last_contracts", None)
        if isinstance(dq_contract_state, dict) and dq_contract_state:
            checks["last_eligibility"] = {
                s: {"event_acceptance_eligible":
                        c.get("event_acceptance_eligible"),
                    "mark_eligible": c.get("mark_eligible"),
                    "entry_eligible": c.get("entry_eligible"),
                    "price_execution_eligible":
                        c.get("price_execution_eligible"),
                    "stop_evaluation_eligible":
                        c.get("stop_evaluation_eligible"),
                    "attempt_conflict_state":
                        c.get("attempt_conflict_state")}
                for s, c in dq_contract_state.items()}
        # v1.5.2-RC-02 (spec 13): the separated feed/mark/session facts.
        checks["execution_mode"] = self.config.execution_mode
        checks["feed_last_committed"] = {
            s: (m or {}).get("timestamp")
            for s, m in self.last_committed_feed_meta.items()}
        checks["feed_last_attempt"] = {
            s: ((m.get("meta") or {}).get("timestamp"))
            for s, m in self.last_attempt_feed_meta.items()}
        checks["feed_attempt_status"] = self.last_attempt_status
        checks["mark_status"] = self.mark_status
        pf_mark = agents["portfolio"].last_mark_ts
        if self.last_mark_ts:
            try:
                lm = datetime.fromisoformat(self.last_mark_ts)
                checks["mark_age_sec"] = round(
                    (datetime.now(timezone.utc) - lm).total_seconds(), 1)
            except (TypeError, ValueError):
                pass
        if pf_mark:
            checks["mark_age_per_symbol"] = {
                s: (round((datetime.now(timezone.utc)
                           - datetime.fromisoformat(str(t))).total_seconds(), 1)
                    if t else None)
                for s, t in pf_mark.items()}
        if self.last_rejections:
            checks["last_rejections"] = dict(self.last_rejections)
        if self.bar_watermarks:
            checks["bar_watermarks"] = dict(self.bar_watermarks)
        if self.bus.unauthorized_subscriber_refusals:
            checks["unauthorized_subscriber_refusals"] = \
                self.bus.unauthorized_subscriber_refusals
        if self.bus_guard_refusals:
            checks["bus_guard_refusals"] = self.bus_guard_refusals
        # FIC-14: feed facts - the source, the last finality envelope and
        # the last final candle per symbol, straight from the feed agent.
        checks["feed_source"] = self.config.source
        # v1.5.2-RC-02 (spec P1-01): the FINALITY shown here is the
        # COMMITTED envelope - attempt metadata is reported separately
        # above (feed_last_attempt), never in its place.
        # RC031-P0-01: the STRICT tri-state - a missing is_final is
        # UNKNOWN, never a defaulted true.
        fin = [f"{s}:" + _classify_finality((m or {}).get("is_final"))
               for s, m in self.last_committed_feed_meta.items()]
        if fin:
            checks["feed_finality"] = fin
        checks["last_final_ts"] = {s: str(t) for s, t
                                   in agents["data_feed"].last_final_ts.items()}
        if self.post_commit_errors_total:
            reasons.append("post_commit_observation_error")
        # v1.5.2 (spec P0-04): the scheduler's health separates the ACTIVE
        # fault from the HISTORICAL error record. An active fault degrades
        # health; a recovered historical error stays visible in `checks`
        # (with its timestamps) but never degrades the status again.
        if getattr(self, "scheduler_fault_active", False):
            checks["scheduler_fault_active"] = True
            reasons.append("scheduler_fault_active")
        if self.last_scheduler_error:
            checks["scheduler_error_last"] = self.last_scheduler_error
            if self.last_scheduler_error_ts:
                checks["scheduler_error_ts"] = self.last_scheduler_error_ts
            if self.scheduler_recovery_ts:
                checks["scheduler_recovery_ts"] = self.scheduler_recovery_ts
        if self.last_scheduler_success_ts:
            checks["scheduler_last_success_ts"] = self.last_scheduler_success_ts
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
                # v1.5.2-RC-02 (spec P1-03): the EXPLICIT execution mode -
                # the dashboard never describes a simulation as live.
                "execution_mode": self.config.execution_mode,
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
                    "bar_watermarks": dict(self.bar_watermarks),
                    "cycles_run": self.cycles_run,
                    "cycles_skipped": self.cycles_skipped,
                    "note": "pipeline runs once per unique candle timestamp; "
                            "fills happen at the next NEW candle's open",
                },
                # FIC-05/13: the committed-vs-attempt facts the dashboard
                # must never conflate.
                "transaction": {
                    "status": self.cycle_transaction_status,
                    "last_transaction_id": self.last_transaction_id,
                    "last_commit_ts": self.last_commit_ts,
                    "last_durable_commit_ts": self.last_durable_commit_ts,
                    "attempts_total": self.cycle_attempts_total,
                    "aborts_total": self.cycle_aborts_total,
                    "last_abort": self.last_abort,
                    "event_counters": dict(self.event_counters),
                    # v1.5.2-RC-02: the mark-barrier facts (spec 5.4)
                    "mark_status": self.mark_status,
                    "last_mark_ts": self.last_mark_ts,
                    "last_rejections": dict(self.last_rejections),
                    "feed_last_committed": dict(self.last_committed_feed_meta),
                    "feed_attempt_status": self.last_attempt_status,
                },
                # v1.5.1 (spec V16-H foundation): truth panels - the operating
                # mode, the pending-vs-filled distinction and the restore
                # state are first-class snapshot fields the dashboard can
                # show instead of guessing.
                "mode": "OBSERVE" if not self.entries_allowed else "PAPER",
                "mode_note": ("SAFE mode: entries blocked (failed restore, "
                              "execution/scheduler fault latch, or an "
                              "unpersisted committed state) - reduce/close "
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
