"""Paper-layer settings + wiring to the engine's market data.

Reads the optional "paper" block from the SAME user config file the
engine reads (config/config.json) - WITHOUT touching engine files. The
paper block is owned by Developer 3; unknown keys are a loud error so a
typo never silently runs with defaults:

    {
      "paper": {
        "enabled": true,
        "initial_cash": 100000.0,
        "max_position_pct": 0.25,
        "gross_exposure_cap": 0.75,
        "max_price_age_sec": 120.0,
        "order_ttl_sec": 900.0,
        "max_orders_per_session": 200,
        "state_path": "state/paper_state.json"
      }
    }

Costs are taken from the ENGINE's instrument cost tables
(class_costs / commission_bps / spread_bps / slippage_bps) so the paper
layer and the engine never disagree about what a fill costs (B6); they
are always labelled "assumed" because no real spread feed exists.

v1.6-closure (Unified Brief C2/C3/C8/C9/D):
- feed_prices_from_engine forwards the FULL committed candle (OHLC +
  bar timestamp + finality + source) and the engine's real arrival
  time - the broker keeps the original received_at on re-deliveries,
  so freshness is bound to data arrival, never to polling (C3).
- build_paper_broker wires the SESSION function (C8): symbol ->
  documented session id from the engine's Session Calendar Service
  (equity = New York trading day, fx = UTC day, crypto = UTC day), so
  the per-session order budget resets ONLY on a real session
  transition and survives restarts.
v1.7-closure (Gap Analysis v2):
- P0-01 TARGET-TO-DELTA: the engine's queued orders are TARGETS (the
  final position the strategy wants, sign included; ``kind=close`` means
  target 0). The bridge converts them into execution DELTAS against the
  PAPER account's CURRENT position: delta = target - paper_qty, side
  from the delta's sign, qty = |delta|, ``reduce_only`` from the REAL
  effect on the paper position, no order when delta is zero, flip
  execution split by the broker's C4 ledger.
- P0-02 ACCOUNT OF RECORD: in paper mode the committed PAPER state is
  the account the strategy DECIDES on - ``sync_engine_portfolio_from_
  paper()`` updates the engine's decision portfolio (cash, positions,
  avg, stop state, marks) from the broker before every strategy cycle,
  atomically and with a DECLARED divergence report.
- P0-07 DURABLE DELIVERY: every risk-approved engine order destined
  for the paper account is recorded in the ENGINE state's
  ``strategy_delivery_outbox`` (delivery_pending / delivered /
  rejected / superseded) with its full order content, so a crash
  between the engine commit and the paper mirror can never lose the
  event; ``resume_strategy_deliveries()`` re-delivers the newest
  undelivered event per symbol (the engine's newest-order-wins
  semantics) with the SAME deterministic client_order_id.
- P0-08 CONTENT-BOUND IDEMPOTENCY: the bridge no longer short-
  circuits on a known client_order_id - the normalized intent is
  ALWAYS routed through the broker, whose fingerprint check either
  replays the ORIGINAL outcome or raises a loud
  ``idempotency_key_conflict``.
- PAPER-02 PER-ORDER DELIVERY DETAIL: the mirror result carries
  mirrored / replayed / skipped / conflict / no_op counters AND a
  per-event results list - one failed symbol never hides another's
  outcome.
- PAPER-01 MANUAL GATE: the manual order gate honours the DQ
  contract's ``entry_eligible`` (independent from ``mark_eligible``),
  refuses new exposure without a contract, and keeps reduce/close
  always possible.
"""
from __future__ import annotations

import json
import os

try:                            # package-style vs sys.path-style import
    from ..engine.sessions import session_assessment, EQUITY_TZ
except ImportError:  # 'backend' as the sys.path root
    from engine.sessions import session_assessment, EQUITY_TZ

DEFAULTS = {
    "enabled": True,
    "initial_cash": 100000.0,
    "max_position_pct": 0.25,
    "gross_exposure_cap": 0.75,
    "max_price_age_sec": 120.0,
    "order_ttl_sec": 900.0,
    "max_orders_per_session": 200,
    "state_path": "state/paper_state.json",
}
_ALLOWED = set(DEFAULTS)


def load_paper_settings(config_path="config/config.json") -> dict:
    """Merge the optional "paper" block over DEFAULTS; unknown keys are
    a LOUD error (the same policy the engine config uses)."""
    settings = dict(DEFAULTS)
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        block = raw.get("paper", {})
        if not isinstance(block, dict):
            raise ValueError("config 'paper' block must be an object")
        unknown = [k for k in block if k not in _ALLOWED]
        if unknown:
            raise ValueError(
                f"unknown paper settings {sorted(unknown)}; "
                f"allowed: {sorted(_ALLOWED)}")
        settings.update(block)
    return settings


def build_session_fn(engine):
    """C8: symbol -> documented session id. The paper order budget is
    counted PER SESSION: equity sessions are the New York trading day
    (DST-correct, holidays naturally start a fresh date bucket), fx is
    the UTC day of the declared 24/5 convention, crypto is the UTC day.
    A restart within the same session continues the same bucket; only a
    real calendar transition starts a new one."""
    cfg = engine.config

    def session_fn(symbol):
        from datetime import datetime, timezone
        cls = (getattr(cfg, "symbol_class", {}) or {}).get(symbol, "")
        now = datetime.now(timezone.utc)
        if (cls or "").lower() == "equity":
            return "equity|" + str(now.astimezone(EQUITY_TZ).date())
        if (cls or "").lower() == "fx":
            return "fx|" + str(now.date())
        if (cls or "").lower() == "crypto":
            return "crypto|" + str(now.date())
        return "unknown|" + str(now.date())

    return session_fn


def build_paper_broker(engine, settings=None, config_path="config/config.json"):
    """Create (or restore) the PaperBroker bound to the engine's
    COMMITTED prices only (attempts are never forwarded). Returns None
    when the user disabled the paper layer in config."""
    settings = settings or load_paper_settings(config_path)
    if not settings.get("enabled", True):
        return None
    cfg = engine.config
    # v1.6-closure (B6): ONE cost table for Backtest AND Paper - the
    # engine's cost_detail_for() (class_costs / commission_bps /
    # spread_bps / slippage_bps, scaled by cost_multiplier). The old
    # flat spread_bps=1.0 for every symbol disagreed with the backtest
    # engine's per-class costs - paper and backtest now charge the same
    # channels from the same source. A declared class without a cost
    # model raises here exactly as it does in the engine (loud, never
    # generic fallback).
    costs = {}
    for sym in cfg.symbols:
        cd = cfg.cost_detail_for(sym)
        costs[sym] = {
            "commission_bps": float(cd["commission_bps"]),
            "spread_bps": float(cd["spread_bps"]),
            "slippage_bps": float(cd["slippage_bps"]),
        }
    from .broker import PaperBroker
    state_path = settings.get("state_path", DEFAULTS["state_path"])
    kwargs = dict(
        symbols=list(cfg.symbols), costs=costs,
        # NOTE: initial_cash is NOT passed - on restore the SAVED value
        # from the paper state file wins (the account is what it was,
        # not what the config now says)
        max_position_pct=settings.get("max_position_pct", 0.25),
        gross_exposure_cap=settings.get("gross_exposure_cap", 0.75),
        max_price_age_sec=settings.get("max_price_age_sec", 120.0),
        order_ttl_sec=settings.get("order_ttl_sec", 900.0),
        max_orders_per_session=settings.get("max_orders_per_session", 200),
        state_path=state_path,
        session_fn=build_session_fn(engine),
        # P0-03: the stop-fill slippage multiplier comes from the SAME
        # engine cost config the backtest uses (one cost contract).
        stop_slippage_mult=float(getattr(cfg, "stop_slippage_mult", 2.0)),
    )
    if state_path and os.path.exists(state_path):
        return PaperBroker.restore(state_path, **kwargs)
    return PaperBroker(initial_cash=settings.get("initial_cash", 100000.0),
                       **kwargs)


def feed_prices_from_engine(broker, engine):
    """Forward the engine's COMMITTED last candle per symbol into the
    paper broker - the FULL candle (open/high/low/close/volume + bar
    timestamp + finality + source), so fills can use the NEXT bar's
    OPEN under the engine's next-open semantics (C2) and every fill
    carries its candle evidence. This is the ONLY market-data path of
    the paper layer - it reads state, it never touches the engine's own
    portfolio or the network. Re-deliveries of the same bar keep their
    original arrival time inside the broker (C3)."""
    feed = engine.agents["data_feed"]
    for sym in engine.config.symbols:
        df = feed.frames.get(sym)
        if df is None or len(df) == 0:
            continue
        last_ts = feed.last_final_ts.get(sym)
        # a candle counts as final only when the feed agent committed it
        final = last_ts is not None and \
            str(df.index[-1]) == str(last_ts)
        row = df.iloc[-1]
        broker.observe_price(
            sym, float(row["close"]),
            ts=str(df.index[-1]), final=final,
            bar={"open": float(row["open"]),
                 "high": float(row["high"]),
                 "low": float(row["low"]),
                 "close": float(row["close"]),
                 "volume": float(row.get("volume", 0.0) or 0.0)},
            source=str(getattr(engine.config, "source", "unknown")))
    return broker


# ----------------------------------------------------------------------
# P0-07: the durable strategy delivery outbox (stored INSIDE the
# engine state - see engine._save_dict / paper cycle wiring)
# ----------------------------------------------------------------------
OUTBOX_STATES = ("delivery_pending", "delivered", "rejected",
                 "superseded")
_OUTBOX_BOUND = 1000


def _outbox(engine):
    """The engine's delivery outbox (created on first use; engines built
    by older pipelines get it lazily)."""
    box = getattr(engine, "strategy_delivery_outbox", None)
    if box is None:
        box = {}
        try:
            engine.strategy_delivery_outbox = box
        except Exception:  # noqa: BLE001 - a stub engine without the
            # attribute slot still gets a working (non-durable) box
            return {}
    return box


def _outbox_bound(box):
    """Bound the outbox: terminal-state entries rotate out first, the
    pending tail never exceeds the bound, delivery intents are never
    evicted while still undelivered."""
    if len(box) <= _OUTBOX_BOUND:
        return
    for eid in list(box.keys()):
        if len(box) <= _OUTBOX_BOUND:
            break
        if box[eid].get("state") != "delivery_pending":
            box.pop(eid, None)


def _outbox_record(engine, sym, queued):
    """P0-07: create (or fetch) the durable delivery record for one
    engine order destined for the paper account. The record carries the
    FULL order content, so a re-delivery never depends on the engine's
    own (consumable) pending queue.

    v1.8 exec-spec: the record carries the spec's own field set -
    event_id, symbol, created_at, bar_ts, target_position,
    delivery_status, deterministic client_order_id, payload_hash,
    attempt_count, last_error, broker_order_id, delivered_at and
    schema_version (the v1.7 aliases state/attempts/last_reason stay
    written alongside for compatibility with existing readers)."""
    from datetime import datetime, timezone
    box = _outbox(engine)
    eid = queued.get("event_id")
    rec = box.get(eid)
    if rec is None:
        kind = queued.get("kind", "target")
        rec = {
            "event_id": eid,
            "symbol": sym,
            "client_order_id": f"strategy|{eid}",
            "state": "delivery_pending",
            "delivery_status": "delivery_pending",
            "schema_version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "bar_ts": queued.get("signal_ts"),
            "target_position": (0.0 if kind == "close"
                                else queued.get("qty")),
            "attempts": 0,
            "attempt_count": 0,
            "engine_order": {
                k: queued.get(k) for k in
                ("kind", "side", "qty", "ref_price", "stop_dist",
                 "stop_basis", "signal_ts", "order_id")},
            "last_reason": None,
            "last_error": None,
            "payload_hash": None,
            "delivered_at": None,
        }
        box[eid] = rec
        _outbox_bound(box)
    return rec


def _outbox_attempt(engine, eid, payload_hash=None):
    """v1.8 exec-spec P0-07: one delivery attempt is counted on the
    durable record (attempt_count + legacy alias), with the CONTENT
    fingerprint of the intent actually submitted - so the audit can
    prove which payload each attempt carried."""
    rec = _outbox(engine).get(eid)
    if rec is None:
        return None
    n = int(rec.get("attempt_count", rec.get("attempts", 0)) or 0) + 1
    rec["attempt_count"] = n
    rec["attempts"] = n
    if payload_hash is not None:
        rec["payload_hash"] = payload_hash
    return rec


def _outbox_close(engine, eid, state, reason=None, broker_order_id=None):
    rec = _outbox(engine).get(eid)
    if rec is None:
        return
    rec["state"] = state
    rec["delivery_status"] = state
    rec["last_reason"] = reason
    rec["last_error"] = reason
    if broker_order_id:
        rec["broker_order_id"] = broker_order_id
    if state == "delivered":
        from datetime import datetime, timezone
        rec["delivered_at"] = datetime.now(timezone.utc).isoformat()


def _target_delta_intent(sym, queued, broker):
    """P0-01: convert the ENGINE's target semantics into a paper
    execution DELTA against the paper account's current position.

    The engine's queued orders are TARGETS: ``kind=target`` carries the
    SIGNED final position the strategy wants; ``kind=close`` means a
    target of ZERO. The paper broker executes deltas, so:

        delta = target - paper_position_qty

    - delta == 0 -> NO order (an exact target needs no execution);
    - side = buy/sell from the delta's sign, qty = |delta| (always
      positive - the broker's strict contract);
    - reduce_only is derived from the REAL effect on the PAPER
      position (a shrink toward zero or a full close), never from the
      engine order's name;
    - a delta crossing zero is a FLIP: the broker's C4 accounting
      splits it into a close leg + an open leg with pro-rata costs.

    Returns (intent | None, reason, target)."""
    kind = queued.get("kind", "target")
    if kind == "close":
        # an engine 'close' is the FINAL TARGET 'flat' - the quantity the
        # engine put on the order is the ENGINE's position and is NEVER
        # the paper execution size (the paper closes ITS OWN position).
        target = 0.0
    else:
        target = float(queued["qty"])   # the SIGNED target position
    paper_qty = float(broker.positions.get(sym, {}).get("qty", 0.0))
    delta = target - paper_qty
    if abs(delta) <= 1e-9:
        return None, "target_at_current_position", target
    side = "buy" if delta > 0 else "sell"
    qty = abs(delta)
    reduce_only = (paper_qty * delta < 0) and \
        (qty <= abs(paper_qty) + 1e-12)
    intent = {
        "symbol": sym,
        "side": side,
        "qty": qty,
        "reduce_only": reduce_only,
        "client_order_id": f"strategy|{queued['event_id']}",
        "origin": "strategy",
    }
    # P0-03: the stop contract travels with the intent (the broker
    # anchors the stop price from ITS OWN fill, never the engine's).
    stop_dist = queued.get("stop_dist")
    if stop_dist is not None and kind != "close":
        intent["stop_dist"] = float(stop_dist)
        if queued.get("stop_basis"):
            intent["stop_basis"] = str(queued["stop_basis"])
    return intent, None, target


def _deliver_pending_orders(engine, broker, pending_map):
    """The shared delivery core (P0-01/P0-08/PAPER-02): convert every
    queued engine order in ``pending_map`` (symbol -> engine order) into
    a paper delta intent, route it through the broker's CONTENT-BOUND
    idempotency ledger, and update the engine's delivery outbox. One
    symbol's failure never stops the others and every outcome is
    reported per event."""
    from .broker import PaperOrderError, intent_fingerprint
    mirrored = skipped = replayed = conflict = no_op = 0
    results = []
    for sym, queued in (pending_map or {}).items():
        if not queued or not queued.get("event_id"):
            continue
        eid = queued["event_id"]
        client_order_id = f"strategy|{eid}"
        if broker is None or sym not in broker.symbols:
            skipped += 1
            results.append({"event_id": eid, "symbol": sym,
                            "order_id": None, "status": "skipped",
                            "reason_code": "unknown_symbol",
                            "fingerprint": None, "committed": False})
            _outbox_close(engine, eid, "rejected", "unknown_symbol")
            continue
        _outbox_record(engine, sym, queued)
        intent, reason, _target = _target_delta_intent(sym, queued, broker)
        if intent is None:
            # the paper position is ALREADY at the strategy's target -
            # nothing to execute, no fill, no ledger event (P0-01).
            no_op += 1
            results.append({"event_id": eid, "symbol": sym,
                            "order_id": None, "status": "no_op",
                            "reason_code": reason, "fingerprint": None,
                            "committed": True})
            _outbox_close(engine, eid, "delivered", reason)
            continue
        # P0-08: ALWAYS route through the broker - even when the
        # client_order_id is already known. The broker either replays
        # the ORIGINAL outcome (content identical) or raises a loud
        # content conflict; the bridge never short-circuits the check.
        was_processed = client_order_id in \
            (broker.processed_client_ids or {})
        # v1.8 exec-spec P0-07: one durable attempt record per REAL
        # broker submit, bound to the CONTENT fingerprint of the exact
        # intent submitted (identical retries -> identical hash).
        _outbox_attempt(engine, eid, intent_fingerprint(intent))
        try:
            order = broker.submit_intent(intent)
        except PaperOrderError as exc:
            msg = str(exc)
            if "idempotency_key_conflict" in msg:
                # a CHANGED intent under the same event id - a loud,
                # auditable conflict, never a silent swallow (P0-08).
                conflict += 1
                results.append({
                    "event_id": eid, "symbol": sym, "order_id": None,
                    "status": "conflict",
                    "reason_code": "idempotency_key_conflict",
                    "fingerprint": intent_fingerprint(intent),
                    "committed": False})
                _outbox_close(engine, eid, "rejected",
                              "idempotency_key_conflict")
            else:
                reason_code = "broker_refusal"
                for cand in ("durability_failure", "position_cap_exceeded",
                             "gross_exposure_cap_exceeded",
                             "kill_switch_active", "persistence_degraded",
                             "no_valid_price_data", "reconciliation_breach",
                             "session_order_budget_exhausted"):
                    if cand in msg:
                        reason_code = cand
                        break
                skipped += 1
                results.append({"event_id": eid, "symbol": sym,
                                "order_id": None, "status": "skipped",
                                "reason_code": reason_code,
                                "fingerprint": intent_fingerprint(intent),
                                "committed": False,
                                "detail": msg[:200]})
                # P0-07: a durability failure is TRANSIENT (the order
                # never existed - the client id was never burned): the
                # outbox stays delivery_pending so the resume retries
                # after the write recovers. Every other refusal is a
                # documented FINAL rejection.
                if reason_code != "durability_failure":
                    _outbox_close(engine, eid, "rejected", reason_code)
            continue
        # A risk REFUSAL (cap/kill switch/no price/...) is a documented
        # refusal, never an execution: the first refusal is 'skipped'
        # with the broker's reason code; a REPLAY of a refused event
        # replays the ORIGINAL rejection (no different outcome).
        if order.get("status") == "rejected" and not was_processed:
            skipped += 1
            results.append({"event_id": eid, "symbol": sym,
                            "order_id": order.get("order_id"),
                            "broker_order_status": "rejected",
                            "status": "skipped",
                            "reason_code": order.get("reason_code"),
                            "fingerprint": intent_fingerprint(intent),
                            "committed": True})
            # a persistence_degraded refusal is TRANSIENT (the write
            # outage may clear - the event stays pending for the
            # resume); every other risk refusal is FINAL.
            if order.get("reason_code") != "persistence_degraded":
                _outbox_close(engine, eid, "rejected",
                              order.get("reason_code"),
                              broker_order_id=order.get("order_id"))
            continue
        if was_processed:
            replayed += 1
            status = "replayed"
        else:
            mirrored += 1
            status = "mirrored"
        results.append({"event_id": eid, "symbol": sym,
                        "order_id": order.get("order_id"),
                        "broker_order_status": order.get("status"),
                        "status": status,
                        "reason_code": order.get("reason_code"),
                        "fingerprint": intent_fingerprint(intent),
                        "committed": True})
        _outbox_close(engine, eid, "delivered", order.get("status"),
                      broker_order_id=order.get("order_id"))
    if mirrored or skipped or replayed or conflict or no_op:
        broker._audit("strategy_mirror", mirrored=mirrored,
                      skipped=skipped, replayed=replayed,
                      conflict=conflict, no_op=no_op)
    return {"mirrored": mirrored, "skipped": skipped,
            "replayed": replayed, "conflict": conflict,
            "no_op": no_op, "results": results}


def mirror_engine_orders_to_paper(engine, broker):
    """The strategy bridge (section D + P0-01/P0-08/PAPER-02).

    Mirrors the ENGINE's queued orders - the ones that already passed
    the FULL gate chain (data feed finality/timestamp -> DQ acceptance
    -> session eligibility -> aggregator/family conditions -> risk
    manager decision -> event identity/dedup/quarantine) - into the
    paper account as POSITION DELTAS (see ``_target_delta_intent``):

    - D3 determinism: the client_order_id is ``strategy|<event_id>``
      where event_id is the engine's own candle event identity, so a
      restart or re-mirror of the SAME candle replays into the
      broker's CONTENT-BOUND idempotency ledger instead of creating a
      second order (and a changed intent is a loud conflict).
    - D4 no second engine: the broker consumes the same execution
      intent and applies its OWN hard caps, kill switch, reconciliation
      and session budget.
    - D6 provenance: mirrored intents carry ``origin='strategy'``
      (broker-enforced - a manual order can never claim it).
    - D7: the path ends at the PaperBroker - no live transport exists.
    """
    if broker is None:
        return {"mirrored": 0, "skipped": 0, "replayed": 0, "conflict": 0,
                "no_op": 0, "results": [], "reason": "paper_disabled"}
    ex = engine.agents["execution"]
    out = _deliver_pending_orders(engine, broker,
                                  getattr(ex, "pending", {}) or {})
    # P0-07: the delivery outcome is part of the ENGINE state - a crash
    # after this point still knows every event's delivery fate.
    try:
        engine.save_state("strategy_delivery")
    except Exception:  # noqa: BLE001 - delivery already committed on the
        # paper side; the outbox update retries as delivery_pending
        pass
    return out


def resume_strategy_deliveries(engine, broker):
    """P0-07: resume the delivery of engine strategy events that were
    committed but never reached the paper account (a crash between the
    engine cycle and the mirror, or a mid-mirror failure).

    Sources of undelivered work, in priority order:
    1. the engine's LIVE pending queue (a crash before the mirror ran);
    2. outbox records still ``delivery_pending`` whose live pending
       order is gone (consumed by a later engine cycle) - delivered from
       the STORED order content with the same deterministic
       client_order_id, so the broker replays instead of duplicating.

    Only the NEWEST undelivered event per symbol is delivered - the
    engine's own newest-order-wins semantics; older pending entries are
    closed as ``superseded`` (a documented final state, never a silent
    drop)."""
    if broker is None:
        return {"resumed": 0, "results": []}
    ex = engine.agents["execution"]
    pending = getattr(ex, "pending", {}) or {}
    box = _outbox(engine)
    resume_map = {}
    for sym, q in pending.items():
        if not q or not q.get("event_id"):
            continue
        eid = q["event_id"]
        rec = box.get(eid)
        if rec is None or rec.get("state") == "delivery_pending":
            # not yet delivered (or never recorded) - the live queue is
            # the delivery source
            resume_map[sym] = q
    # newest delivery_pending outbox record per symbol WITHOUT a live
    # pending order (the engine already consumed its queue)
    latest = {}
    for eid, rec in box.items():
        if rec.get("state") != "delivery_pending":
            continue
        sym = rec.get("symbol")
        if not sym:
            continue
        prev = latest.get(sym)
        if prev is None or str(rec.get("created_at", "")) >= \
                str(box[prev].get("created_at", "")):
            latest[sym] = eid
    superseded = 0
    for sym, eid in latest.items():
        if sym in resume_map:
            continue
        rec = box[eid]
        order = rec.get("engine_order") or {}
        if order.get("qty") is None:
            _outbox_close(engine, eid, "superseded",
                          "no stored engine order content")
            superseded += 1
            continue
        q = dict(order)
        q["event_id"] = eid
        resume_map[sym] = q
    # older delivery_pending records for a symbol that has a newer
    # record (any state) are stale by the engine's newest-wins rule
    for eid, rec in list(box.items()):
        if rec.get("state") != "delivery_pending":
            continue
        sym = rec.get("symbol")
        newest = latest.get(sym)
        if newest and newest != eid and eid not in \
                {q.get("event_id") for q in resume_map.values()}:
            _outbox_close(engine, eid, "superseded",
                          "a newer strategy event exists for the symbol")
            superseded += 1
    if not resume_map:
        return {"resumed": 0, "results": [],
                "superseded": superseded}
    out = _deliver_pending_orders(engine, broker, resume_map)
    try:
        engine.save_state("strategy_delivery_resume")
    except Exception:  # noqa: BLE001 - the paper side is committed; the
        # outbox retries as delivery_pending on the next resume
        pass
    return {"resumed": out["mirrored"] + out["replayed"] + out["no_op"],
            "results": out["results"], "superseded": superseded}


def sync_engine_portfolio_from_paper(engine, broker):
    """P0-02/P0-11: in paper mode the PAPER account is the ACCOUNT OF RECORD.

    Before every strategy decision, the engine's DECISION portfolio is
    updated from the broker's committed state - cash, per-symbol
    positions (qty, average entry), the stop state, the last marks,
    equity, the PEAK-EQUITY high-water mark, drawdown and the circuit
    breaker state - so the risk manager sizes and gates against the
    account that actually executes, never a stale simulator copy. The
    sync is DECLARED: the report lists every divergence it corrected.

    P0-11 policy (single declared source of financial truth): in paper
    mode the paper account's equity/peak/drawdown drive the breaker.
    The engine keeps no competing watermark - its peak_equity and
    breaker_tripped are overwritten from the paper account here, and
    the engine's own trade ledger is a scratch record of identically
    priced fills."""
    from datetime import datetime, timezone
    pf = engine.agents["portfolio"]
    report = {
        "policy": ("paper account of record: the engine decision "
                   "portfolio (cash, positions, equity, peak equity, "
                   "drawdown, breaker state) is updated from the "
                   "committed PAPER account before every strategy "
                   "decision (P0-02/P0-11)"),
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "divergences": [],
        "cash_engine_before": round(float(pf.cash), 8),
        "equity_engine_before": round(float(pf.equity_value()), 8),
        "peak_engine_before": round(float(pf.peak_equity), 8),
        "breaker_engine_before": bool(pf.breaker_tripped),
    }
    if broker is None:
        report["policy"] = "paper disabled - no account of record"
        return report
    # cash: the paper account's committed cash IS the decision cash
    if abs(float(pf.cash) - float(broker.cash)) > 1e-9:
        report["divergences"].append(
            {"field": "cash", "engine": round(float(pf.cash), 8),
             "paper": round(float(broker.cash), 8)})
        pf.cash = float(broker.cash)
    report["cash_after"] = round(float(pf.cash), 8)
    # positions: paper is authoritative (flat symbols are removed)
    for sym in broker.symbols:
        p = broker.positions.get(sym) or {}
        p_qty = float(p.get("qty", 0.0))
        e = pf.positions.get(sym) or {}
        e_qty = float(e.get("qty", 0.0))
        p_avg = float(p.get("avg_price", 0.0))
        e_avg = float(e.get("avg", 0.0))
        if abs(p_qty - e_qty) > 1e-9 or (
                abs(p_qty) > 1e-12 and abs(p_avg - e_avg) > 1e-9):
            report["divergences"].append(
                {"field": f"position:{sym}", "engine": e_qty,
                 "paper": p_qty})
        if abs(p_qty) < 1e-12:
            pf.positions.pop(sym, None)
            continue
        pos = pf.positions.setdefault(sym, {"qty": 0.0, "avg": 0.0})
        pos["qty"] = p_qty
        pos["avg"] = p_avg
        # the protection state travels with the paper position (P0-03)
        if p.get("stop_price") is not None:
            pos["stop_price"] = float(p["stop_price"])
            if p.get("stop_dist") is not None:
                pos["stop_dist"] = float(p["stop_dist"])
            if p.get("stop_basis"):
                pos["stop_basis"] = p["stop_basis"]
        else:
            pos.pop("stop_price", None)
            pos.pop("stop_dist", None)
            pos.pop("stop_basis", None)
        if p.get("entry_bar_ts"):
            pos["entry_bar_ts"] = p["entry_bar_ts"]   # R4-01 min-holding
        if p.get("client_order_id"):
            pos["client_order_id"] = p["client_order_id"]
        pos.setdefault("mae", 0.0)
        pos.setdefault("mfe", 0.0)
    # the last marks follow the paper account's observed final bars
    for sym in broker.symbols:
        rec = broker.last_final_bar.get(sym)
        if rec and rec.get("final"):
            pf.last_price[sym] = float(rec["close"])
    # ---- P0-11: equity / peak equity / drawdown / breaker state -----
    # The paper account is authoritative for ALL FOUR. The engine's
    # equity is re-derived from the synced cash/positions/marks and the
    # paper peak-equity watermark; the engine never keeps a competing
    # (stale or higher) watermark that could mask a paper drawdown.
    paper_equity = round(float(broker.equity()), 8)
    paper_peak = round(max(float(getattr(broker, "peak_equity",
                                          paper_equity)), paper_equity), 8)
    engine_equity_after = round(float(pf.equity_value()), 8)
    if abs(engine_equity_after - paper_equity) > 1e-6:
        report["divergences"].append(
            {"field": "equity", "engine": engine_equity_after,
             "paper": paper_equity})
    old_peak = float(pf.peak_equity)
    if abs(old_peak - paper_peak) > 1e-9:
        report["divergences"].append(
            {"field": "peak_equity", "engine": round(old_peak, 8),
             "paper": paper_peak})
    pf.peak_equity = paper_peak
    max_dd = float(getattr(engine.config, "max_drawdown_pct", 0.10))
    dd = (paper_equity / paper_peak - 1.0) if paper_peak > 0 else 0.0
    breaker_before = bool(pf.breaker_tripped)
    tripped = breaker_before
    # same hysteresis as PortfolioAgent.breaker_active: trip at the
    # limit, release only after recovering half of the drawdown
    if not tripped and dd <= -max_dd:
        tripped = True
    elif tripped and dd >= -max_dd / 2.0:
        tripped = False
    pf.breaker_tripped = tripped
    if tripped != breaker_before:
        report["divergences"].append(
            {"field": "breaker_tripped", "engine": breaker_before,
             "paper": tripped})
    report["equity"] = paper_equity
    report["equity_after"] = engine_equity_after
    report["peak_equity"] = paper_peak
    report["drawdown"] = round(dd, 8)
    report["breaker_tripped"] = tripped
    report["positions_after"] = {
        s: round(float(p.get("qty", 0.0)), 8)
        for s, p in pf.positions.items()}
    return report


def manual_paper_gate(engine, broker, symbol, side, qty, reduce_only):
    """PAPER-01 (D5 hardened): a MANUAL paper order must not exceed the
    strategy's own Risk Manager / Data Quality limits. Risk-REDUCING
    orders always stay possible (the current policy); a NEW-EXPOSURE
    manual order is allowed only when the same gates the strategy runs
    under would allow it:

    - the engine's drawdown circuit breaker is not tripped;
    - the symbol's session is OPEN (the RM session rule; an UNKNOWN
      session is refused, never treated as open);
    - the engine's latest Data Quality contract for the symbol allows
      new ENTRY: BOTH ``mark_eligible`` (the price may mark the book)
      AND the INDEPENDENT ``entry_eligible`` fact (the DQ contract
      may accept a mark while refusing new exposure). A MISSING
      contract is a refusal - the symbol has no proven eligible
      candle to enter on.

    Documented scope: this gate enforces the breaker/session/DQ entry
    limits. It deliberately does NOT enforce the consensus / family /
    conflict gates - a manual order overrides the strategy SIGNAL by
    design; it may never override the risk limits. Reduce/close are
    never blocked by any of these gates.

    Returns None when allowed, else a refusal reason code."""
    if broker is None:
        return "paper_disabled"
    if reduce_only:
        return None
    pf = engine.agents["portfolio"]
    if getattr(pf, "breaker_tripped", False) or \
            getattr(pf, "breaker_active", False):
        return "engine_breaker_active"
    cls = (getattr(engine.config, "symbol_class", {}) or {}) \
        .get(symbol, "")
    assessment = session_assessment(cls)
    if not assessment.get("session_open"):
        state = assessment.get("state")
        if not isinstance(state, str) or state in ("unknown",
                                                   "unknown_class"):
            # an unassessable session is NEVER treated as open
            return "session_unknown"
        return "session_closed"
    dq = engine.agents["data_quality"]
    contract = (getattr(dq, "last_contracts", {}) or {}).get(symbol)
    if not isinstance(contract, dict):
        return "dq_contract_missing"
    if contract.get("mark_eligible") is False:
        return "dq_not_eligible"
    if contract.get("entry_eligible") is False:
        # PAPER-01: mark eligibility is NOT entry eligibility - the DQ
        # contract can accept a mark while refusing new exposure.
        return "dq_entry_not_eligible"
    return None
