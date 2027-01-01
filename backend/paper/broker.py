"""PaperBroker: the isolated paper-trading account and order cycle
(Developer 3, spec P1-1; hardened v1.6-closure C2-C10).

Scope and hard boundaries
-------------------------
- VIRTUAL ONLY. This class fills orders against price snapshots that the
  caller supplies. It performs no I/O to any broker, exchange or network
  endpoint: it imports no sockets, no HTTP client, no broker SDK (the
  no-broker proof is asserted in backend/tests by scanning this
  package's imports at test time).
- Its cash, positions, orders and trades belong ONLY to the paper
  account. The engine's simulator portfolio is untouched.

The documented order cycle:

    intent -> risk decision -> queued -> paper fill/reject ->
    position update -> trade/ledger -> audit event

v1.6-closure hardening (Unified Final Developer Brief, sections C2-C10):

- C2 EVENT CLOCK: every order records the bar timestamp of the last
  final candle known at submit time (``decision_watermark``). A fill is
  possible ONLY on a NEW final candle whose ``bar_ts`` is strictly newer
  than that watermark, at the NEW candle's OPEN (the same next-open
  semantics as the engine), never at the submit-time close. Fill records
  carry the full OHLC, bar time, source and finality.
- C3 FRESHNESS IS NOT POLLING: re-observing the SAME ``bar_ts`` keeps the
  ORIGINAL ``received_at`` (repeated reads never renew a candle's life);
  ``received_at`` advances only when a genuinely new bar arrives.
  Strictly-older bars are refused; unjustified future timestamps are
  refused; ``final`` accepts a real boolean only.
- C4 FLIP ACCOUNTING: an order that flips the position is split into a
  close record (the old position's PnL and its pro-rata commission) and
  an open record (the residual at the fill price as a NEW average entry)
  - the old entry price is never carried across a flip. Commission is
  allocated pro-rata by quantity. Both records share the fill id.
- C5 IDEMPOTENCY IS CONTENT-BOUND: ``client_order_id`` maps to a
  canonical fingerprint of everything that affects execution (symbol,
  side, qty, reduce_only). Same key + same content returns the original
  outcome; same key + different content is refused with
  ``idempotency_key_conflict``. Survives restart.
- C6 DURABILITY: every accepted/rejected order, fill, expiry, kill
  switch and reconciliation persists immediately (write-temp + flush +
  fsync + atomic replace). A failed save latches ``persistence_ok=False``
  which blocks NEW exposure (reductions stay possible) until a save
  succeeds again. Restore VALIDATES the whole state (types, finite
  financials, known symbols, id consistency); a corrupt state file is
  quarantined as ``<path>.corrupt-<ts>`` and startup REFUSES - never a
  silent fresh account.
- C7 RECONCILIATION: recomputes cash, position qty, average entry,
  realized PnL and fees from the trade ledger and compares against the
  live account over the UNION of ledger and position symbols. Detects
  orphan positions, invalid trades and orphan client-order mappings.
  Runs automatically after every fill, after restore and periodically
  (every ``auto_reconcile_every`` ticks). A breach blocks new exposure;
  risk-reducing orders stay possible.
- C8 SESSION BUDGET: order counting is PER documented session id (the
  ``session_fn`` maps a symbol to its session). A restart within the
  same session continues the same bucket; only a real session
  transition starts a new bucket. Buckers persist.
- C9 SOURCE PROVENANCE: the current data source travels on every order
  and every fill record; a source change with open paper exposure is
  the caller's responsibility to refuse (see settings/server).
- C10 AUDIT RETENTION: the in-memory trail keeps the last 5000 events;
  older events are archived APPEND-ONLY to ``<state_path>.audit.jsonl``
  with a SHA-256 hash chain. The retention is declared, so the trail is
  exportable and auditable without pretending to be unbounded.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone

PAPER_SCHEMA_VERSION = 2
INTENT_FINGERPRINT_VERSION = 2
SIDE_VALUES = ("buy", "sell")
ORDER_STATUSES = ("queued", "filled", "rejected", "cancelled", "expired")
AUDIT_MEMORY_LIMIT = 5000          # C10: declared in-memory retention
FUTURE_BAR_TOLERANCE_SEC = 6 * 3600  # C3: beyond this a future bar is refused


class PaperOrderError(ValueError):
    """A refused paper intent - safe message, no internals leaked."""


class PaperStateError(ValueError):
    """C6: the persisted paper state is corrupt - startup must refuse
    (the file is quarantined first; a fresh account is never opened
    silently on top of unexplainable state)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _strict_bool(v) -> bool:
    """C3: ``final`` must be a REAL boolean - bool("false") and
    bool(1) are silent lies and are refused."""
    if v is True or v is False:
        return v
    raise PaperOrderError("final must be a real boolean (true/false), "
                          f"got {type(v).__name__}")


def _finite_positive(x) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) \
            or not math.isfinite(float(x)) or float(x) <= 0:
        raise PaperOrderError("value must be a positive finite number")
    return float(x)


def _strict_qty(q) -> float:
    """Quantities: real positive finite numbers; bool is NOT a number
    (engine config validator convention)."""
    if isinstance(q, bool) or not isinstance(q, (int, float)):
        raise PaperOrderError("quantity must be a positive number")
    q = float(q)
    if not math.isfinite(q) or q <= 0:
        raise PaperOrderError("quantity must be a positive finite number")
    return q


def _canon_number(x):
    """Canonical decimal string for a finite number (int/float equal)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    if not math.isfinite(v):
        return None
    s = f"{v:.12g}"
    if s in ("-0", "-0.0"):
        s = "0"
    return s


def intent_fingerprint(intent: dict) -> str:
    """C5 / P0-08: canonical, VERSIONED fingerprint of everything that
    affects the EXECUTION of an intent (symbol, side, qty, reduce_only,
    stop contract). ``origin`` and audit-only fields are deliberately
    excluded - they do not change what gets filled."""
    body = {
        "fp_version": INTENT_FINGERPRINT_VERSION,
        "symbol": intent.get("symbol"),
        "side": intent.get("side"),
        "qty": _canon_number(intent.get("qty")),
        "reduce_only": bool(intent.get("reduce_only", False)),
        "stop_dist": _canon_number(intent.get("stop_dist")),
        "stop_basis": intent.get("stop_basis"),
    }
    for k in ("order_type", "tif"):
        if intent.get(k) is not None:
            body[k] = intent.get(k)
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def _position_id(symbol, generation) -> str:
    """v1.8 exec-spec P0-03: the deterministic identity of one position
    generation (``P|<symbol>|<generation>``) - every stop/audit record
    binds to the exact position generation it protects."""
    return f"P|{symbol}|{int(generation)}"


def _stop_id(symbol, generation, order) -> str:
    """v1.8 exec-spec P0-03: the deterministic identity of one stop
    anchoring (``ST|<symbol>|<generation>|<order_id>``) - a re-anchor
    under a new order mints a NEW stop id, so the audit chain can show
    exactly which protection replaced which."""
    oid = (order or {}).get("order_id") or "manual"
    return f"ST|{symbol}|{int(generation)}|{oid}"


def parse_ts_instant(ts) -> datetime:
    """PAPER-05: canonical UTC-aware instant parser. Accepts ISO-8601
    with Z / explicit offsets / naive (treated as UTC); refuses
    unparseable values with a loud PaperOrderError. All comparisons are
    between INSTANTS, never raw strings."""
    if ts is None or isinstance(ts, bool):
        raise PaperOrderError(f"unparseable timestamp {ts!r}")
    try:
        s = str(ts).strip()
        if not s:
            raise ValueError("empty timestamp")
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        raise PaperOrderError(
            f"unparseable timestamp {ts!r} - expected ISO-8601") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_ts(ts) -> float:
    """Legacy helper: epoch seconds of a timestamp (0.0 when unparsable)."""
    try:
        return parse_ts_instant(ts).timestamp()
    except PaperOrderError:
        return 0.0


def _apply_record(acc: dict, rec: dict) -> None:
    """The SINGLE accounting rule (C4/C7): apply one ledger record to an
    account state ``{"cash", "positions": {sym: {qty, avg, realized}}}``.
    The live fill path and reconciliation replay BOTH use this function,
    so the books cannot diverge by construction.

    Rules (documented, mirroring the engine's v1.5 4.3 ledger):
    - open/add (same direction or from flat): weighted-average entry.
    - close (full/partial): realized PnL on the closed quantity against
      the average entry, minus that record's commission.
    - a flip is SPLIT by the producer into a close record (brings the
      position to exactly zero) + an open record (residual at the fill
      price) - the average entry never crosses a flip.
    """
    sym = rec["symbol"]
    pos = acc["positions"].setdefault(sym, {"qty": 0.0, "avg": 0.0,
                                            "realized": 0.0})
    signed = float(rec["qty"]) if rec["side"] == "buy" \
        else -float(rec["qty"])
    old = float(pos["qty"])
    px = float(rec.get("price", rec.get("exec_price", 0.0)))
    notional = float(rec.get("notional", px * float(rec["qty"])))
    if old == 0.0 or (signed > 0) == (old > 0):
        # open / add: weighted average entry on the notional
        pos["avg"] = (abs(old) * float(pos["avg"]) + notional) \
            / (abs(old) + float(rec["qty"]))
        pos["qty"] = old + signed
    else:
        # close (full, partial or - for a malformed single record - the
        # closing leg of a flip; producers split flips explicitly)
        closed = min(float(rec["qty"]), abs(old))
        realized = (px - float(pos["avg"])) * closed \
            * (1.0 if old > 0 else -1.0)
        pos["realized"] += realized - float(rec.get("commission", 0.0))
        new_qty = old + signed
        if abs(new_qty) < 1e-12:
            pos["qty"], pos["avg"] = 0.0, 0.0
        else:
            if float(rec["qty"]) > abs(old):
                # residual of a flip: a NEW position at the fill price
                pos["avg"] = px
            pos["qty"] = new_qty
    # cash: buy pays notional+commission; sell receives notional-commission
    if rec["side"] == "buy":
        acc["cash"] -= notional + float(rec.get("commission", 0.0))
    else:
        acc["cash"] += notional - float(rec.get("commission", 0.0))


class PaperBroker:
    """The virtual paper account. Thread-safe (one internal lock)."""

    def __init__(self, *, symbols, costs=None, initial_cash=100000.0,
                 max_position_pct=0.25, gross_exposure_cap=0.75,
                 max_price_age_sec=120.0, order_ttl_sec=900.0,
                 max_orders_per_session=200, state_path="",
                 session_fn=None, auto_reconcile_every=50,
                 stop_slippage_mult=2.0):
        self._lock = threading.RLock()
        self.symbols = [str(s) for s in (symbols or [])]
        cost_default = {"commission_bps": 5.0, "spread_bps": 2.0,
                        "slippage_bps": 2.0, "cost_multiplier": 1.0}
        self.costs = {}
        for s in self.symbols:
            self.costs[s] = {**cost_default, **(costs or {}).get(s, {})}
        self.initial_cash = float(initial_cash)
        self.max_position_pct = float(max_position_pct)
        self.gross_exposure_cap = float(gross_exposure_cap)
        self.max_price_age_sec = float(max_price_age_sec)
        self.order_ttl_sec = float(order_ttl_sec)
        self.max_orders_per_session = int(max_orders_per_session)
        self.state_path = str(state_path or "")
        # C8: symbol -> session id (a documented calendar transition);
        # None keeps a single legacy bucket (the CALLER wires the real
        # calendar - see paper.settings.build_paper_broker).
        self.session_fn = session_fn
        self.auto_reconcile_every = int(auto_reconcile_every)
        # P0-03: stop fills pay the configured slippage multiplier.
        self.stop_slippage_mult = float(stop_slippage_mult)

        # --- the paper account (independent of every other account) ---
        self.cash = self.initial_cash
        # P0-11: the paper account's OWN high-water mark. In paper mode
        # this is the account-of-record peak for the drawdown breaker;
        # it is advanced only by paper marks/fills and persisted.
        self.peak_equity = self.initial_cash
        self.positions = {}          # symbol -> {qty, avg_price, realized_pnl}
        self.orders = {}             # order_id -> order dict
        self.trades = []            # the fill LEDGER (source of truth)
        self.audit = []             # exportable audit events (C10 retention)
        # C5: client_order_id -> {"order_id", "fingerprint"}
        self.processed_client_ids = {}
        # C8: session_id -> order count (buckets; persisted)
        self.session_order_counts = {}
        self.tick_count = 0

        # --- market data (C2/C3/C9) ---
        # symbol -> {bar_ts, open, high, low, close, volume, final,
        #            received_at, source}
        self.last_final_bar = {}
        # v1.7 PAPER-05 / P0-03: the newest OBSERVED bar per symbol
        # (final or provisional). A newer non-final candle never
        # overwrites the last final bar, but it does advance the event
        # clock and makes stop monitoring honestly unavailable.
        self.last_observed_bar = {}
        self.data_source = None      # C9: source of the observed prices
        # P0-03: (symbol, final-bar instant) pairs already evaluated for
        # stops - a final candle can trigger at most ONE stop evaluation.
        self.stop_eval_done = {}
        self._stop_unavail_audited = set()

        # --- operational guards ---
        self.kill_switch = {"active": False, "activated_at": None,
                            "operator": None, "reason": None}
        self.reconciliation = {"ok": True, "last_check": None,
                               "breach": None, "checked_at": None}
        # C6: durable-save latch; False blocks NEW exposure until a save
        # succeeds again (reductions always stay possible)
        self.persistence_ok = True
        self.persistence_error = None
        self.restored_from = None
        # C10: hash chain over the ARCHIVED audit events
        self.audit_chain_sha = "GENESIS"
        self.audit_archive_seq = 0

    # ------------------------------------------------------------------
    # audit trail (C10: declared retention + append-only archive)
    # ------------------------------------------------------------------
    @property
    def _audit_archive_path(self):
        return (self.state_path + ".audit.jsonl") if self.state_path else ""

    def _audit(self, kind, **facts):
        self.audit.append({"event": kind, "ts": _utcnow(),
                           "schema_version": PAPER_SCHEMA_VERSION,
                           **facts})
        if len(self.audit) > AUDIT_MEMORY_LIMIT:
            self._archive_audit(self.audit[:-AUDIT_MEMORY_LIMIT])
            self.audit = self.audit[-AUDIT_MEMORY_LIMIT:]

    def _archive_audit(self, events):
        """C10: evicted events leave the memory window but never the
        audit trail - they append to a JSONL archive under a SHA-256
        chain, so tampering with the archive is detectable."""
        path = self._audit_archive_path
        if not path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".",
                    exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            for ev in events:
                self.audit_archive_seq += 1
                line = {"seq": self.audit_archive_seq,
                        "prev_sha": self.audit_chain_sha, "event": ev}
                digest = hashlib.sha256(
                    json.dumps(line, sort_keys=True,
                               default=str).encode()).hexdigest()
                fh.write(json.dumps({**line, "sha": digest},
                                    default=str) + "\n")
                self.audit_chain_sha = digest

    def export_audit(self) -> list:
        with self._lock:
            return list(self.audit)

    def export_audit_archive(self, last_n=None):
        """C10: the archived (evicted) events, newest last. Each line is
        hash-chained; ``verify_audit_archive()`` proves the chain."""
        path = self._audit_archive_path
        if not path or not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as fh:
            lines = [json.loads(ln) for ln in fh if ln.strip()]
        return lines[-last_n:] if last_n else lines

    def verify_audit_archive(self) -> dict:
        """Re-derive the archive hash chain; any mismatch is reported."""
        path = self._audit_archive_path
        if not path or not os.path.exists(path):
            return {"ok": True, "events": 0, "note": "no archive file"}
        chain = "GENESIS"
        n = 0
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                expect = hashlib.sha256(json.dumps(
                    {k: rec[k] for k in ("seq", "prev_sha", "event")},
                    sort_keys=True, default=str).encode()).hexdigest()
                if rec.get("prev_sha") != chain or rec.get("sha") != expect:
                    return {"ok": False, "events": n,
                            "note": "audit archive hash chain broken"}
                chain = rec["sha"]
                n += 1
        return {"ok": chain == self.audit_chain_sha, "events": n}

    # ------------------------------------------------------------------
    # durable persistence (C6)
    # ------------------------------------------------------------------
    def _persist(self):
        """C6: persist after EVERY critical transition. A failure latches
        ``persistence_ok=False`` (blocks new exposure, alerts via audit
        and state()); recovery latches it back with an audit event."""
        if not self.state_path:
            return True
        try:
            self.save_state()
            if not self.persistence_ok:
                self.persistence_ok = True
                self.persistence_error = None
                self.audit.append({"event": "persistence_recovered",
                                   "ts": _utcnow(),
                                   "schema_version":
                                       PAPER_SCHEMA_VERSION})
            return True
        except Exception as exc:  # noqa: BLE001 - the account must stay up
            self.persistence_ok = False
            self.persistence_error = type(exc).__name__
            self.audit.append({"event": "persistence_failure",
                               "ts": _utcnow(),
                               "schema_version": PAPER_SCHEMA_VERSION,
                               "error": self.persistence_error})
            return False

    def _snapshot(self) -> dict:
        """P0-06: the complete mutable account state for commit rollback.
        Order records keep their object identity (rolled back IN PLACE)
        so external references held by callers observe the true status."""
        return {
            "cash": self.cash,
            "peak_equity": self.peak_equity,
            "positions": copy.deepcopy(self.positions),
            "orders": copy.deepcopy(self.orders),
            "order_refs": {oid: o for oid, o in self.orders.items()},
            "trades_len": len(self.trades),
            "audit_len": len(self.audit),
            "processed_client_ids": copy.deepcopy(self.processed_client_ids),
            "session_order_counts": dict(self.session_order_counts),
            "tick_count": self.tick_count,
            "reconciliation": copy.deepcopy(self.reconciliation),
            "kill_switch": copy.deepcopy(self.kill_switch),
            "data_source": self.data_source,
            "stop_eval_done": dict(self.stop_eval_done),
        }

    def _rollback(self, snap) -> None:
        """P0-06: a failed durable save leaves no financial or operational
        trace behind (the kill switch is deliberately NOT part of this)."""
        self.cash = snap["cash"]
        self.peak_equity = snap["peak_equity"]
        self.positions = snap["positions"]
        saved_orders = snap["orders"]
        refs = snap["order_refs"]
        self.orders.clear()
        for oid, saved in saved_orders.items():
            obj = refs.get(oid)
            if obj is not None:
                obj.clear()
                obj.update(copy.deepcopy(saved))
                self.orders[oid] = obj
            else:
                self.orders[oid] = copy.deepcopy(saved)
        del self.trades[snap["trades_len"]:]
        del self.audit[snap["audit_len"]:]
        self.processed_client_ids = snap["processed_client_ids"]
        self.session_order_counts = snap["session_order_counts"]
        self.tick_count = snap["tick_count"]
        self.reconciliation = snap["reconciliation"]
        self.kill_switch = snap["kill_switch"]
        self.data_source = snap["data_source"]
        self.stop_eval_done = snap["stop_eval_done"]

    # ------------------------------------------------------------------
    # phase 1+2: intent -> risk decision -> queued
    # ------------------------------------------------------------------
    def submit_intent(self, intent) -> dict:
        """Validate + risk-check + queue an intent. Returns the order
        record (status queued / rejected / or the ORIGINAL outcome when
        the client_order_id was already processed with identical
        content). A failed durable save ROLLS BACK completely and raises
        ``durability_failure`` - a false acceptance is never returned."""
        if not isinstance(intent, dict):
            raise PaperOrderError("intent must be an object")
        symbol = intent.get("symbol")
        side = intent.get("side")
        qty = _strict_qty(intent.get("qty"))
        reduce_only = intent.get("reduce_only", False)
        if reduce_only not in (True, False):
            raise PaperOrderError("reduce_only must be true or false")
        client_order_id = intent.get("client_order_id")
        if client_order_id is not None:
            client_order_id = str(client_order_id)
            if not client_order_id or len(client_order_id) > 128:
                raise PaperOrderError("client_order_id must be 1..128 chars")
        if symbol not in self.symbols:
            raise PaperOrderError(
                f"unknown symbol {symbol!r}; known: {', '.join(self.symbols)}")
        if side not in SIDE_VALUES:
            raise PaperOrderError(f"side must be one of {SIDE_VALUES}")
        stop_dist = intent.get("stop_dist")
        if stop_dist is not None:
            if isinstance(stop_dist, bool) \
                    or not isinstance(stop_dist, (int, float)) \
                    or not math.isfinite(float(stop_dist)) \
                    or float(stop_dist) <= 0:
                raise PaperOrderError(
                    "stop_dist must be a positive finite price ratio")
            stop_dist = float(stop_dist)
        stop_basis = intent.get("stop_basis")
        if stop_basis is not None:
            stop_basis = str(stop_basis)[:64]
        origin_raw = intent.get("origin")
        fp_intent = {"symbol": symbol, "side": side, "qty": qty,
                     "reduce_only": reduce_only}
        for k in ("order_type", "tif"):
            if intent.get(k) is not None:
                fp_intent[k] = intent[k]
        if stop_dist is not None:
            fp_intent["stop_dist"] = stop_dist
            fp_intent["stop_basis"] = stop_basis
        fp = intent_fingerprint(fp_intent)

        with self._lock:
            # ---- P0-05 ORIGIN INTEGRITY (before idempotency) ----
            if origin_raw == "strategy":
                if not (client_order_id
                        and client_order_id.startswith("strategy|")
                        and len(client_order_id) > len("strategy|")):
                    self._audit("origin_spoof_refused",
                                client_order_id=client_order_id,
                                origin="strategy")
                    raise PaperOrderError(
                        "origin_spoof_refused: origin='strategy' requires "
                        "the deterministic client_order_id "
                        "'strategy|<event_id>'")
                origin = "strategy"
            else:
                # every non-strategy path is a MANUAL order; an arbitrary
                # origin label is never preserved
                origin = "manual"

            # --- C5/P0-08: idempotency is CONTENT-BOUND ---
            if client_order_id and client_order_id in self.processed_client_ids:
                stored = self.processed_client_ids[client_order_id]
                stored_fp = (stored.get("fingerprint")
                             if isinstance(stored, dict) else None)
                if stored_fp not in (None, fp):
                    self._audit("idempotency_key_conflict",
                                client_order_id=client_order_id,
                                expected=stored_fp, received=fp)
                    raise PaperOrderError(
                        "idempotency_key_conflict: client_order_id "
                        f"{client_order_id!r} was already used for a "
                        "DIFFERENT intent - a retried intent must carry "
                        "identical content")
                prev = self.orders[stored["order_id"]]
                self._audit("duplicate_intent_ignored",
                            client_order_id=client_order_id,
                            original_order_id=prev["order_id"],
                            original_status=prev["status"])
                return dict(prev)

            snap = self._snapshot()
            order_id = _uid("PO")
            ts = _utcnow()
            order = {
                "order_id": order_id,
                "client_order_id": client_order_id,
                "symbol": symbol, "side": side, "qty": qty,
                "status": "queued", "reason_code": None,
                "reduce_only": reduce_only,
                "origin": origin,
                "stop_dist": stop_dist,
                "stop_basis": stop_basis,
                "created_at": ts, "queued_at": ts,
                "submitted_at": ts,
                # C2: the event-clock watermark - the newest final bar
                # known at submit time; the fill needs a STRICTLY newer
                # final bar (next-open semantics)
                "decision_watermark": self._bar_ts(symbol),
                # C9: the data source this decision was made under
                "data_source": self.data_source,
                "_queued_epoch": time.time(),
                "fill": None, "rejected_at": None,
            }
            decision, reason = self._risk_decision(order)
            if not decision:
                order["status"] = "rejected"
                order["reason_code"] = reason
                order["rejected_at"] = _utcnow()
                self.orders[order_id] = order
                if client_order_id:
                    self._register_client_id(client_order_id, order_id, fp)
                self._audit("order_rejected", order_id=order_id,
                            symbol=symbol, side=side, qty=qty,
                            reason_code=reason, reduce_only=reduce_only,
                            origin=origin)
                if not self._persist():
                    self._rollback(snap)
                    self._audit("order_rolled_back",
                                reason="durability_failure",
                                symbol=symbol, side=side, qty=qty)
                    raise PaperOrderError(
                        "durability_failure: paper state could not be "
                        "persisted - the order was rolled back")
                return dict(order)

            self.orders[order_id] = order
            if client_order_id:
                self._register_client_id(client_order_id, order_id, fp)
            self._session_count_up(symbol)
            self._audit("order_queued", order_id=order_id, symbol=symbol,
                        side=side, qty=qty, reduce_only=reduce_only,
                        origin=origin, risk_decision="accepted",
                        decision_watermark=order["decision_watermark"],
                        data_source=order["data_source"])
            if not self._persist():
                self._rollback(snap)
                self._audit("order_rolled_back", reason="durability_failure",
                            symbol=symbol, side=side, qty=qty)
                raise PaperOrderError(
                    "durability_failure: paper state could not be persisted "
                    "- the order was rolled back")
            return dict(order)

    def _register_client_id(self, client_order_id, order_id, fingerprint):
        """C5: store the fingerprint WITH the id so a same-key/different-
        content retry is a loud conflict instead of a silent replay."""
        self.processed_client_ids[client_order_id] = \
            {"order_id": order_id, "fingerprint": fingerprint}

    # ------------------------------------------------------------------
    # session budget (C8)
    # ------------------------------------------------------------------
    def _session_id(self, symbol) -> str:
        if self.session_fn is None:
            return "_default"
        try:
            return str(self.session_fn(symbol)) or "_default"
        except Exception:  # noqa: BLE001 - never break trading on calendar
            return "_default"

    def _session_count_up(self, symbol) -> None:
        sid = self._session_id(symbol)
        self.session_order_counts[sid] = \
            self.session_order_counts.get(sid, 0) + 1

    def _session_count(self, symbol) -> int:
        return self.session_order_counts.get(self._session_id(symbol), 0)

    # ------------------------------------------------------------------
    # risk decision (pure)
    # ------------------------------------------------------------------
    def _risk_decision(self, order) -> tuple:
        """Pure decision step - returns (accepted, reason_code)."""
        sym, side, qty = order["symbol"], order["side"], order["qty"]
        pos_qty = self.positions.get(sym, {}).get("qty", 0.0)
        new_qty = pos_qty + (qty if side == "buy" else -qty)
        increases = (pos_qty == 0 and new_qty != 0) or \
            (pos_qty * new_qty < 0) or (abs(new_qty) > abs(pos_qty))
        # 1. C6: a degraded durable-save latch stops NEW exposure
        if not self.persistence_ok and increases:
            return False, "persistence_degraded"
        # 2. an open reconciliation breach stops NEW ENTRY (spec P1-1)
        if not self.reconciliation["ok"] and increases:
            return False, "reconciliation_breach"
        # 3. reduce_only must actually reduce
        if order["reduce_only"] and increases:
            return False, "reduce_only_violation"
        # 4. kill switch: no NEW exposure (reductions stay allowed)
        if self.kill_switch["active"] and increases \
                and not order["reduce_only"]:
            return False, "kill_switch_active"
        # 5. fresh FINAL price required for entry orders (stale/missing
        #    data must never produce an entry fill)
        px = self._valid_price(sym)
        if px is None and not order["reduce_only"]:
            return False, "no_valid_price_data"
        # 6. per-position cap: |notional| of the position after the fill
        #    <= max_position_pct * equity
        if px is not None:
            equity = self.equity()
            notional_after = abs(new_qty * px)
            if notional_after > self.max_position_pct * equity:
                return False, "position_cap_exceeded"
            # 7. gross exposure cap across all symbols
            gross = sum(abs(p["qty"] * self._last_px_or_avg(s))
                        for s, p in self.positions.items())
            delta = notional_after - abs(pos_qty * px)
            if (gross + max(delta, 0.0)) > self.gross_exposure_cap * equity:
                return False, "gross_exposure_cap_exceeded"
        # 8. C8: session order budget (a runaway loop cannot spam orders)
        if self._session_count(sym) >= self.max_orders_per_session:
            return False, "session_order_budget_exhausted"
        return True, None

    # ------------------------------------------------------------------
    # market data (C2/C3/C9)
    # ------------------------------------------------------------------
    def _bar_ts(self, symbol):
        rec = self.last_final_bar.get(symbol) or {}
        return rec.get("bar_ts")

    def _valid_price(self, symbol) -> float | None:
        """A price usable for RISK CHECKS: the latest final bar exists
        and its FIRST-ARRIVAL time is within max_price_age_sec. The fill
        itself additionally requires a newer bar than the order's
        watermark (see tick())."""
        rec = self.last_final_bar.get(symbol)
        if not rec or not rec.get("final"):
            return None
        try:
            age = time.time() - float(rec["received_at"])
        except (TypeError, ValueError):
            return None
        if age > self.max_price_age_sec:
            return None
        return float(rec["close"])

    def _last_px_or_avg(self, symbol) -> float:
        rec = self.last_final_bar.get(symbol) or {}
        return float(rec.get("close")
                     or self.positions.get(symbol, {}).get("avg_price")
                     or 0.0)

    def observe_price(self, symbol, price, ts=None, final=True,
                      received_at=None, bar=None, source=None):
        """Feed the broker a price/candle snapshot.

        C2/C3 contract:
        - ``final`` must be a real boolean;
        - ``ts`` is the BAR timestamp; the same ``ts`` re-observed keeps
          the original ``received_at`` (reads never renew freshness);
        - a STRICTLY older ``ts`` than the last observed bar is refused
          (stale data cannot go backwards), a future ``ts`` beyond the
          declared tolerance is refused;
        - ``bar`` may carry the full candle (open/high/low/close/volume)
          - the OPEN is the fill reference under next-open semantics;
        - ``source`` records where the prices came from (C9).

        v1.7 PAPER-05/PAPER-06/P0-03 hardening: timestamps are parsed
        into canonical UTC INSTANTS (Z / offsets / naive-as-UTC are
        equivalent; unparseable is refused), full candles are validated
        relationally BEFORE any state changes, and a newer PROVISIONAL
        candle is tracked separately from the last FINAL candle so stop
        monitoring can report itself honestly unavailable.
        """
        if symbol not in self.symbols:
            raise PaperOrderError(f"unknown symbol {symbol!r}")
        final = _strict_bool(final)
        price = _finite_positive(price)
        if ts is None:
            bar_ts = _utcnow()
            instant = parse_ts_instant(bar_ts)
        else:
            bar_ts = str(ts).strip()
            instant = parse_ts_instant(bar_ts)
        if instant.timestamp() - time.time() > FUTURE_BAR_TOLERANCE_SEC:
            raise PaperOrderError(
                f"unjustified future bar for {symbol}: {bar_ts} "
                f"is more than {FUTURE_BAR_TOLERANCE_SEC}s ahead")
        if bar is None:
            bar = {}
        if not isinstance(bar, dict):
            raise PaperOrderError("bar must be an object")
        # ---- PAPER-06: full-candle validation BEFORE any mutation ----
        o = _finite_positive(bar.get("open", price))
        h = _finite_positive(bar.get("high", price))
        lo = _finite_positive(bar.get("low", price))
        c = float(price)
        vol_raw = bar.get("volume", 0.0)
        if vol_raw is None:
            vol_raw = 0.0
        if isinstance(vol_raw, bool) or not isinstance(vol_raw, (int, float)) \
                or not math.isfinite(float(vol_raw)) \
                or float(vol_raw) < 0:
            raise PaperOrderError(
                f"invalid candle volume for {symbol}: {vol_raw!r} must "
                "be a finite non-negative number")
        volume = float(vol_raw)
        if h < max(o, c, lo):
            raise PaperOrderError(
                f"invalid candle for {symbol}: high {h} is below "
                f"open/close/low ({o}, {c}, {lo})")
        if lo > min(o, c, h):
            raise PaperOrderError(
                f"invalid candle for {symbol}: low {lo} is above "
                f"open/close/high ({o}, {c}, {h})")
        with self._lock:
            last_obs = self.last_observed_bar.get(symbol)
            last_fin = self.last_final_bar.get(symbol)
            if last_obs is None and last_fin is not None:
                last_obs = last_fin
            if last_obs is not None:
                obs_instant = parse_ts_instant(last_obs.get("bar_ts"))
                if instant == obs_instant:
                    # C3/PAPER-05: the SAME candle instant re-delivered -
                    # keep the ORIGINAL received_at and content; only a
                    # provisional -> final upgrade changes the record.
                    if final and not last_obs.get("final"):
                        rec = dict(last_obs)
                        rec.update({
                            "open": o, "high": h, "low": lo, "close": c,
                            "volume": volume, "final": True,
                            "source": (str(source) if source
                                       else last_obs.get("source")),
                        })
                        if source is not None:
                            self.data_source = str(source)
                        self.last_observed_bar[symbol] = rec
                        self.last_final_bar[symbol] = rec
                        self._update_peak_equity()
                        self._audit("price_observed", symbol=symbol,
                                    bar_ts=rec["bar_ts"], final=True,
                                    source=rec.get("source"),
                                    upgrade_from_provisional=True)
                    return
                if instant < obs_instant:
                    raise PaperOrderError(
                        f"stale bar for {symbol}: {bar_ts} is older than "
                        f"the last observed {last_obs.get('bar_ts')} - the "
                        "event clock never moves backwards")
            rec = {
                "bar_ts": bar_ts,
                "open": o, "high": h, "low": lo, "close": c,
                "volume": volume,
                "final": final,
                # C3: received_at advances ONLY on a genuinely new bar
                "received_at": float(received_at if received_at is not None
                                     else time.time()),
                "source": str(source) if source
                else (last_fin.get("source") if last_fin else
                      (last_obs.get("source") if last_obs else None)),
            }
            if source is not None:
                self.data_source = str(source)      # C9
            self.last_observed_bar[symbol] = rec
            if final:
                self.last_final_bar[symbol] = rec
                self._update_peak_equity()
            self._audit("price_observed", symbol=symbol, bar_ts=bar_ts,
                        final=final, source=rec["source"])

    # ------------------------------------------------------------------
    # phase 4+5+6: queued -> paper fill/reject -> position/ledger
    # ------------------------------------------------------------------
    @staticmethod
    def _bar_is_newer(bar_ts, watermark) -> bool:
        """C2/PAPER-05: strictly newer comparison between canonical UTC
        instants (never raw strings); legacy unparseable watermarks fall
        back to a lexical comparison."""
        if watermark is None:
            return True
        try:
            return parse_ts_instant(bar_ts) > parse_ts_instant(watermark)
        except PaperOrderError:
            return str(bar_ts) > str(watermark)

    def tick(self) -> list:
        """Evaluate every QUEUED order against the event clock (C2):
        an order fills ONLY on a final bar STRICTLY newer than its
        ``decision_watermark``, at that bar's OPEN (next-open semantics,
        same as the engine). Then evaluate the conservative OHLC
        protection stops (P0-03) on the newest final candle - at most
        once per (symbol, final-bar instant)."""
        fills = []
        with self._lock:
            self.tick_count += 1
            for order in list(self.orders.values()):
                if order["status"] != "queued":
                    continue
                sym = order["symbol"]
                bar = self.last_final_bar.get(sym)
                now = time.time()
                queued_age = now - (order.get("_queued_epoch") or now)
                if self.order_ttl_sec > 0 and queued_age > self.order_ttl_sec:
                    snap = self._snapshot()
                    order["status"] = "expired"
                    order["reason_code"] = "ttl_expired"
                    self._audit("order_expired", order_id=order["order_id"])
                    if not self._persist():
                        self._rollback(snap)
                        self._audit("order_rolled_back",
                                    order_id=order["order_id"],
                                    reason="durability_failure")
                    continue
                # C2: the fill gate - a FINAL bar strictly newer than the
                # decision watermark (None = fill on the first final bar)
                if bar is None or not bar.get("final"):
                    continue
                wm = order.get("decision_watermark")
                if not self._bar_is_newer(bar["bar_ts"], wm):
                    continue        # same candle / older: never fills
                if not order["reduce_only"] and wm is None:
                    # an entry with NO candle at submit time had no price
                    # to size against - refuse rather than fill blind
                    snap = self._snapshot()
                    order["status"] = "rejected"
                    order["reason_code"] = "no_valid_price_data"
                    order["rejected_at"] = _utcnow()
                    self._set_rejected_audit(order)
                    if not self._persist():
                        self._rollback(snap)
                        self._audit("order_rolled_back",
                                    order_id=order["order_id"],
                                    reason="durability_failure")
                    continue
                fills.extend(self._fill(order, bar))
            # P0-03: protection stops on the newest final candle
            fills.extend(self._evaluate_stops())
            # C7: periodic reconciliation (cheap relative to correctness)
            if self.auto_reconcile_every > 0 and \
                    self.tick_count % self.auto_reconcile_every == 0:
                self.reconcile()
        return fills

    def _set_rejected_audit(self, order, reason=None):
        order["rejected_at"] = order.get("rejected_at") or _utcnow()
        self._audit("order_rejected", order_id=order["order_id"],
                    symbol=order["symbol"], reason_code=reason
                    or order.get("reason_code"))

    # ------------------------------------------------------------------
    # the fill model (C2 next-open + C4 split accounting + B6 costs)
    # ------------------------------------------------------------------
    def _fill(self, order, bar) -> list:
        """Virtual fill at the NEW bar's OPEN under the SAME cost
        contract as the backtest engine (B6): half the assumed spread
        each way + slippage on top + commission once on the notional of
        each ledger record (C4 splits a flip into close+open records
        with pro-rata commission).

        v1.7 P0-03/P0-06: the fill is a DURABLE COMMIT - if the state
        cannot be persisted the whole fill (order, cash, positions,
        ledger, audit) is rolled back and nothing is reported as filled;
        a stop contract on the order anchors/re-anchors the position's
        protection at THIS paper fill price."""
        snap = self._snapshot()
        sym = order["symbol"]
        c = self.costs[sym]
        side = order["side"]
        qty = float(order["qty"])
        ref_price = float(bar["open"])           # C2: next-open semantics
        half_spread = ref_price * float(c["spread_bps"]) / 2.0 / 1e4
        slip = ref_price * float(c["slippage_bps"]) / 1e4
        exec_price = ref_price + half_spread + slip if side == "buy" \
            else ref_price - half_spread - slip
        total_commission = exec_price * qty * float(c["commission_bps"]) \
            / 1e4
        fill_id = _uid("PF")
        base = {
            "fill_id": fill_id, "order_id": order["order_id"],
            "symbol": sym, "side": side, "qty": qty,
            "ref_price": round(ref_price, 8),
            "exec_price": round(exec_price, 8),
            "spread_bps": round(float(c["spread_bps"]), 6),
            "slippage_bps": round(float(c["slippage_bps"]), 6),
            "commission_bps": round(float(c["commission_bps"]), 6),
            "cost_multiplier": float(c.get("cost_multiplier", 1.0)),
            "cost_basis": "assumed",       # never a real market execution
            # C2.5: the full candle evidence travels with the fill
            "bar_ts": bar["bar_ts"],
            "bar_open": round(float(bar["open"]), 8),
            "bar_high": round(float(bar["high"]), 8),
            "bar_low": round(float(bar["low"]), 8),
            "bar_close": round(float(bar["close"]), 8),
            "bar_source": bar.get("source"),
            "bar_final": True,
            "filled_at": _utcnow(),
        }

        pos = self.positions.setdefault(sym, {"qty": 0.0,
                                              "avg_price": 0.0,
                                              "realized_pnl": 0.0})
        old_qty = float(pos["qty"])
        signed = qty if side == "buy" else -qty
        # the gross realized PnL of a closing leg (informational, like
        # the engine's ledger: the record carries realized_pnl gross
        # and its own commission separately)
        close_qty = min(qty, abs(old_qty)) if old_qty != 0 and \
            (signed > 0) != (old_qty > 0) else 0.0
        leg_realized = round(
            (exec_price - float(pos["avg_price"])) * close_qty
            * (1.0 if old_qty > 0 else -1.0), 8) if close_qty else 0.0
        records = []
        if close_qty and abs(signed) > abs(old_qty):
            # ---- C4: a FLIP splits into close + open records ----
            flip_close_qty = abs(old_qty)
            open_qty = abs(signed) - abs(old_qty)
            comm_close = total_commission * flip_close_qty / qty
            comm_open = total_commission - comm_close
            records = [
                {**base, "kind": "flip_close",
                 "qty": round(flip_close_qty, 8),
                 "notional": round(exec_price * flip_close_qty, 8),
                 "commission": round(comm_close, 8),
                 "realized_pnl": leg_realized},
                {**base, "kind": "flip_open",
                 "side": side, "qty": round(open_qty, 8),
                 "notional": round(exec_price * open_qty, 8),
                 "commission": round(comm_open, 8),
                 "realized_pnl": 0.0},
            ]
        elif close_qty:
            records = [{**base, "kind": "close", "qty": qty,
                        "notional": round(exec_price * qty, 8),
                        "commission": round(total_commission, 8),
                        "realized_pnl": leg_realized}]
        elif old_qty == 0:
            records = [{**base, "kind": "open", "qty": qty,
                        "notional": round(exec_price * qty, 8),
                        "commission": round(total_commission, 8),
                        "realized_pnl": 0.0}]
        else:
            records = [{**base, "kind": "add", "qty": qty,
                        "notional": round(exec_price * qty, 8),
                        "commission": round(total_commission, 8),
                        "realized_pnl": 0.0}]

        # apply through the SINGLE accounting rule (C7 replay uses the
        # same function - the books cannot diverge by construction)
        acc = {"cash": self.cash,
               "positions": {s: {"qty": float(p.get("qty", 0.0)),
                                 "avg": float(p.get("avg_price", 0.0)),
                                 "realized": float(p.get("realized_pnl",
                                                         0.0))}
                             for s, p in self.positions.items()}}
        for rec in records:
            _apply_record(acc, rec)
            trade = {**rec}
            self.trades.append(trade)
        self.cash = round(acc["cash"], 8)
        for s, p in acc["positions"].items():
            live = self.positions.setdefault(s, {"qty": 0.0,
                                                 "avg_price": 0.0,
                                                 "realized_pnl": 0.0})
            live["qty"] = p["qty"]
            live["avg_price"] = round(p["avg"], 8)
            live["realized_pnl"] = round(p["realized"], 8)

        # ---- P0-03: protection stop anchoring ------------------------
        # v1.8 exec-spec: every anchor/re-anchor/cancel carries the FULL
        # audit identity - stop_id, position_id, position_generation,
        # source_event_id - and emits its own audit event.
        live = self.positions.setdefault(
            sym, {"qty": 0.0, "avg_price": 0.0, "realized_pnl": 0.0})
        new_qty = float(live.get("qty", 0.0))
        stop_dist = order.get("stop_dist")
        stop_basis = order.get("stop_basis")
        exec_px = round(exec_price, 8)
        _co_id = order.get("client_order_id")
        _src_evt = (_co_id[len("strategy|"):]
                    if isinstance(_co_id, str)
                    and _co_id.startswith("strategy|")
                    else None)
        if abs(new_qty) < 1e-12:
            # full close / flat: the protection is DELETED (never left
            # behind as a phantom stop on a flat position)
            if live.get("stop_price") is not None:
                self._audit(
                    "stop_cancelled", symbol=sym,
                    stop_id=live.get("stop_id"),
                    position_id=_position_id(
                        sym, live.get("position_generation", 0)),
                    position_generation=live.get("position_generation", 0),
                    qty=0.0, reason="position_closed",
                    source_event_id=_src_evt or
                    live.get("source_event_id"),
                    stop_price=round(float(live["stop_price"]), 8),
                    stop_dist=live.get("stop_dist"),
                    stop_basis=live.get("stop_basis"))
            for k in ("stop_price", "stop_dist", "stop_basis",
                      "entry_bar_ts", "stop_id", "source_event_id"):
                live.pop(k, None)
        else:
            flipped = old_qty != 0.0 and (old_qty > 0) != (new_qty > 0)
            fresh = old_qty == 0.0 or flipped
            if flipped and live.get("stop_price") is not None:
                # a REVERSE closes the OLD generation in the same
                # order that opens the new one: the old protection is
                # cancelled WITH an audit record before the new
                # generation anchors (spec: reverse = close old
                # generation + new stop, both visible in the audit)
                self._audit(
                    "stop_cancelled", symbol=sym,
                    stop_id=live.get("stop_id"),
                    position_id=_position_id(
                        sym, live.get("position_generation", 0) or 0),
                    position_generation=(
                        live.get("position_generation", 0) or 0),
                    qty=round(abs(old_qty), 8),
                    reason="position_reversed",
                    source_event_id=_src_evt or
                    live.get("source_event_id"),
                    stop_price=round(float(live["stop_price"]), 8),
                    stop_dist=live.get("stop_dist"),
                    stop_basis=live.get("stop_basis"))
            if fresh:
                # a NEW position generation opens (fresh entry or a
                # reverse closed the old generation and opened a new one)
                gen = int(live.get("position_generation", 0) or 0) + 1
                live["position_generation"] = gen
                live["source_event_id"] = _src_evt or \
                    live.get("source_event_id")
            else:
                gen = int(live.get("position_generation", 0) or 0)
            if fresh or abs(new_qty) > abs(old_qty) + 1e-12:
                # new position, reverse, or same-direction ADD: anchor
                # (or re-anchor) at THIS fill's paper exec price
                reanchor = not fresh
                if stop_dist is not None:
                    direction = 1.0 if new_qty > 0 else -1.0
                    live["stop_price"] = round(
                        exec_px * (1.0 - direction * float(stop_dist)), 8)
                    live["stop_dist"] = float(stop_dist)
                    live["stop_basis"] = stop_basis
                    live["stop_id"] = _stop_id(sym, gen, order)
                    live["source_event_id"] = live.get("source_event_id") \
                        or _src_evt
                    self._audit(
                        "stop_reanchored" if reanchor else "stop_anchored",
                        symbol=sym,
                        stop_id=live["stop_id"],
                        position_id=_position_id(sym, gen),
                        position_generation=gen,
                        side="long" if new_qty > 0 else "short",
                        qty=round(abs(new_qty), 8), fill_price=exec_px,
                        stop_price=live["stop_price"],
                        stop_dist=live["stop_dist"],
                        stop_ratio=live["stop_dist"],
                        stop_basis=stop_basis,
                        source_event_id=live.get("source_event_id"),
                        order_id=order.get("order_id"))
                elif fresh:
                    # a fresh/reversed position without a stop contract
                    for k in ("stop_price", "stop_dist", "stop_basis",
                              "stop_id"):
                        live.pop(k, None)
            # partial reduce: the existing stop is KEPT untouched
            if fresh:
                live["entry_bar_ts"] = bar["bar_ts"]
                if order.get("client_order_id"):
                    live["client_order_id"] = order.get("client_order_id")

        self._update_peak_equity()
        order["status"] = "filled"
        order["fill"] = {**records[0]}
        if len(records) > 1:
            order["fill"]["flip_open"] = {**records[1]}
        self._audit("order_filled", order_id=order["order_id"],
                     fill_id=fill_id, symbol=sym, side=side,
                     qty=qty, ref_price=base["ref_price"],
                     exec_price=base["exec_price"],
                     commission=round(total_commission, 8),
                     cost_basis="assumed", bar_ts=bar["bar_ts"],
                     bar_source=bar.get("source"),
                     legs=[r["kind"] for r in records])
        # C7: reconcile after EVERY fill
        self.reconcile()
        if not self._persist():
            # P0-06: a failed save is a failed FILL - roll everything
            # back (order stays queued and retries after the write
            # recovers); no phantom cash/position/ledger trace remains.
            self._rollback(snap)
            self._audit("fill_rolled_back", order_id=order["order_id"],
                        symbol=sym, reason="durability_failure")
            return []
        return [{**r} for r in records]

    # ------------------------------------------------------------------
    # P0-03: protection stops (conservative OHLC proxy)
    # ------------------------------------------------------------------
    @staticmethod
    def _stop_hit(pos, bar):
        """Return (trigger, reference_price) or None. A gap through the
        level fills at the candle OPEN (gap_through); an intrabar touch
        fills at the stop level (stop)."""
        qty = float(pos.get("qty", 0.0))
        stop = float(pos["stop_price"])
        o = float(bar["open"])
        h = float(bar["high"])
        lo = float(bar["low"])
        if qty > 0:
            if o <= stop:
                return "gap_through", o
            if lo <= stop:
                return "stop", stop
        elif qty < 0:
            if o >= stop:
                return "gap_through", o
            if h >= stop:
                return "stop", stop
        return None

    def _stop_close(self, sym, pos, bar, trigger, ref_price, snap):
        """Execute a protection-stop full close (P0-03). Returns the
        trade record dict, or None when the durable commit failed (the
        snapshot is rolled back and the position/stop stay intact)."""
        old_qty = float(pos.get("qty", 0.0))
        qty = abs(old_qty)
        side = "sell" if old_qty > 0 else "buy"
        c = self.costs[sym]
        stop_price = float(pos["stop_price"])
        half_spread = ref_price * float(c["spread_bps"]) / 2.0 / 1e4
        slip_bps = float(c["slippage_bps"]) * float(self.stop_slippage_mult)
        slip = ref_price * slip_bps / 1e4
        exec_price = ref_price + half_spread + slip if side == "buy" \
            else ref_price - half_spread - slip
        commission = exec_price * qty * float(c["commission_bps"]) / 1e4
        avg_price = float(pos.get("avg_price", 0.0))
        leg_realized = round(
            (exec_price - avg_price) * qty
            * (1.0 if old_qty > 0 else -1.0), 8)
        fill_id = _uid("PF")
        # v1.8 exec-spec P0-03: the FULL stop audit identity travels on
        # the trade record AND the audit event - stop_id, position_id,
        # position_generation, source_event_id, trigger_bar_ts,
        # trigger_reason, stop_ratio, execution_price, slippage, status.
        gen = int(pos.get("position_generation", 0) or 0)
        rec = {
            "fill_id": fill_id, "order_id": None,
            "client_order_id": pos.get("client_order_id"),
            "kind": "stop_close", "symbol": sym, "side": side,
            "qty": round(qty, 8),
            "ref_price": round(ref_price, 8),
            "price": round(exec_price, 8),
            "exec_price": round(exec_price, 8),
            "notional": round(exec_price * qty, 8),
            "commission": round(commission, 8),
            "realized_pnl": leg_realized,
            "spread_bps": round(float(c["spread_bps"]), 6),
            "slippage_bps": round(slip_bps, 6),
            "commission_bps": round(float(c["commission_bps"]), 6),
            "cost_multiplier": float(c.get("cost_multiplier", 1.0)),
            "cost_basis": "assumed",
            "bar_ts": bar["bar_ts"],
            "bar_open": round(float(bar["open"]), 8),
            "bar_high": round(float(bar["high"]), 8),
            "bar_low": round(float(bar["low"]), 8),
            "bar_close": round(float(bar["close"]), 8),
            "bar_source": bar.get("source"),
            "bar_final": True,
            "stop_id": pos.get("stop_id"),
            "position_id": _position_id(sym, gen),
            "position_generation": gen,
            "source_event_id": pos.get("source_event_id"),
            "stop_price": round(stop_price, 8),
            "stop_dist": pos.get("stop_dist"),
            "stop_ratio": pos.get("stop_dist"),
            "stop_basis": pos.get("stop_basis"),
            "stop_trigger": trigger,
            "trigger_bar_ts": bar["bar_ts"],
            "trigger_reason": trigger,
            "execution_price": round(exec_price, 8),
            "slippage": round(
                (half_spread + slip) if side == "buy"
                else -(half_spread + slip), 8),
            "status": "triggered",
            "fill_kind": "intrabar_stop",
            "fill_evidence": "OHLC conservative proxy",
            "filled_at": _utcnow(),
        }
        acc = {"cash": self.cash,
               "positions": {s: {"qty": float(p.get("qty", 0.0)),
                                 "avg": float(p.get("avg_price", 0.0)),
                                 "realized": float(p.get("realized_pnl",
                                                         0.0))}
                             for s, p in self.positions.items()}}
        _apply_record(acc, rec)
        self.trades.append({**rec})
        self.cash = round(acc["cash"], 8)
        for s, p in acc["positions"].items():
            live = self.positions.setdefault(
                s, {"qty": 0.0, "avg_price": 0.0, "realized_pnl": 0.0})
            live["qty"] = p["qty"]
            live["avg_price"] = round(p["avg"], 8)
            live["realized_pnl"] = round(p["realized"], 8)
        live = self.positions.get(sym)
        if live is not None and abs(float(live.get("qty", 0.0))) < 1e-12:
            # the stop CLOSED the position: cancel the protection WITH a
            # terminal audit record (reason=stop_triggered)
            self._audit(
                "stop_cancelled", symbol=sym, stop_id=pos.get("stop_id"),
                position_id=_position_id(sym, gen),
                position_generation=gen,
                qty=0.0, reason="stop_triggered",
                source_event_id=pos.get("source_event_id"),
                stop_price=round(stop_price, 8),
                stop_dist=pos.get("stop_dist"),
                stop_basis=pos.get("stop_basis"))
            for k in ("stop_price", "stop_dist", "stop_basis",
                      "entry_bar_ts", "stop_id", "source_event_id"):
                live.pop(k, None)
        self._update_peak_equity()
        self._audit(
            "stop_filled", symbol=sym, side=side, qty=round(qty, 8),
            fill_id=fill_id, stop_id=pos.get("stop_id"),
            position_id=_position_id(sym, gen),
            position_generation=gen,
            source_event_id=pos.get("source_event_id"),
            stop_price=round(stop_price, 8), stop_trigger=trigger,
            trigger_bar_ts=bar["bar_ts"], trigger_reason=trigger,
            stop_ratio=pos.get("stop_dist"),
            exec_price=round(exec_price, 8),
            execution_price=round(exec_price, 8),
            slippage=rec["slippage"],
            commission=round(commission, 8),
            status="triggered", bar_ts=bar["bar_ts"])
        self.reconcile()
        if not self._persist():
            self._rollback(snap)
            self._audit("fill_rolled_back", symbol=sym,
                        reason="durability_failure",
                        fill_kind="intrabar_stop")
            return None
        return {**rec}

    def _evaluate_stops(self) -> list:
        """P0-03: evaluate every open protected position against the
        newest FINAL candle - at most ONCE per (symbol, final-bar
        instant, position generation). A newer PROVISIONAL candle never
        triggers a stop; it leaves the stop intact and records an honest
        audited ``stop_monitoring_unavailable`` (reason=no_final_candle)."""
        fills = []
        protected = [s for s, p in self.positions.items()
                     if p.get("qty") and p.get("stop_price") is not None]
        for sym in protected:
            pos = self.positions.get(sym)
            if not pos or not pos.get("qty") or \
                    pos.get("stop_price") is None:
                continue
            final = self.last_final_bar.get(sym)
            obs = self.last_observed_bar.get(sym)
            if obs is not None and not obs.get("final"):
                fin_dt = (parse_ts_instant(final["bar_ts"])
                          if final else None)
                obs_dt = parse_ts_instant(obs["bar_ts"])
                if fin_dt is None or obs_dt > fin_dt:
                    akey = f"{sym}|{obs_dt.isoformat()}|{obs.get('bar_ts')}"
                    if akey not in self._stop_unavail_audited:
                        self._stop_unavail_audited.add(akey)
                        self._audit(
                            "stop_monitoring_unavailable", symbol=sym,
                            reason="no_final_candle",
                            bar_ts=obs.get("bar_ts"),
                            stop_price=round(float(pos["stop_price"]), 8))
                    continue
            if final is None or not final.get("final"):
                continue
            instant = parse_ts_instant(final["bar_ts"])
            # v1.8 exec-spec P0-03: one evaluation per (symbol, final
            # bar instant, position GENERATION). The legacy v1.7 key
            # (symbol|instant) is still honoured on read so a state
            # persisted before the generation field was added keeps its
            # at-most-once guarantee after the upgrade.
            gen = int(pos.get("position_generation", 0) or 0)
            legacy_key = f"{sym}|{instant.isoformat()}"
            key = f"{legacy_key}|{gen}"
            if key in self.stop_eval_done or \
                    legacy_key in self.stop_eval_done:
                continue
            snap = self._snapshot()
            hit = self._stop_hit(pos, final)
            self.stop_eval_done[key] = True
            self.stop_eval_done[legacy_key] = True
            if hit is None:
                if not self._persist():
                    self._rollback(snap)
                    self._audit("stop_eval_rolled_back", symbol=sym,
                                reason="durability_failure")
                continue
            trigger, ref_price = hit
            rec = self._stop_close(sym, pos, final, trigger, ref_price,
                                   snap)
            if rec is not None:
                fills.append(rec)
        return fills

    @staticmethod
    def _leg_realized(rec) -> float:
        """Deprecated helper kept for callers reading the gross realized
        of a closing leg; opening legs report 0."""
        return float(rec.get("realized_pnl", 0.0) or 0.0)

    # ------------------------------------------------------------------
    # reconciliation (C7)
    # ------------------------------------------------------------------
    def reconcile(self) -> dict:
        """Recompute balances from the trade ledger and compare over the
        UNION of ledger and position symbols. Any mismatch opens a
        breach that blocks new entries + alerts."""
        with self._lock:
            acc = {"cash": self.initial_cash, "positions": {}}
            invalid = []
            known = set(self.symbols)
            for t in self.trades:
                t_px = t.get("price", t.get("exec_price"))
                if t.get("symbol") not in known \
                        or t.get("side") not in SIDE_VALUES \
                        or not isinstance(t.get("qty"), (int, float)) \
                        or not math.isfinite(float(t.get("qty", 0))) \
                        or not isinstance(t_px, (int, float)) \
                        or not math.isfinite(float(t_px)):
                    invalid.append({"field": "trade_record",
                                    "record": str(t.get("fill_id"))})
                    continue
                _apply_record(acc, t)
            mismatches = list(invalid)
            if abs(round(acc["cash"], 6) - round(self.cash, 6)) > 1e-6:
                mismatches.append({"field": "cash",
                                   "ledger": round(acc["cash"], 6),
                                   "account": round(self.cash, 6)})
            # C7: the UNION of ledger symbols and live positions
            for s in set(acc["positions"]) | set(self.positions):
                ledger_p = acc["positions"].get(s, {"qty": 0.0, "avg": 0.0,
                                                     "realized": 0.0})
                live = self.positions.get(s) or {}
                live_qty = float(live.get("qty", 0.0))
                live_avg = float(live.get("avg_price", 0.0))
                live_real = float(live.get("realized_pnl", 0.0))
                if abs(ledger_p["qty"] - live_qty) > 1e-9:
                    mismatches.append({"field": f"position_qty:{s}",
                                       "ledger": ledger_p["qty"],
                                       "account": live_qty})
                if abs(ledger_p["avg"] - live_avg) > 1e-6:
                    mismatches.append({"field": f"position_avg:{s}",
                                       "ledger": round(ledger_p["avg"], 8),
                                       "account": round(live_avg, 8)})
                if abs(ledger_p["realized"] - live_real) > 1e-6:
                    mismatches.append({"field": f"realized_pnl:{s}",
                                       "ledger": round(ledger_p["realized"],
                                                       8),
                                       "account": round(live_real, 8)})
            # C7: orphan client-order mappings
            orphan_maps = [cid for cid, v in
                           (self.processed_client_ids or {}).items()
                           if not isinstance(v, dict)
                           or v.get("order_id") not in self.orders]
            if orphan_maps:
                mismatches.append({"field": "orphan_client_order_ids",
                                   "ids": orphan_maps[:10]})
            ok = not mismatches
            self.reconciliation = {
                "ok": ok, "checked_at": _utcnow(),
                "breach": None if ok else {"mismatches": mismatches},
                "last_check": {"orders": len(self.orders),
                               "trades": len(self.trades),
                               "cash": round(self.cash, 2),
                               "equity": self.equity()},
            }
            self._audit("reconciliation", ok=ok,
                        mismatches=None if ok else mismatches)
            breach_persisted = True
            if not ok:
                # C7: a breach blocks NEW exposure (risk-reducing stays
                # possible) - persisted so it survives restart. v1.9
                # (P0-06 close-out): the save's RESULT is returned - a
                # breach that could not be saved is a live safety fact
                # the caller must surface, never a silent loss.
                breach_persisted = self._persist()
            result = dict(self.reconciliation)
            result["breach_persisted"] = breach_persisted
            return result

    # ------------------------------------------------------------------
    # kill switch
    # ------------------------------------------------------------------
    def activate_kill_switch(self, operator="unknown", reason="not given"):
        """v1.9 (P0-06 close-out): the switch ALWAYS latches in memory
        first (the safe direction - a failed save can never unblock
        trading), but the return value states honestly whether that
        activation is DURABLE. Callers reporting success MUST read
        ``persisted``: ``persisted=False`` means the switch may be
        inactive again after a restart (the in-memory account stays
        safe - it blocks new exposure either way)."""
        with self._lock:
            self.kill_switch = {"active": True,
                                "activated_at": _utcnow(),
                                "operator": str(operator)[:80],
                                "reason": str(reason)[:300]}
            self._audit("kill_switch_activated", operator=str(operator)[:80],
                        reason=str(reason)[:300])
            persisted = self._persist()
            return {"active": True, "persisted": persisted,
                    "persistence_ok": self.persistence_ok}

    def deactivate_kill_switch(self, operator="unknown",
                                reason="not given"):
        """v1.9 (P0-06 close-out): the deactivation is reported together
        with its durability. A failed save means the DURABLE copy still
        holds an ACTIVE switch - after a restart the account comes
        back SAFE (switch active). The response must say so instead of
        a plain success."""
        with self._lock:
            self.kill_switch.update({"active": False})
            self._audit("kill_switch_deactivated",
                        operator=str(operator)[:80],
                        reason=str(reason)[:300])
            persisted = self._persist()
            return {"active": self.kill_switch["active"],
                    "persisted": persisted,
                    "persistence_ok": self.persistence_ok}

    # ------------------------------------------------------------------
    # persistence: atomic save + VALIDATED restore (C6)
    # ------------------------------------------------------------------
    def _serializable(self) -> dict:
        orders = []
        for o in self.orders.values():
            o2 = {k: v for k, v in o.items() if not k.startswith("_")}
            o2["_queued_epoch"] = o.get("_queued_epoch")
            orders.append(o2)
        return {
            "schema_version": PAPER_SCHEMA_VERSION,
            "saved_at": _utcnow(),
            "initial_cash": self.initial_cash,
            "cash": self.cash,
            "positions": self.positions,
            "orders": orders,
            "trades": self.trades,
            "audit": self.audit,
            "processed_client_ids": self.processed_client_ids,
            "kill_switch": self.kill_switch,
            "reconciliation": self.reconciliation,
            "session_order_counts": self.session_order_counts,
            "data_source": self.data_source,
            "tick_count": self.tick_count,
            "audit_chain_sha": self.audit_chain_sha,
            "audit_archive_seq": self.audit_archive_seq,
            # v1.7 P0-03: committed market data + stop-evaluation state
            # survive a restart (an already-evaluated final candle is
            # never evaluated twice, a provisional newer candle stays
            # visible as monitoring-unavailable).
            "last_final_bar": self.last_final_bar,
            "last_observed_bar": self.last_observed_bar,
            "stop_eval_done": self.stop_eval_done,
            # v1.7 P0-11: paper account-of-record equity high-water mark
            "peak_equity": self.peak_equity,
        }

    def save_state(self, path=None) -> str:
        """Atomic save (tmp + flush + fsync + os.replace)."""
        target = path or self.state_path
        if not target:
            return ""
        with self._lock:
            payload = json.dumps(self._serializable(), indent=1)
            os.makedirs(os.path.dirname(os.path.abspath(target)) or ".",
                        exist_ok=True)
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        return target

    @staticmethod
    def _validate_state(data, symbols) -> None:
        """C6.4: validate the persisted state BEFORE it becomes the
        account - types, finite financials, known symbols, ID
        consistency. Raises PaperStateError on ANY corruption."""
        def _num(v, what):
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(float(v)):
                raise PaperStateError(f"{what} is not a finite number")
            return float(v)

        if not isinstance(data, dict):
            raise PaperStateError("state is not an object")
        if data.get("schema_version") not in (1, 2, 3):
            raise PaperStateError(
                f"paper state schema {data.get('schema_version')!r} is "
                "not supported")
        known = set(symbols)
        _num(data.get("initial_cash", 0), "initial_cash")
        _num(data.get("cash", 0), "cash")
        if data.get("peak_equity") is not None:
            if _num(data.get("peak_equity"), "peak_equity") <= 0:
                raise PaperStateError("peak_equity must be positive")
        pos = data.get("positions", {})
        if not isinstance(pos, dict):
            raise PaperStateError("positions must be an object")
        for sym, p in pos.items():
            if sym not in known:
                raise PaperStateError(f"position for unknown symbol {sym!r}")
            if not isinstance(p, dict):
                raise PaperStateError(f"position {sym} is not an object")
            _num(p.get("qty", 0), f"positions.{sym}.qty")
            _num(p.get("avg_price", 0), f"positions.{sym}.avg_price")
            _num(p.get("realized_pnl", 0),
                  f"positions.{sym}.realized_pnl")
            # v1.7 P0-03: protection fields are optional but, when
            # present, must be finite positive financials.
            if p.get("stop_price") is not None:
                if _num(p.get("stop_price"),
                        f"positions.{sym}.stop_price") <= 0:
                    raise PaperStateError(
                        f"positions.{sym}.stop_price must be positive")
            if p.get("stop_dist") is not None:
                if _num(p.get("stop_dist"),
                        f"positions.{sym}.stop_dist") <= 0:
                    raise PaperStateError(
                        f"positions.{sym}.stop_dist must be positive")
        for key in ("last_final_bar", "last_observed_bar"):
            bars = data.get(key, {})
            if bars is None:
                bars = {}
            if not isinstance(bars, dict):
                raise PaperStateError(f"{key} must be an object")
            for bsym, brec in bars.items():
                if not isinstance(brec, dict):
                    raise PaperStateError(
                        f"{key}[{bsym}] must be an object")
                if brec.get("bar_ts") is not None:
                    try:
                        parse_ts_instant(brec.get("bar_ts"))
                    except PaperOrderError:
                        raise PaperStateError(
                            f"{key}[{bsym}].bar_ts is not a valid "
                            "timestamp") from None
        stop_done = data.get("stop_eval_done", {})
        if not isinstance(stop_done, dict):
            raise PaperStateError("stop_eval_done must be an object")
        orders = data.get("orders", [])
        if not isinstance(orders, list):
            raise PaperStateError("orders must be a list")
        order_ids = set()
        for o in orders:
            if not isinstance(o, dict) or not o.get("order_id"):
                raise PaperStateError("order record without order_id")
            if o["order_id"] in order_ids:
                raise PaperStateError(f"duplicate order_id "
                                       f"{o['order_id']!r}")
            order_ids.add(o["order_id"])
            if o.get("symbol") not in known:
                raise PaperStateError(
                    f"order {o['order_id']} has unknown symbol")
            _num(o.get("qty", 0), f"order {o['order_id']} qty")
            if o.get("stop_dist") is not None:
                if _num(o.get("stop_dist"),
                        f"order {o['order_id']} stop_dist") <= 0:
                    raise PaperStateError(
                        f"order {o['order_id']} stop_dist must be positive")
        trades = data.get("trades", [])
        if not isinstance(trades, list):
            raise PaperStateError("trades must be a list")
        for t in trades:
            if not isinstance(t, dict):
                raise PaperStateError("trade record is not an object")
            if t.get("symbol") not in known:
                raise PaperStateError(
                    f"trade for unknown symbol {t.get('symbol')!r}")
            if t.get("side") not in SIDE_VALUES:
                raise PaperStateError(
                    f"trade {t.get('fill_id')} has invalid side")
            _num(t.get("qty", 0), f"trade {t.get('fill_id')} qty")
            _num(t.get("price", 0), f"trade {t.get('fill_id')} price")
            _num(t.get("commission", 0),
                 f"trade {t.get('fill_id')} commission")
            _num(t.get("notional", 0),
                 f"trade {t.get('fill_id')} notional")
            if t.get("order_id") and t["order_id"] not in order_ids:
                raise PaperStateError(
                    f"trade {t.get('fill_id')} references unknown order "
                    f"{t.get('order_id')!r}")
        pcids = data.get("processed_client_ids", {})
        if not isinstance(pcids, dict):
            raise PaperStateError("processed_client_ids must be an object")
        for cid, v in pcids.items():
            oid = v.get("order_id") if isinstance(v, dict) else v
            if oid not in order_ids:
                raise PaperStateError(
                    f"client_order_id {cid!r} references unknown order "
                    f"{oid!r} (orphan mapping)")
        if not isinstance(data.get("audit", []), list):
            raise PaperStateError("audit must be a list")
        sess = data.get("session_order_counts", {})
        if not isinstance(sess, dict):
            raise PaperStateError("session_order_counts must be an object")
        for sid, n in sess.items():
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise PaperStateError(
                    f"session count for {sid!r} is not a valid counter")

    @classmethod
    def restore(cls, path, *, symbols, costs=None, **kwargs) -> "PaperBroker":
        """Reload the paper account after a restart.

        C6 contract:
        - the state is VALIDATED first (types, finite financials, known
          symbols, ID consistency);
        - schema v1 files are migrated explicitly (client-id map gains
          fingerprints, session counts gain buckets);
        - QUEUED orders are cancelled with an explicit audit event -
          old orders are NEVER re-executed;
        - on ANY corruption the file is quarantined as
          ``<path>.corrupt-<ts>`` and startup REFUSES - a fresh account
          is never silently opened on top of unexplainable state."""
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        try:
            cls._validate_state(data, symbols)
        except PaperStateError:
            quarantine = f"{path}.corrupt-{int(time.time())}"
            os.replace(path, quarantine)
            raise PaperStateError(
                "paper state failed validation - the file was moved to "
                f"{quarantine}; restore it deliberately or remove it "
                "(a corrupt account is never silently replaced with a "
                "fresh one)") from None
        if data.get("schema_version") == 1:
            data = cls._migrate_v1(data)
        # C6: a restored broker keeps persisting to the file it came
        # from (unless the caller pins a different state_path)
        if "state_path" not in kwargs:
            kwargs = {**kwargs, "state_path": path}
        broker = cls(symbols=symbols, costs=costs,
                     initial_cash=data.get("initial_cash", 100000.0),
                     **kwargs)
        with broker._lock:
            broker.cash = float(data.get("cash", broker.initial_cash))
            broker.positions = dict(data.get("positions", {}))
            broker.trades = list(data.get("trades", []))
            broker.audit = list(data.get("audit", []))
            broker.processed_client_ids = \
                dict(data.get("processed_client_ids", {}))
            broker.kill_switch = data.get("kill_switch", broker.kill_switch)
            broker.reconciliation = data.get("reconciliation",
                                              broker.reconciliation)
            broker.session_order_counts = dict(
                data.get("session_order_counts", {}))
            broker.data_source = data.get("data_source")
            broker.tick_count = int(data.get("tick_count", 0))
            broker.audit_chain_sha = data.get("audit_chain_sha",
                                              "GENESIS")
            broker.audit_archive_seq = int(
                data.get("audit_archive_seq", 0))
            # v1.7 P0-03: restore the committed market data and the
            # stop-evaluation state together with the account.
            broker.last_final_bar = {
                s: dict(v) for s, v in
                (data.get("last_final_bar") or {}).items()
                if s in broker.symbols}
            broker.last_observed_bar = {
                s: dict(v) for s, v in
                (data.get("last_observed_bar") or {}).items()
                if s in broker.symbols}
            broker.stop_eval_done = dict(data.get("stop_eval_done") or {})
            # P0-11: restore the paper equity high-water mark; a legacy
            # state without it starts from the higher of initial cash
            # and the restored equity, never from an invented lower bar.
            saved_peak = data.get("peak_equity")
            broker.peak_equity = (float(saved_peak) if saved_peak
                                  is not None else max(
                                      broker.initial_cash,
                                      broker.equity()))
            if broker.equity() > broker.peak_equity:
                broker.peak_equity = broker.equity()
            cancelled = 0
            resumed = 0
            for o in data.get("orders", []):
                o = dict(o)
                if o.get("status") == "queued":
                    cid = o.get("client_order_id")
                    is_strategy = (
                        o.get("origin") == "strategy"
                        and isinstance(cid, str)
                        and cid.startswith("strategy|")
                        and len(cid) > len("strategy|"))
                    if is_strategy:
                        # P0-07: a queued STRATEGY order has a
                        # deterministic content-bound identity - it
                        # survives the restart (re-delivery replays).
                        resumed += 1
                    else:
                        # C6: a queued MANUAL order is NEVER re-executed
                        o["status"] = "cancelled"
                        o["reason_code"] = "cancelled_on_restore"
                        cancelled += 1
                broker.orders[o["order_id"]] = o
            broker.restored_from = {
                "path": os.path.basename(path),
                "saved_at": data.get("saved_at"),
                "queued_orders_cancelled": cancelled,
                "strategy_orders_resumed": resumed}
            broker._audit("state_restored",
                          path=os.path.basename(path),
                          saved_at=data.get("saved_at"),
                          queued_orders_cancelled=cancelled,
                          strategy_orders_resumed=resumed)
            # C7: reconcile immediately after restore - a tampered file
            # surfaces as a breach that blocks new exposure
            broker.reconcile()
            broker._persist()
        return broker

    @staticmethod
    def _migrate_v1(data) -> dict:
        """Explicit schema 1 -> 2 migration (journaled in audit): the
        client-id map gains content fingerprints (None = legacy unknown,
        still replaying the original order), and the legacy cumulative
        order counter moves into a dedicated ``_legacy`` session bucket
        so NEW sessions start at zero (C8)."""
        out = dict(data)
        out["schema_version"] = 2
        pcids = out.get("processed_client_ids", {})
        out["processed_client_ids"] = {
            cid: ({"order_id": v, "fingerprint": None}
                  if isinstance(v, str) else v)
            for cid, v in pcids.items()}
        if "session_order_counts" not in out:
            legacy = out.pop("session_order_count", 0) or 0
            out["session_order_counts"] = {"_legacy": int(legacy)} \
                if legacy else {}
        return out

    # ------------------------------------------------------------------
    # exportable views
    # ------------------------------------------------------------------
    def equity(self) -> float:
        with self._lock:
            return round(self.cash + sum(
                p["qty"] * self._last_px_or_avg(s)
                for s, p in self.positions.items()), 8)

    def _update_peak_equity(self) -> float:
        """P0-11: advance the paper account's own high-water mark."""
        with self._lock:
            eq = self.equity()
            if eq > self.peak_equity:
                self.peak_equity = eq
            return self.peak_equity

    def state(self) -> dict:
        with self._lock:
            return {
                "mode": "paper",
                "paper_only": True,
                "note": ("virtual account - no orders are ever sent to a "
                         "broker; costs are ASSUMED models from config"),
                "cash": round(self.cash, 8),
                "equity": self.equity(),
                "peak_equity": round(self.peak_equity, 8),
                "drawdown_pct": round(
                    (self.equity() / self.peak_equity - 1.0) * 100.0, 6)
                if self.peak_equity > 0 else 0.0,
                "initial_cash": self.initial_cash,
                "positions": {s: dict(p) for s, p in
                              self.positions.items() if p.get("qty")},
                "orders": [{k: v for k, v in o.items()
                            if not k.startswith("_")}
                           for o in self.orders.values()][-200:],
                "open_orders": [o["order_id"] for o in
                                self.orders.values()
                                if o["status"] == "queued"],
                "trades_count": len(self.trades),
                "kill_switch": dict(self.kill_switch),
                "reconciliation": dict(self.reconciliation),
                "persistence_ok": self.persistence_ok,
                "persistence_error": self.persistence_error,
                # P0-03: visible protection state for every open position
                "stop_monitoring": {
                    s: ("monitored" if p.get("stop_price") is not None
                        else "unprotected")
                    for s, p in self.positions.items() if p.get("qty")},
                "session_order_counts": dict(self.session_order_counts),
                "session_ids": {s: self._session_id(s)
                                for s in self.symbols},
                "data_source": self.data_source,
                "max_orders_per_session": self.max_orders_per_session,
                "last_price": {
                    s: {**v, "received_at": round(v["received_at"], 1)}
                    for s, v in self.last_final_bar.items()},
                "audit_retention": {
                    "in_memory": len(self.audit),
                    "in_memory_limit": AUDIT_MEMORY_LIMIT,
                    "archive": (os.path.basename(
                        self._audit_archive_path)
                        if self._audit_archive_path else None),
                    "note": ("the in-memory trail keeps the last "
                             f"{AUDIT_MEMORY_LIMIT} events; older events "
                             "are archived append-only with a hash chain "
                             "(C10)")},
                "restored_from": self.restored_from,
            }
