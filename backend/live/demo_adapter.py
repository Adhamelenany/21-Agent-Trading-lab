"""Phase E (handoff L1/L2): a DEMO-ONLY live adapter contract.

The adapter models the full broker order lifecycle WITHOUT containing a
real trading transport:

  Created -> Submitted -> Accepted -> PartiallyFilled -> Filled
                      \\-> Rejected / Expired
  CancelPending -> Cancelled
  ReplacePending -> Accepted / Replaced
  Unknown -> (query) Accepted / Rejected / Unknown
  ReconciliationRequired (manual resolution required)

Hard rules implemented here:
- Demo only: a transport whose endpoint is not demo-scoped
  (``demo://``, ``demo-http://``, ``demo-https://``) is refused at
  construction; a real endpoint can never be configured in this build
  (the in-memory and the real-socket sandbox transports are BOTH
  demo - Gate B v1.9 completes the wire, not the scope).
- If the transport times out on submit the order is ``Unknown`` and is
  queried/reconciled - a timeout is NEVER treated as "broker did not
  receive the order".
- Duplicate submits with the same client_order_id and identical content
  return the ORIGINAL order without a second transport call; changed
  content is a loud ``idempotency_key_conflict``.
- Partial fills are first-class; cancel/replace and restart reconciliation
  are persisted.
- The kill switch is local and independent of any dashboard state.
- Secrets: credentials are never accepted in the adapter payload and are
  never written to state/audit.

Real trading stays disabled: ``paper.adapter.LIVE_TRADING_ALLOWED`` is
False and registering this adapter through the live gate raises.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
import time

ORDER_STATES = (
    "Created", "Submitted", "Accepted", "Rejected", "PartiallyFilled",
    "Filled", "CancelPending", "Cancelled", "ReplacePending", "Expired",
    "Unknown", "ReconciliationRequired",
)
TERMINAL_STATES = ("Rejected", "Filled", "Cancelled", "Expired")
_SIDE_VALUES = ("buy", "sell")


class LiveAdapterError(Exception):
    """Base refusal / validation error for the demo adapter."""


class DemoTimeout(LiveAdapterError):
    """The demo transport timed out - the order outcome is UNKNOWN."""


def _utcnow():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _fingerprint(intent):
    payload = {
        "symbol": intent.get("symbol"),
        "side": intent.get("side"),
        "qty": round(float(intent.get("qty", 0.0)), 10),
        "order_type": intent.get("order_type", "market"),
        "limit_price": (None if intent.get("limit_price") is None
                        else round(float(intent["limit_price"]), 10)),
        "reduce_only": bool(intent.get("reduce_only", False)),
        "time_in_force": intent.get("time_in_force", "day"),
        # v1.9 (Gate B): the stop contract is execution-meaningful -
        # a changed stop on the same client_order_id is a CONTENT
        # change and must be a loud idempotency_key_conflict, never a
        # silent replay of the unprotected original.
        "stop_dist": (None if intent.get("stop_dist") is None
                      else round(float(intent["stop_dist"]), 10)),
        "stop_basis": intent.get("stop_basis"),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True,
                   separators=(",", ":")).encode()).hexdigest()


class InMemoryDemoTransport:
    """A deterministic demo simulator used by tests and demo soaks.

    It never touches a network. The endpoint is explicitly ``demo://``.
    """

    endpoint = "demo://in-memory"

    def __init__(self, account_id="sandbox-account", equity=100000.0):
        self._lock = threading.RLock()
        self.orders = {}
        self.fills = []
        self.positions = {}
        self.calls = []
        # v2.0 (Gate F, review P0-5): the broker-side ACCOUNT block -
        # the identity + equity a real adapter VERIFIES at arming time
        # (a simulated demo balance for the sandbox, stated as such).
        self.account = {"account_id": str(account_id),
                        "currency": "USD",
                        "equity": float(equity)}
        self.fail_next_submit_with_timeout = False
        self.drop_next_submit_response = False

    def submit(self, order):
        with self._lock:
            self.calls.append(("submit", order["client_order_id"]))
            if self.fail_next_submit_with_timeout:
                self.fail_next_submit_with_timeout = False
                raise DemoTimeout("demo transport timeout after send")
            oid = order["client_order_id"]
            if oid not in self.orders:
                self.orders[oid] = {
                    "client_order_id": oid,
                    "broker_order_id": f"DEMO-{len(self.orders) + 1:06d}",
                    "symbol": order["symbol"],
                    "side": order["side"],
                    "qty": float(order["qty"]),
                    "order_type": order.get("order_type", "market"),
                    "limit_price": order.get("limit_price"),
                    # v1.9 (Gate B): the stop contract is part of the
                    # broker-side order record (carried in the payload)
                    "stop_dist": order.get("stop_dist"),
                    "stop_basis": order.get("stop_basis"),
                    "status": "Accepted",
                    "filled_qty": 0.0,
                    "avg_fill_price": 0.0,
                    "fills": [],
                }
            snap = copy.deepcopy(self.orders[oid])
            if self.drop_next_submit_response:
                self.drop_next_submit_response = False
                return None       # accepted broker-side, response lost
            return snap

    def cancel(self, client_order_id):
        with self._lock:
            self.calls.append(("cancel", client_order_id))
            o = self.orders.get(client_order_id)
            if o is None:
                return None
            if o["status"] == "Accepted":
                o["status"] = "Cancelled"
            return copy.deepcopy(o)

    def replace(self, client_order_id, changes):
        with self._lock:
            self.calls.append(("replace", client_order_id))
            o = self.orders.get(client_order_id)
            if o is None:
                return None
            if o["status"] not in ("Accepted", "PartiallyFilled"):
                raise LiveAdapterError(
                    "replace refused - order is not working")
            o["qty"] = float(changes.get("qty", o["qty"]))
            if changes.get("limit_price") is not None:
                o["limit_price"] = changes["limit_price"]
            return copy.deepcopy(o)

    def query_order(self, client_order_id):
        with self._lock:
            self.calls.append(("query", client_order_id))
            o = self.orders.get(client_order_id)
            return copy.deepcopy(o) if o else None

    def fill(self, client_order_id, qty, price, commission=0.0):
        """Demo market event: apply a (partial) fill to a working order.
        v2.0 (Gate F, review P0-4): a fill of a stop-carrying order
        ANCHORS the broker-side protective stop on the position (the
        level ``evaluate_stops`` acts on)."""
        with self._lock:
            o = self.orders.get(client_order_id)
            if o is None:
                raise LiveAdapterError("unknown demo order")
            if o["status"] not in ("Accepted", "PartiallyFilled"):
                raise LiveAdapterError(
                    f"cannot fill an order in state {o['status']}")
            qty = float(qty)
            if qty <= 0 or not math.isfinite(qty):
                raise LiveAdapterError("fill qty must be positive")
            remaining = float(o["qty"]) - float(o["filled_qty"])
            if qty > remaining + 1e-12:
                raise LiveAdapterError("fill exceeds remaining quantity")
            price = float(price)
            if price <= 0 or not math.isfinite(price):
                raise LiveAdapterError("fill price must be positive")
            # the stop contract THIS fill anchors (a fill of an order
            # that never carried one keeps whatever protection the
            # position already has - it never DELETES it; paper
            # semantics: only a flat close or a new anchor changes it)
            stop_dist_anchor = o.get("stop_dist")
            stop_basis_anchor = o.get("stop_basis")
            fill = {"qty": qty, "price": price,
                    "commission": float(commission),
                    "filled_at": _utcnow()}
            o["fills"].append(fill)
            prev_notional = o["avg_fill_price"] * o["filled_qty"]
            o["filled_qty"] = round(o["filled_qty"] + qty, 10)
            o["avg_fill_price"] = round(
                (prev_notional + price * qty) / o["filled_qty"], 10)
            o["status"] = ("Filled"
                           if o["filled_qty"] >= o["qty"] - 1e-9
                           else "PartiallyFilled")
            signed = qty if o["side"] == "buy" else -qty
            pos = self.positions.setdefault(o["symbol"],
                                            {"qty": 0.0,
                                             "avg_price": 0.0})
            old_qty = pos["qty"]
            new_qty = round(old_qty + signed, 10)
            if old_qty == 0 or (old_qty > 0) == (signed > 0):
                total = abs(old_qty) + qty
                pos["avg_price"] = round(
                    (abs(old_qty) * pos["avg_price"] + qty * price) / total,
                    10)
            elif abs(new_qty) <= 1e-12:
                pos["avg_price"] = 0.0
            elif (new_qty > 0) != (old_qty > 0):
                pos["avg_price"] = price
            pos["qty"] = new_qty
            # v2.0 (Gate F, review P0-4): the BROKER-SIDE protection
            # stop. The stop contract (stop_dist/stop_basis) travelled
            # with the order; the broker ANCHORS the protective level
            # on the position at THIS fill (the same anchoring rule as
            # the paper layer: stop_price = fill_price * (1 - dir*dist))
            # so ``evaluate_stops`` has a level to act on. A flat
            # position never keeps a phantom stop; a close that
            # flattens the position DELETES the protection (paper
            # semantics: never leave a stop behind on a flat book).
            if abs(new_qty) < 1e-12:
                for k in ("stop_price", "stop_dist", "stop_basis",
                          "stop_order"):
                    pos.pop(k, None)
            elif stop_dist_anchor is not None:
                direction = 1.0 if new_qty > 0 else -1.0
                pos["stop_price"] = round(
                    price * (1.0 - direction * float(stop_dist_anchor)),
                    8)
                pos["stop_dist"] = float(stop_dist_anchor)
                pos["stop_basis"] = stop_basis_anchor
                pos["stop_order"] = client_order_id
            self.fills.append({
                "client_order_id": client_order_id,
                "symbol": o["symbol"], "side": o["side"], "qty": qty,
                "price": price, "commission": float(commission),
                "filled_at": fill["filled_at"]})
            return copy.deepcopy(o)

    def snapshot(self):
        with self._lock:
            return {"account": copy.deepcopy(self.account),
                    "orders": copy.deepcopy(self.orders),
                    "positions": copy.deepcopy(self.positions),
                    "fills": copy.deepcopy(self.fills)}

    # ------------------------------------------------------------------
    def evaluate_stops(self, prices):
        """v2.0 (Gate F, review P0-4): the BROKER-SIDE stop lifecycle
        - the price-monitoring + trigger cycle the sandbox previously
        lacked. For every symbol in ``prices`` whose position carries a
        protective stop:

        - LONG (qty > 0): the stop triggers when the observed price
          trades at or below ``stop_price``;
        - SHORT (qty < 0): at or above it;
        - the execution price is CONSERVATIVE: the observed market
          price when it gapped through the level (worse for the
          position than the stop), else the stop level itself;
        - the close flattens the position, records a ``stop_close``
          fill and a queryable broker-side stop order record
          (``STOP-<seq>-<symbol>``) so the whole execution trail is
          auditable over the wire.

        At-most-once by construction: a flat position carries no stop
        (a second price tick can never close it again). Returns the
        list of triggered stop executions."""
        if not isinstance(prices, dict):
            raise LiveAdapterError("prices must be an object of "
                                    "{symbol: price}")
        triggered = []
        with self._lock:
            for symbol, raw in prices.items():
                try:
                    price = float(raw)
                except (TypeError, ValueError) as exc:
                    raise LiveAdapterError(
                        f"price for {symbol!r} must be a positive finite "
                        "number") from exc
                if price <= 0 or not math.isfinite(price):
                    raise LiveAdapterError(
                        f"price for {symbol!r} must be a positive finite "
                        "number")
                pos = self.positions.get(symbol)
                if not pos or not pos.get("qty") or \
                        pos.get("stop_price") is None:
                    continue
                qty = float(pos["qty"])
                stop = float(pos["stop_price"])
                long_side = qty > 0
                hit = (price <= stop) if long_side else (price >= stop)
                if not hit:
                    continue
                # conservative execution: the WORSE of (observed,
                # stop level) for the closing side
                exec_px = price if (price < stop if long_side
                                    else price > stop) else stop
                close_qty = abs(qty)
                side = "sell" if long_side else "buy"
                # URL-safe identity: the queryable broker-side stop
                # order record (no path-unsafe characters - it must
                # be reachable over GET /orders/{cid})
                cid = ("STOP-%06d-%s"
                       % (len(self.orders) + 1,
                          str(symbol).replace("/", "-")))
                now = _utcnow()
                record = {
                    "client_order_id": cid,
                    "broker_order_id": f"DEMO-STOP-"
                                       f"{len(self.orders) + 1:06d}",
                    "symbol": symbol, "side": side, "qty": close_qty,
                    "order_type": "stop_close",
                    "limit_price": None,
                    "stop_dist": pos.get("stop_dist"),
                    "stop_basis": pos.get("stop_basis"),
                    "status": "Filled", "filled_qty": close_qty,
                    "avg_fill_price": round(exec_px, 8),
                    "fills": [{"qty": close_qty, "price": round(exec_px, 8),
                               "commission": 0.0, "filled_at": now,
                               "kind": "stop_close"}],
                    "kind": "stop_close",
                    "stop_price": round(stop, 8),
                    "trigger_price": round(price, 8),
                }
                self.orders[cid] = record
                self.fills.append({
                    "client_order_id": cid, "symbol": symbol,
                    "side": side, "qty": close_qty,
                    "price": round(exec_px, 8), "commission": 0.0,
                    "filled_at": now, "kind": "stop_close",
                    "stop_price": round(stop, 8),
                    "trigger_price": round(price, 8)})
                for k in ("stop_price", "stop_dist", "stop_basis",
                          "stop_order"):
                    pos.pop(k, None)
                pos["qty"] = 0.0
                pos["avg_price"] = 0.0
                triggered.append({
                    "symbol": symbol, "side": side,
                    "qty": round(close_qty, 10),
                    "stop_price": round(stop, 8),
                    "trigger_price": round(price, 8),
                    "exec_price": round(exec_px, 8),
                    "client_order_id": cid})
        return triggered


class DemoBrokerAdapter:
    """Demo-only broker adapter (Phase E) - never a real transport.

    v1.9 (Gate B / P0-06 close-out):
    - a REAL-socket sandbox transport (demo-http://) is now accepted -
      still demo-scoped, real endpoints stay refused;
    - the durability contract is honest and fail-closed: ``_persist``
      latches ``persistence_ok``, every mutating call reports
      ``durable``, and while the adapter cannot durably record its
      state NO new order is sent to the broker (an accepted-but-
      unrecorded external order is the worst outcome);
    - the stop contract (stop_dist/stop_basis) travels end-to-end:
      validated, bound in the idempotency fingerprint, carried in the
      transport payload and stored on the order record.
    """

    _DEMO_ENDPOINT_PREFIXES = ("demo://", "demo-http://", "demo-https://")

    def __init__(self, transport, *, symbols=None, state_path="",
                 account_id="demo-account"):
        endpoint = str(getattr(transport, "endpoint", "demo://unknown"))
        self._validate_endpoint(endpoint, transport)
        self.transport = transport
        self.symbols = list(symbols or [])
        self.state_path = str(state_path or "")
        self.account_id = str(account_id)
        self._lock = threading.RLock()
        self.orders = {}
        self.processed_client_ids = {}
        self.audit = []
        self.persistence_ok = True          # v1.9: durability latch
        self.persistence_error = None
        self.kill_switch = {"active": False, "activated_at": None,
                            "operator": None, "reason": None}
        self.restored_from = None

    def _validate_endpoint(self, endpoint, transport):
        """Class hook (v1.9 Gate E): the demo adapter only accepts a
        demo-scoped transport. The REAL adapter (live/real_adapter)
        overrides this with its own endpoint + code gates - everything
        else in this class (the honest order lifecycle, idempotency,
        Unknown recovery, reconciliation, the durability contract) is
        the SAME discipline a real broker deserves."""
        if not endpoint.startswith(self._DEMO_ENDPOINT_PREFIXES):
            raise PermissionError(
                "live real endpoints are refused in this build - the "
                "demo adapter only accepts a demo-scoped transport "
                "(demo://, demo-http:// or demo-https://)")

    # ------------------------------------------------------------------
    def _audit(self, event, **facts):
        self.audit.append({"event": event, "ts": _utcnow(), **facts})

    @property
    def live_trading_allowed(self):
        try:
            from ..paper.adapter import LIVE_TRADING_ALLOWED
            return bool(LIVE_TRADING_ALLOWED)
        except Exception:
            return False

    def activate_kill_switch(self, operator="unknown", reason="not given"):
        """v1.9 (P0-06 close-out): the switch ALWAYS latches in memory
        first (the safe direction), but the return value states
        honestly whether that activation is DURABLE - the same
        contract as the PaperBroker."""
        with self._lock:
            self.kill_switch = {"active": True, "activated_at": _utcnow(),
                                "operator": str(operator)[:80],
                                "reason": str(reason)[:300]}
            self._audit("kill_switch_activated", operator=operator,
                        reason=reason)
            persisted = self._persist()
            return {"active": True, "persisted": persisted,
                    "persistence_ok": self.persistence_ok}

    def deactivate_kill_switch(self, operator="unknown", reason="not given"):
        """v1.9 (P0-06 close-out): an unpersisted CLEAR leaves the
        durable switch ACTIVE - after a restart the account comes
        back SAFE (active). The return value says so."""
        with self._lock:
            self.kill_switch = {"active": False, "activated_at": None,
                                "operator": str(operator)[:80],
                                "reason": str(reason)[:300]}
            self._audit("kill_switch_cleared", operator=operator,
                        reason=reason)
            persisted = self._persist()
            return {"active": False, "persisted": persisted,
                    "persistence_ok": self.persistence_ok}

    # ------------------------------------------------------------------
    def submit_intent(self, intent):
        """Idempotent demo submit. Never assumes a timeout = not received."""
        if not isinstance(intent, dict):
            raise LiveAdapterError("intent must be an object")
        cid = intent.get("client_order_id")
        if not isinstance(cid, str) or not cid or len(cid) > 128:
            raise LiveAdapterError(
                "client_order_id is required (1..128 chars)")
        symbol = intent.get("symbol")
        side = intent.get("side")
        qty = intent.get("qty")
        if side not in _SIDE_VALUES:
            raise LiveAdapterError("side must be buy or sell")
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or \
                not math.isfinite(float(qty)) or float(qty) <= 0:
            raise LiveAdapterError("qty must be a positive finite number")
        if self.symbols and symbol not in self.symbols:
            raise LiveAdapterError(f"unknown symbol {symbol!r}")
        if intent.get("api_key") or intent.get("secret"):
            raise LiveAdapterError(
                "credentials must never travel in an order intent")
        # v1.9 (Gate B): the stop contract - the SAME validation the
        # PaperBroker applies (stop_dist a positive finite ratio,
        # stop_basis a short label). It is bound in the fingerprint,
        # carried in the transport payload and stored on the order.
        stop_dist = intent.get("stop_dist")
        if stop_dist is not None:
            if isinstance(stop_dist, bool) \
                    or not isinstance(stop_dist, (int, float)) \
                    or not math.isfinite(float(stop_dist)) \
                    or float(stop_dist) <= 0:
                raise LiveAdapterError(
                    "stop_dist must be a positive finite price ratio")
            stop_dist = float(stop_dist)
        stop_basis = intent.get("stop_basis")
        if stop_basis is not None:
            stop_basis = str(stop_basis)[:64]
        fp = _fingerprint(intent)
        with self._lock:
            prev = self.processed_client_ids.get(cid)
            if prev is not None:
                if prev["fingerprint"] != fp:
                    self._audit("idempotency_key_conflict",
                                client_order_id=cid)
                    raise LiveAdapterError(
                        "idempotency_key_conflict: same client_order_id "
                        "with different content")
                replayed = copy.deepcopy(self.orders[prev["order_id"]])
                replayed["replayed"] = True
                replayed["durable"] = self.persistence_ok
                return replayed
            # v1.9 (P0-06 close-out): fail-closed durability - while
            # the adapter cannot durably record its state NO new order
            # is sent to the broker (an accepted-but-unrecorded
            # external order is the worst outcome). Replays above stay
            # available - they are read-only queries of what happened.
            if not self.persistence_ok:
                self._audit("order_refused", client_order_id=cid,
                            reason_code="durability_failure")
                raise LiveAdapterError(
                    "durability_failure: the adapter cannot durably "
                    "record its state - fix persistence before "
                    "submitting new orders")
            if self.kill_switch.get("active"):
                order = {
                    "order_id": f"LD-{len(self.orders) + 1:06d}",
                    "client_order_id": cid, "symbol": symbol, "side": side,
                    "qty": float(qty),
                    "order_type": intent.get("order_type", "market"),
                    "limit_price": intent.get("limit_price"),
                    "stop_dist": stop_dist, "stop_basis": stop_basis,
                    "status": "Rejected",
                    "reason_code": "kill_switch_active",
                    "filled_qty": 0.0, "avg_fill_price": 0.0,
                    "fills": [], "created_at": _utcnow(),
                }
                self.orders[order["order_id"]] = order
                self.processed_client_ids[cid] = {
                    "order_id": order["order_id"], "fingerprint": fp}
                self._audit("order_rejected", client_order_id=cid,
                            reason_code="kill_switch_active")
                persisted = self._persist()
                out = copy.deepcopy(order)
                out["durable"] = persisted
                return out
            order = {
                "order_id": f"LD-{len(self.orders) + 1:06d}",
                "client_order_id": cid, "symbol": symbol, "side": side,
                "qty": float(qty),
                "order_type": intent.get("order_type", "market"),
                "limit_price": intent.get("limit_price"),
                "stop_dist": stop_dist, "stop_basis": stop_basis,
                "status": "Created", "filled_qty": 0.0,
                "avg_fill_price": 0.0, "fills": [],
                "reason_code": None, "broker_order_id": None,
                "created_at": _utcnow(), "updated_at": _utcnow(),
            }
            self.orders[order["order_id"]] = order
            self._audit("order_created", order_id=order["order_id"],
                        client_order_id=cid)
            order["status"] = "Submitted"
            try:
                res = self.transport.submit({
                    "client_order_id": cid, "symbol": symbol, "side": side,
                    "qty": float(qty),
                    "order_type": order["order_type"],
                    "limit_price": order["limit_price"],
                    # v1.9 (Gate B): the stop contract rides the payload
                    "stop_dist": stop_dist, "stop_basis": stop_basis,
                })
            except DemoTimeout as exc:
                # timeout after send: the broker MAY have received it -
                # never reject, never resubmit blindly.
                order["status"] = "Unknown"
                order["reason_code"] = "submit_timeout_recovery_required"
                order["detail"] = str(exc)[:200]
                order["updated_at"] = _utcnow()
                self.processed_client_ids[cid] = {
                    "order_id": order["order_id"], "fingerprint": fp}
                self._audit("order_unknown", order_id=order["order_id"],
                            client_order_id=cid, reason="submit_timeout")
                persisted = self._persist()
                out = copy.deepcopy(order)
                out["durable"] = persisted
                return out
            self.processed_client_ids[cid] = {
                "order_id": order["order_id"], "fingerprint": fp}
            if res is None:
                order["status"] = "Unknown"
                order["reason_code"] = "submit_response_lost"
                order["updated_at"] = _utcnow()
                self._audit("order_unknown", order_id=order["order_id"],
                            client_order_id=cid,
                            reason="submit_response_lost")
                persisted = self._persist()
                out = copy.deepcopy(order)
                out["durable"] = persisted
                return out
            self._apply_transport_state(order, res)
            self._audit("order_submitted", order_id=order["order_id"],
                        broker_order_id=order.get("broker_order_id"),
                        status=order["status"])
            persisted = self._persist()
            out = copy.deepcopy(order)
            out["durable"] = persisted
            return out

    def _apply_transport_state(self, order, state):
        order["broker_order_id"] = state.get("broker_order_id")
        order["status"] = state.get("status", order["status"])
        order["filled_qty"] = float(state.get("filled_qty", 0.0))
        order["avg_fill_price"] = float(state.get("avg_fill_price", 0.0))
        order["fills"] = copy.deepcopy(state.get("fills", []))
        if order["filled_qty"] <= 0 and order["status"] == "Accepted":
            order["status"] = "Accepted"
        order["updated_at"] = _utcnow()

    def recover_unknown(self):
        """Query the demo broker for every Unknown order and reconcile."""
        out = []
        with self._lock:
            for order in self.orders.values():
                if order["status"] != "Unknown":
                    continue
                res = self.transport.query_order(order["client_order_id"])
                if res is None:
                    order["status"] = "ReconciliationRequired"
                    order["reason_code"] = "unknown_order_not_found_at_broker"
                    self._audit(
                        "order_reconciliation_required",
                        order_id=order["order_id"],
                        reason=order["reason_code"])
                else:
                    self._apply_transport_state(order, res)
                    order["reason_code"] = None
                    self._audit("order_recovered",
                                order_id=order["order_id"],
                                status=order["status"],
                                broker_order_id=order.get(
                                    "broker_order_id"))
                out.append(copy.deepcopy(order))
            persisted = True
            if out:
                persisted = self._persist()
                for o in out:
                    o["durable"] = persisted
        return out

    def sync(self):
        """Poll transport order states for working orders + apply fills."""
        changed = []
        with self._lock:
            for order in self.orders.values():
                if order["status"] not in (
                        "Submitted", "Accepted", "PartiallyFilled",
                        "Unknown", "CancelPending", "ReplacePending"):
                    continue
                res = self.transport.query_order(order["client_order_id"])
                if res is None:
                    continue
                before = (order["status"], order["filled_qty"],
                          order["avg_fill_price"])
                self._apply_transport_state(order, res)
                now = (order["status"], order["filled_qty"],
                       order["avg_fill_price"])
                if now != before:
                    changed.append(copy.deepcopy(order))
                    self._audit("order_synced",
                                order_id=order["order_id"],
                                status=order["status"],
                                filled_qty=order["filled_qty"])
            persisted = True
            if changed:
                persisted = self._persist()
                for o in changed:
                    o["durable"] = persisted
        return changed

    def cancel(self, order_id):
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise LiveAdapterError(f"unknown order {order_id!r}")
            if order["status"] in TERMINAL_STATES:
                raise LiveAdapterError(
                    f"cannot cancel order in terminal state "
                    f"{order['status']}")
            order["status"] = "CancelPending"
            order["updated_at"] = _utcnow()
            res = self.transport.cancel(order["client_order_id"])
            if res is not None:
                self._apply_transport_state(order, res)
            else:
                order["status"] = "ReconciliationRequired"
                order["reason_code"] = "cancel_unconfirmed"
            self._audit("order_cancel", order_id=order_id,
                        status=order["status"])
            persisted = self._persist()
            out = copy.deepcopy(order)
            out["durable"] = persisted
            return out

    def replace(self, order_id, *, qty=None, limit_price=None):
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise LiveAdapterError(f"unknown order {order_id!r}")
            if order["status"] not in ("Accepted", "PartiallyFilled"):
                raise LiveAdapterError(
                    f"cannot replace order in state {order['status']}")
            changes = {}
            if qty is not None:
                qty = float(qty)
                if qty <= 0 or not math.isfinite(qty):
                    raise LiveAdapterError("replace qty must be positive")
                if qty < order["filled_qty"] - 1e-12:
                    raise LiveAdapterError(
                        "replace qty below already-filled quantity")
                changes["qty"] = qty
            if limit_price is not None:
                limit_price = float(limit_price)
                if limit_price <= 0 or not math.isfinite(limit_price):
                    raise LiveAdapterError(
                        "replace limit_price must be positive")
                changes["limit_price"] = limit_price
            if not changes:
                raise LiveAdapterError("replace requires qty or limit_price")
            order["status"] = "ReplacePending"
            res = self.transport.replace(order["client_order_id"], changes)
            if res is not None:
                order["qty"] = float(res.get("qty", order["qty"]))
                order["limit_price"] = res.get("limit_price",
                                               order["limit_price"])
                self._apply_transport_state(order, res)
            else:
                order["status"] = "ReconciliationRequired"
                order["reason_code"] = "replace_unconfirmed"
            self._audit("order_replace", order_id=order_id,
                        changes=changes, status=order["status"])
            persisted = self._persist()
            out = copy.deepcopy(order)
            out["durable"] = persisted
            return out

    def reconcile(self):
        """Compare the adapter's view with the demo broker snapshot."""
        with self._lock:
            snap = self.transport.snapshot()
            local_open = {
                o["client_order_id"]: o for o in self.orders.values()
                if o["status"] not in TERMINAL_STATES}
            broker_open = {
                cid: o for cid, o in (snap.get("orders") or {}).items()
                if o.get("status") not in TERMINAL_STATES}
            diffs = []
            for cid, o in local_open.items():
                b = broker_open.get(cid) or (snap.get("orders") or {}).get(cid)
                if b is None:
                    diffs.append({"client_order_id": cid,
                                  "issue": "missing_at_broker"})
                elif b.get("status") not in TERMINAL_STATES and \
                        (o.get("status") == "Unknown"
                         or float(o.get("filled_qty", 0.0))
                         != float(b.get("filled_qty", 0.0))):
                    diffs.append({"client_order_id": cid,
                                  "issue": "state_mismatch",
                                  "local": o.get("status"),
                                  "broker": b.get("status")})
            for cid, b in broker_open.items():
                if cid not in local_open:
                    diffs.append({"client_order_id": cid,
                                  "issue": "broker_order_not_local"})
            for d in diffs:
                for o in self.orders.values():
                    if o["client_order_id"] == d["client_order_id"]:
                        if o["status"] not in TERMINAL_STATES:
                            o["status"] = "ReconciliationRequired"
                        d["order_id"] = o["order_id"]
            result = {"ok": not diffs, "differences": diffs,
                      "checked_at": _utcnow(),
                      "broker_orders": len(snap.get("orders") or {}),
                      "local_orders": len(self.orders)}
            if diffs:
                self._audit("reconciliation_breach",
                            differences=len(diffs))
                # v1.9 (P0-06 close-out): the breach save's RESULT is
                # reported - a breach that could not be saved is a live
                # safety fact, never a silent loss.
                result["durable"] = self._persist()
            return result

    def state(self):
        with self._lock:
            return {
                "mode": "live_demo",
                "demo_only": True,
                "live_trading_allowed": self.live_trading_allowed,
                "note": ("DEMO adapter only - no real broker transport; "
                         "real trading is gated off by "
                         "LIVE_TRADING_ALLOWED=False"),
                "account_id": self.account_id,
                "endpoint": str(getattr(self.transport, "endpoint", "")),
                "orders": copy.deepcopy(list(self.orders.values())),
                "open_orders": [o["order_id"] for o in self.orders.values()
                                if o["status"] not in TERMINAL_STATES],
                "kill_switch": dict(self.kill_switch),
                "persistence_ok": self.persistence_ok,
                "persistence_error": self.persistence_error,
                "restored_from": self.restored_from,
                "audit_count": len(self.audit),
            }

    # ------------------------------------------------------------------
    # persistence (restart / reconciliation requirement)
    # ------------------------------------------------------------------
    def _serializable(self):
        return {
            "schema_version": 1,
            "saved_at": _utcnow(),
            "account_id": self.account_id,
            "orders": self.orders,
            "processed_client_ids": self.processed_client_ids,
            "audit": self.audit,
            "kill_switch": self.kill_switch,
            # v1.9 (Gate B): the broker-side snapshot is only embedded
            # for an IN-PROCESS transport (that IS the broker). An HTTP
            # sandbox broker owns its own durable state - persisting
            # must not depend on a network round trip, and restore()
            # never rehydrates an external transport from this file.
            "transport_snapshot": self._transport_snapshot(),
        }

    def _transport_snapshot(self):
        if isinstance(self.transport, InMemoryDemoTransport):
            return self.transport.snapshot()
        return {"mode": "external",
                "endpoint": str(getattr(self.transport, "endpoint", ""))}

    def _persist(self):
        """v1.9 (P0-06 close-out): the honest durability contract - a
        failure latches ``persistence_ok=False`` (new orders to the
        broker are REFUSED until the write heals) and an audit event
        records the degraded write; recovery latches it back."""
        if not self.state_path:
            return True
        try:
            with self._lock:
                payload = json.dumps(self._serializable(), indent=1)
                os.makedirs(os.path.dirname(
                    os.path.abspath(self.state_path)) or ".",
                    exist_ok=True)
                tmp = self.state_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.state_path)
            if not self.persistence_ok:
                self.persistence_ok = True
                self.persistence_error = None
                self._audit("persistence_recovered")
            return True
        except Exception as exc:  # noqa: BLE001 - the adapter stays up
            self.persistence_ok = False
            self.persistence_error = type(exc).__name__
            self._audit("persistence_failure",
                        error=self.persistence_error)
            return False

    @classmethod
    def restore(cls, path, transport, *, symbols=None):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema_version") != 1:
            raise LiveAdapterError(
                f"unsupported demo adapter state schema "
                f"{data.get('schema_version')!r}")
        adapter = cls(transport, symbols=symbols, state_path=path,
                      account_id=data.get("account_id", "demo-account"))
        with adapter._lock:
            adapter.orders = dict(data.get("orders") or {})
            adapter.processed_client_ids = dict(
                data.get("processed_client_ids") or {})
            adapter.audit = list(data.get("audit") or [])
            adapter.kill_switch = data.get("kill_switch",
                                           adapter.kill_switch)
            # v1.9: the durability latch starts healthy on restore;
            # the restored state is re-saved immediately below so a
            # broken target reveals itself at startup, not mid-flight
            adapter.persistence_ok = True
            adapter.persistence_error = None
            adapter.restored_from = {"path": os.path.basename(path),
                                     "saved_at": data.get("saved_at")}
            # rehydrate the in-memory demo transport so reconciliation
            # compares against the same broker-side state
            snap = data.get("transport_snapshot") or {}
            if isinstance(transport, InMemoryDemoTransport) \
                    and snap.get("mode") != "external":
                transport.orders = copy.deepcopy(snap.get("orders") or {})
                transport.positions = copy.deepcopy(
                    snap.get("positions") or {})
                transport.fills = copy.deepcopy(snap.get("fills") or [])
            adapter._audit("state_restored",
                           path=os.path.basename(path))
            adapter._persist()
        return adapter
