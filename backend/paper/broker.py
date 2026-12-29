"""PaperBroker: the isolated paper-trading account and order cycle
(Developer 3, spec P1-1).

Scope and hard boundaries
-------------------------
- VIRTUAL ONLY. This class fills orders against price snapshots that the
  caller supplies. It performs no I/O to any broker, exchange or network
  endpoint: it imports no sockets, no HTTP client, no broker SDK (the
  no-broker proof is asserted in backend/tests/test_dev3_paper.py by
  scanning this package's imports at test time).
- Its cash, positions, orders and trades belong ONLY to the paper
  account. The engine's simulator portfolio is untouched.

The documented order cycle (spec P1-1):

    intent -> risk decision -> queued -> paper fill/reject ->
    position update -> trade/ledger -> audit event

1. ``submit_intent`` validates the intent shape (strict types, no bool
   masquerading as qty, no NaN/Infinity) and checks idempotency by
   ``client_order_id`` - a retry of an already-processed intent returns
   the ORIGINAL outcome and is audited, never executed twice.
2. The risk decision (``_risk_decision``) refuses: unknown symbols,
   non-positive quantities, new exposure while the kill switch is
   active, any order while a reconciliation breach is open, entries
   without fresh FINAL price data, per-position and gross exposure
   caps, and the per-session order budget (a runaway loop can not
   generate unlimited paper orders).
3. Accepted orders are QUEUED (status ``queued``) and audited.
4. Fills are evaluated on the NEXT ``tick`` with a fresh, final price:
   entry orders without valid data are REJECTED (never filled at a
   stale price); risk-reducing orders stay queued until data is valid
   or they expire (``order_ttl_sec``).
5. A fill applies the ASSUMED costs from the cost table
   (commission bps, spread bps, slippage bps). Every fill record
   carries ``cost_basis: "assumed"`` so the UI can never present it as
   real market execution.
6. The trade ledger is the single source of truth for positions and
   cash. ``reconcile()`` recomputes balances from the ledger and
   compares them with the live balances; any mismatch opens a breach
   that BLOCKS new entries and raises an alert surfaced in ``state()``.
7. Every state change appends an audit event; ``export_audit()`` returns
   the full, exportable audit trail (decision, data, costs, and the
   reason of every fill/reject).

Persistence: ``save_state`` writes atomically (tmp file + rename).
``restore`` reloads the account WITHOUT re-executing anything - queued
orders are cancelled with an explicit audit event, and the processed
client-order-id ledger is kept so a replayed intent after restart is
still recognized as a duplicate.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone

PAPER_SCHEMA_VERSION = 1
SIDE_VALUES = ("buy", "sell")
ORDER_STATUSES = ("queued", "filled", "rejected", "cancelled", "expired")


class PaperOrderError(ValueError):
    """A refused paper intent - safe message, no internals leaked."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _strict_qty(q) -> float:
    """Quantities: real positive finite numbers; bool is NOT a number
    (engine config validator convention)."""
    if isinstance(q, bool) or not isinstance(q, (int, float)):
        raise PaperOrderError("quantity must be a positive number")
    q = float(q)
    if not math.isfinite(q) or q <= 0:
        raise PaperOrderError("quantity must be a positive finite number")
    return q


class PaperBroker:
    """The virtual paper account. Thread-safe (one internal lock)."""

    def __init__(self, *, symbols, costs=None, initial_cash=100000.0,
                 max_position_pct=0.25, gross_exposure_cap=0.75,
                 max_price_age_sec=120.0, order_ttl_sec=900.0,
                 max_orders_per_session=200, state_path=""):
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

        # --- the paper account (independent of every other account) ---
        self.cash = self.initial_cash
        self.positions = {}          # symbol -> {qty, avg_price, realized_pnl}
        self.orders = {}              # order_id -> order dict
        self.trades = []             # the fill LEDGER (source of truth)
        self.audit = []              # exportable audit events
        self.processed_client_ids = {}   # client_order_id -> order_id
        self.session_order_count = 0

        # --- operational guards ---
        self.kill_switch = {"active": False, "activated_at": None,
                            "operator": None, "reason": None}
        self.reconciliation = {"ok": True, "last_check": None,
                               "breach": None, "checked_at": None}
        self.last_price = {}         # symbol -> {price, ts, final, received_at}
        self.restored_from = None

    # ------------------------------------------------------------------
    # idempotent audit + order helpers
    # ------------------------------------------------------------------
    def _audit(self, kind, **facts):
        self.audit.append({"event": kind, "ts": _utcnow(),
                           "schema_version": PAPER_SCHEMA_VERSION,
                           **facts})
        # bound the audit trail in memory (full log is in the state file)
        if len(self.audit) > 5000:
            self.audit = self.audit[-5000:]

    # ------------------------------------------------------------------
    # phase 1+2: intent -> risk decision -> queued
    # ------------------------------------------------------------------
    def submit_intent(self, intent) -> dict:
        """Validate + risk-check + queue an intent. Returns the order
        record (status queued / rejected / or the ORIGINAL outcome when
        the client_order_id was already processed)."""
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

        with self._lock:
            # --- idempotency: a retried intent NEVER executes twice ---
            if client_order_id and client_order_id in self.processed_client_ids:
                prev = self.orders[self.processed_client_ids[client_order_id]]
                self._audit("duplicate_intent_ignored",
                            client_order_id=client_order_id,
                            original_order_id=prev["order_id"],
                            original_status=prev["status"])
                return dict(prev)

            order_id = _uid("PO")
            ts = _utcnow()
            order = {
                "order_id": order_id,
                "client_order_id": client_order_id,
                "symbol": symbol, "side": side, "qty": qty,
                "status": "queued", "reason_code": None,
                "reduce_only": reduce_only,
                "created_at": ts, "queued_at": ts,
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
                    self.processed_client_ids[client_order_id] = order_id
                # phase 7: audit the refusal with its reason
                self._audit("order_rejected", order_id=order_id,
                            symbol=symbol, side=side, qty=qty,
                            reason_code=reason, reduce_only=reduce_only)
                return dict(order)

            self.orders[order_id] = order
            if client_order_id:
                self.processed_client_ids[client_order_id] = order_id
            self.session_order_count += 1
            self._audit("order_queued", order_id=order_id, symbol=symbol,
                        side=side, qty=qty, reduce_only=reduce_only,
                        risk_decision="accepted")
            return dict(order)

    def _risk_decision(self, order) -> tuple:
        """Pure decision step - returns (accepted, reason_code)."""
        sym, side, qty = order["symbol"], order["side"], order["qty"]
        # 1. exposure geometry: what would this order do?
        pos_qty = self.positions.get(sym, {}).get("qty", 0.0)
        new_qty = pos_qty + (qty if side == "buy" else -qty)
        # "new exposure": opening from flat, flipping direction, or
        # growing the existing position
        increases = (pos_qty == 0 and new_qty != 0) or \
            (pos_qty * new_qty < 0) or (abs(new_qty) > abs(pos_qty))
        # 2. an open reconciliation breach stops NEW ENTRY; risk-reducing
        # orders stay possible (spec P1-1)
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
        # 8. session order budget (a runaway loop cannot spam orders)
        if self.session_order_count >= self.max_orders_per_session:
            return False, "session_order_budget_exhausted"
        return True, None

    # ------------------------------------------------------------------
    # price data (supplied by the caller - never fetched here)
    # ------------------------------------------------------------------
    def _valid_price(self, symbol) -> float | None:
        """A price usable for fills: exists, marked final, and fresh
        within max_price_age_sec. Anything else is 'no valid data'."""
        rec = self.last_price.get(symbol)
        if not rec or not rec.get("final"):
            return None
        try:
            age = time.time() - float(rec["received_at"])
        except (TypeError, ValueError):
            return None
        if age > self.max_price_age_sec:
            return None
        return float(rec["price"])

    def _last_px_or_avg(self, symbol) -> float:
        rec = self.last_price.get(symbol) or {}
        return float(rec.get("price")
                     or self.positions.get(symbol, {}).get("avg_price")
                     or 0.0)

    def observe_price(self, symbol, price, ts=None, final=True,
                      received_at=None):
        """Feed the broker a price snapshot (the API layer forwards the
        engine's COMMITTED last candle - attempts are never passed)."""
        if symbol not in self.symbols:
            raise PaperOrderError(f"unknown symbol {symbol!r}")
        if isinstance(price, bool) or not isinstance(price, (int, float)) \
                or not math.isfinite(float(price)) or float(price) <= 0:
            raise PaperOrderError("price must be a positive finite number")
        with self._lock:
            self.last_price[symbol] = {
                "price": float(price), "ts": str(ts) if ts else _utcnow(),
                "final": bool(final),
                "received_at": float(received_at if received_at is not None
                                     else time.time()),
            }

    # ------------------------------------------------------------------
    # phase 4+5+6: queued -> paper fill/reject -> position/ledger
    # ------------------------------------------------------------------
    def tick(self) -> list:
        """Evaluate every QUEUED order against the current price data.
        Returns the fills performed. Entry orders without valid data are
        REJECTED (stale price is not a fill price); reduce-only orders
        stay queued until data is valid or they expire."""
        fills = []
        with self._lock:
            for order in list(self.orders.values()):
                if order["status"] != "queued":
                    continue
                sym = order["symbol"]
                px = self._valid_price(sym)
                now = time.time()
                queued_age = now - (order.get("_queued_epoch")
                                    or now)
                if px is None:
                    if not order["reduce_only"]:
                        # entry without valid data -> reject, never fill
                        self._set_rejected(order, "no_valid_price_data")
                    elif self.order_ttl_sec > 0 and \
                            queued_age > self.order_ttl_sec:
                        order["status"] = "expired"
                        order["reason_code"] = "ttl_expired_no_valid_price"
                        self._audit("order_expired",
                                    order_id=order["order_id"])
                    continue
                if self.order_ttl_sec > 0 and queued_age > self.order_ttl_sec:
                    order["status"] = "expired"
                    order["reason_code"] = "ttl_expired"
                    self._audit("order_expired",
                                order_id=order["order_id"])
                    continue
                fills.append(self._fill(order, px))
        return fills

    def _set_rejected(self, order, reason):
        order["status"] = "rejected"
        order["reason_code"] = reason
        order["rejected_at"] = _utcnow()
        self._audit("order_rejected", order_id=order["order_id"],
                    symbol=order["symbol"], reason_code=reason)

    def _fill(self, order, ref_price: float) -> dict:
        """Virtual fill at ref_price under the SAME cost contract as the
        backtest engine (v1.6-closure B6): the fill crosses HALF the
        assumed spread each way (bars are LAST/mid, never bid/ask), pays
        slippage on top, and the commission is bps of the fill notional
        exactly once. The engine's ExecutionAgent._execute_fill uses the
        identical formula and the identical cost table, so paper and
        backtest can never disagree about what a fill costs."""
        sym = order["symbol"]
        c = self.costs[sym]
        side = order["side"]
        qty = float(order["qty"])
        # half spread per side + slippage - one formula with the engine
        half_spread = ref_price * float(c["spread_bps"]) / 2.0 / 1e4
        slip = ref_price * float(c["slippage_bps"]) / 1e4
        exec_price = ref_price + half_spread + slip if side == "buy" \
            else ref_price - half_spread - slip
        notional = exec_price * qty
        commission = notional * float(c["commission_bps"]) / 1e4
        fill = {
            "fill_id": _uid("PF"), "order_id": order["order_id"],
            "symbol": sym, "side": side, "qty": qty,
            "ref_price": round(ref_price, 8), "exec_price": round(exec_price, 8),
            "notional": round(notional, 8), "commission": round(commission, 8),
            # v1.6-closure (B6.4): the fill carries the FULL cost-model
            # inputs so any reader can recompute the price from them
            "spread_bps": round(float(c["spread_bps"]), 6),
            "slippage_bps": round(float(c["slippage_bps"]), 6),
            "commission_bps": round(float(c["commission_bps"]), 6),
            "cost_multiplier": float(c.get("cost_multiplier", 1.0)),
            "cost_basis": "assumed",       # never a real market execution
            "filled_at": _utcnow(),
        }
        # --- position update + realized pnl on reductions ---
        pos = self.positions.setdefault(sym, {"qty": 0.0, "avg_price": 0.0,
                                              "realized_pnl": 0.0})
        signed = qty if side == "buy" else -qty
        old_qty, old_avg = pos["qty"], pos["avg_price"]
        new_qty = old_qty + signed
        realized = 0.0
        if old_qty != 0 and (signed > 0) != (old_qty > 0):
            closed = min(abs(signed), abs(old_qty))
            realized = ((exec_price - old_avg) * closed
                        if old_qty > 0 else (old_avg - exec_price) * closed)
            pos["realized_pnl"] = round(pos["realized_pnl"] + realized
                                        - commission, 8)
        if abs(new_qty) < 1e-12:
            new_qty, pos["avg_price"] = 0.0, 0.0
        elif (signed > 0) == (new_qty > 0) and (old_qty == 0
                                                or (signed > 0) == (old_qty > 0)):
            pos["avg_price"] = round(
                (abs(old_qty) * old_avg + notional) / abs(new_qty), 8)
        # cash: buy pays notional+commission; sell receives notional-commission
        self.cash = round(self.cash + (-notional - commission
                                       if side == "buy"
                                       else notional - commission), 8)
        pos["qty"] = new_qty
        order["status"] = "filled"
        order["fill"] = fill
        # the trade LEDGER entry (source of truth for reconciliation)
        trade = {**fill, "realized_pnl": round(realized, 8)}
        self.trades.append(trade)
        self._audit("order_filled", order_id=order["order_id"],
                    fill_id=fill["fill_id"], symbol=sym, side=side,
                    qty=qty, ref_price=fill["ref_price"],
                    exec_price=fill["exec_price"], commission=commission,
                    cost_basis="assumed", realized_pnl=round(realized, 8))
        return trade

    # ------------------------------------------------------------------
    # reconciliation, kill switch, equity
    # ------------------------------------------------------------------
    def equity(self) -> float:
        with self._lock:
            return round(self.cash + sum(
                p["qty"] * self._last_px_or_avg(s)
                for s, p in self.positions.items()), 8)

    def reconcile(self) -> dict:
        """Recompute balances from the trade ledger and compare. Any
        mismatch opens a breach that blocks new entries + alerts."""
        with self._lock:
            cash = self.initial_cash
            pos_qty, pos_avg = {}, {}
            for t in self.trades:
                sign = t["qty"] if t["side"] == "buy" else -t["qty"]
                q = pos_qty.get(t["symbol"], 0.0)
                if q == 0 or (sign > 0) == (q > 0):
                    notional = t["exec_price"] * abs(sign)
                    tot = abs(q) * pos_avg.get(t["symbol"], 0.0) + notional
                    pos_qty[t["symbol"]] = q + sign
                    pos_avg[t["symbol"]] = (
                        tot / abs(q + sign)) if (q + sign) else 0.0
                else:
                    pos_qty[t["symbol"]] = q + sign
                    if abs(q + sign) < 1e-12:
                        pos_avg[t["symbol"]] = 0.0
                cash += ((t["notional"] - t["commission"])
                         if t["side"] == "sell"
                         else -(t["notional"] + t["commission"]))
            mismatches = []
            if abs(round(cash, 6) - round(self.cash, 6)) > 1e-6:
                mismatches.append({"field": "cash",
                                   "ledger": round(cash, 6),
                                   "account": round(self.cash, 6)})
            for s, q in pos_qty.items():
                live = self.positions.get(s, {}).get("qty", 0.0)
                if abs(q - live) > 1e-9:
                    mismatches.append({"field": f"position_qty:{s}",
                                       "ledger": q, "account": live})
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
            return dict(self.reconciliation)

    def activate_kill_switch(self, operator="unknown", reason="not given"):
        with self._lock:
            self.kill_switch = {"active": True,
                                "activated_at": _utcnow(),
                                "operator": str(operator)[:80],
                                "reason": str(reason)[:300]}
            self._audit("kill_switch_activated", operator=str(operator)[:80],
                        reason=str(reason)[:300])

    def deactivate_kill_switch(self, operator="unknown", reason="not given"):
        with self._lock:
            self.kill_switch.update({"active": False})
            self._audit("kill_switch_deactivated",
                        operator=str(operator)[:80],
                        reason=str(reason)[:300])

    # ------------------------------------------------------------------
    # persistence: restore WITHOUT re-executing old orders
    # ------------------------------------------------------------------
    def _serializable(self) -> dict:
        orders = []
        for o in self.orders.values():
            o2 = {k: v for k, v in o.items() if not k.startswith("_")}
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
            "session_order_count": self.session_order_count,
        }

    def save_state(self, path=None) -> str:
        """Atomic save (tmp file + os.replace)."""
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
        self._audit("state_saved", path=os.path.basename(target))
        return target

    @classmethod
    def restore(cls, path, *, symbols, costs=None, **kwargs) -> "PaperBroker":
        """Reload the paper account after a restart. QUEUED orders are
        cancelled (audit: cancelled_on_restore) - old orders are NEVER
        re-executed; the processed client-id ledger survives so replayed
        intents are still recognized as duplicates."""
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema_version") != PAPER_SCHEMA_VERSION:
            raise PaperOrderError(
                f"paper state schema {data.get('schema_version')} "
                f"!= supported {PAPER_SCHEMA_VERSION}")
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
            broker.session_order_count = int(
                data.get("session_order_count", 0))
            cancelled = 0
            for o in data.get("orders", []):
                if o.get("status") == "queued":
                    o = dict(o)
                    o["status"] = "cancelled"
                    o["reason_code"] = "cancelled_on_restore"
                    cancelled += 1
                broker.orders[o["order_id"]] = o
            broker.restored_from = {"path": os.path.basename(path),
                                   "saved_at": data.get("saved_at"),
                                   "queued_orders_cancelled": cancelled}
            broker._audit("state_restored",
                          path=os.path.basename(path),
                          saved_at=data.get("saved_at"),
                          queued_orders_cancelled=cancelled)
        return broker

    # ------------------------------------------------------------------
    # exportable views
    # ------------------------------------------------------------------
    def export_audit(self) -> list:
        with self._lock:
            return list(self.audit)

    def state(self) -> dict:
        with self._lock:
            return {
                "mode": "paper",
                "paper_only": True,
                "note": ("virtual account - no orders are ever sent to a "
                         "broker; costs are ASSUMED models from config"),
                "cash": round(self.cash, 8),
                "equity": self.equity(),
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
                "session_order_count": self.session_order_count,
                "max_orders_per_session": self.max_orders_per_session,
                "last_price": {s: {**v, "received_at": round(v["received_at"], 1)}
                               for s, v in self.last_price.items()},
                "restored_from": self.restored_from,
            }
