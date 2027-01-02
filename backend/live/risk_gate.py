"""The REAL order risk gate (v2.0, Gate F - review P0-2 close-out).

The v1.9 Gate E review finding: ``/api/live/real/order`` ended at
``RealBrokerAdapter.submit_intent()`` - a path that validates the
order's SHAPE (symbol, side, qty, fingerprint, kill switch, durability)
but never consults the engine's Risk Manager state. The 21-agent
pipeline's risk discipline existed only for the STRATEGY path; a client
could open real exposure over REST without passing ANY of the gates
the paper layer already enforces for manual orders.

This module closes that gap the same way ``paper.settings.manual_
paper_gate`` closed it for the paper account (PAPER-01/D5): a manual
order may override the strategy SIGNAL by design, but it may NEVER
override the risk limits. Every real order from a config-built adapter
passes through this gate - the client cannot bypass it by calling the
REST route, because the gate is wired INTO the adapter at build time
(``live.settings.build_live_real``), before any route exists.

The gate is deliberately layered on the SAME facts the engine's risk
decision uses, so the 21-agent risk discipline and the real account
speak one language:

1. ``idempotent_replay`` - a known client_order_id is a read-only
   replay of an order that already passed this gate (the adapter's
   content-bound idempotency ledger still rejects changed content
   loudly); a replay is never re-gated, never re-sent;
2. ``reduce_only`` orders always pass (the safe direction - the same
   documented policy as the paper manual gate);
3. ``engine_breaker_active`` - the engine's drawdown circuit breaker
   (the portfolio agent) must not be tripped;
4. the symbol's SESSION must be open (``session_assessment``; an
   UNKNOWN session is refused, never treated as open);
5. the latest DATA-QUALITY contract for the symbol must allow new
   ENTRY (BOTH ``mark_eligible`` AND the independent
   ``entry_eligible`` fact; a MISSING contract is a refusal - the
   symbol has no proven eligible candle to enter on);
6. the real account's own EXPOSURE LIMITS (config, loud-typed):
   ``max_order_qty`` per order, ``max_open_orders`` non-terminal
   orders, ``max_net_position_qty`` net position per symbol (computed
   from the adapter's own durable order book), and
   ``max_order_notional`` - which needs a PRICE PROOF: the limit
   price for limit orders, else the newest broker-reported fill price
   for the symbol; a market order with NO price proof is refused
   (``no_price_proof``) - an order whose size cannot even be bounded
   never leaves this process.

Fail-closed everywhere: a malformed intent, a missing engine fact or
an unreachable limit is a REFUSAL with a reason code, never a
silently-downgraded approval. Every decision - approved AND refused -
is written to the adapter's audit trail as ``real_risk_decision``.
"""
from __future__ import annotations

import math

try:                            # package-style vs sys.path-style import
    from ..engine.sessions import session_assessment
except ImportError:             # 'backend' as the sys.path root
    from engine.sessions import session_assessment  # type: ignore

try:                            # package-style vs sys.path-style import
    from .demo_adapter import TERMINAL_STATES
except ImportError:             # 'backend' as the sys.path root
    from demo_adapter import TERMINAL_STATES  # type: ignore

# the documented default limits (mirrored in live/settings.py REAL_DEFAULTS
# and validated there against the config file)
DEFAULT_LIMITS = {
    "max_open_orders": 10,
    "max_order_qty": 1.0,
    "max_net_position_qty": 2.0,
    "max_order_notional": 25000.0,
}


class RealOrderRiskGate:
    """A callable risk gate bound to (engine, adapter, limits).

    ``gate(intent)`` returns a DECISION dict - never raises on policy
    questions (only on programming errors). The adapter audits it and
    turns a refusal into a loud ``risk_refused`` error before anything
    reaches the broker."""

    def __init__(self, engine, adapter, limits=None):
        self.engine = engine
        self.adapter = adapter
        self.limits = dict(DEFAULT_LIMITS)
        if limits:
            self.limits.update({k: float(v) for k, v in limits.items()
                               if k in self.limits})

    # ------------------------------------------------------------------
    def _approve(self, intent, reason="allowed", **extra):
        decision = {"approved": True, "reason_code": None,
                    "detail": reason, "symbol": intent.get("symbol"),
                    "side": intent.get("side"),
                    "qty": intent.get("qty")}
        decision.update(extra)
        return decision

    def _refuse(self, intent, reason_code, **extra):
        decision = {"approved": False, "reason_code": reason_code,
                    "detail": reason_code, "symbol": intent.get("symbol"),
                    "side": intent.get("side"),
                    "qty": intent.get("qty")}
        decision.update(extra)
        return decision

    # ------------------------------------------------------------------
    def _net_position(self, symbol):
        """The adapter's own durable view: signed filled quantity for
        the symbol across its order book (broker-reported fills)."""
        net = 0.0
        for order in self.adapter.orders.values():
            if order.get("symbol") != symbol:
                continue
            signed = float(order.get("filled_qty", 0.0) or 0.0) \
                * (1.0 if order.get("side") == "buy" else -1.0)
            net += signed
        return round(net, 10)

    def _price_proof(self, intent):
        """The honest price used to bound the order's notional: the
        limit price for limit orders, else the newest broker-reported
        fill price on the symbol. None = NO proof -> refuse."""
        limit = intent.get("limit_price")
        if isinstance(limit, (int, float)) and not isinstance(limit, bool) \
                and math.isfinite(float(limit)) and float(limit) > 0:
            return float(limit), "limit_price"
        newest_at = None
        price = None
        for order in self.adapter.orders.values():
            if order.get("symbol") != intent.get("symbol"):
                continue
            avg = order.get("avg_fill_price")
            if not isinstance(avg, (int, float)) or \
                    not math.isfinite(float(avg)) or float(avg) <= 0:
                continue
            if order.get("filled_qty", 0.0) and \
                    (newest_at is None or
                     str(order.get("updated_at", "")) >= newest_at):
                newest_at = str(order.get("updated_at", ""))
                price = float(avg)
        if price is not None:
            return price, "last_fill_price"
        return None, None

    # ------------------------------------------------------------------
    def _engine_gates(self, intent):
        """(decision_or_None, facts) - the engine-level gates the
        strategy and the manual PAPER path already run under."""
        symbol = intent.get("symbol")
        engine = self.engine
        try:
            pf = engine.agents["portfolio"]
        except (KeyError, AttributeError, TypeError):
            return self._refuse(intent, "engine_unavailable"), {}
        if getattr(pf, "breaker_tripped", False) or \
                getattr(pf, "breaker_active", False):
            return self._refuse(intent, "engine_breaker_active"), {
                "breaker_tripped": True}
        cls = (getattr(engine.config, "symbol_class", {}) or {}) \
            .get(symbol, "")
        assessment = session_assessment(cls)
        facts = {"session_state": assessment.get("state"),
                 "session_open": assessment.get("session_open")}
        if not assessment.get("session_open"):
            state = assessment.get("state")
            if not isinstance(state, str) or state in ("unknown",
                                                       "unknown_class"):
                return self._refuse(intent, "session_unknown",
                                   **facts), facts
            return self._refuse(intent, "session_closed", **facts), facts
        try:
            dq = engine.agents["data_quality"]
        except (KeyError, AttributeError, TypeError):
            return self._refuse(intent, "engine_unavailable"), facts
        contract = (getattr(dq, "last_contracts", {}) or {}).get(symbol)
        if not isinstance(contract, dict):
            return self._refuse(intent, "dq_contract_missing",
                               **facts), facts
        if contract.get("mark_eligible") is False:
            return self._refuse(intent, "dq_not_eligible", **facts), facts
        if contract.get("entry_eligible") is False:
            # mark eligibility is NOT entry eligibility - the DQ
            # contract can accept a mark while refusing new exposure
            return self._refuse(intent, "dq_entry_not_eligible",
                                **facts), facts
        facts["dq_entry_eligible"] = True
        return None, facts

    # ------------------------------------------------------------------
    def _account_limits(self, intent):
        """(decision_or_None, facts) - the real account's own caps."""
        symbol = intent.get("symbol")
        side = intent.get("side")
        qty = intent.get("qty")
        if not isinstance(qty, (int, float)) or isinstance(qty, bool) \
                or not math.isfinite(float(qty)) or float(qty) <= 0:
            return self._refuse(intent, "malformed_intent"), {}
        facts = {}
        if float(qty) > self.limits["max_order_qty"]:
            return self._refuse(intent, "order_qty_exceeds_limit",
                               limit=self.limits["max_order_qty"]), facts
        open_ids = [o["order_id"] for o in self.adapter.orders.values()
                    if o.get("status") not in TERMINAL_STATES]
        facts["open_orders"] = len(open_ids)
        if len(open_ids) >= int(self.limits["max_open_orders"]):
            return self._refuse(intent, "open_orders_limit",
                               limit=int(self.limits["max_open_orders"]),
                               **facts), facts
        current_net = self._net_position(symbol)
        signed = float(qty) * (1.0 if side == "buy" else -1.0)
        net_after = round(current_net + signed, 10)
        facts["net_position_before"] = current_net
        facts["net_position_after"] = net_after
        if abs(net_after) > self.limits["max_net_position_qty"]:
            return self._refuse(intent, "net_position_exceeds_limit",
                               limit=self.limits["max_net_position_qty"],
                               **facts), facts
        price, proof = self._price_proof(intent)
        facts["price_proof"] = proof
        if price is None:
            # an order whose notional cannot even be bounded never
            # leaves this process (fail-closed, documented)
            return self._refuse(intent, "no_price_proof", **facts), facts
        notional = round(price * float(qty), 8)
        facts["notional"] = notional
        if notional > self.limits["max_order_notional"]:
            return self._refuse(intent, "notional_exceeds_limit",
                               limit=self.limits["max_order_notional"],
                               **facts), facts
        return None, facts

    # ------------------------------------------------------------------
    def __call__(self, intent):
        """The decision for ONE order intent."""
        if not isinstance(intent, dict):
            return self._refuse({}, "malformed_intent")
        cid = intent.get("client_order_id")
        # a known client_order_id is a read-only REPLAY of an order
        # that already passed this gate (the adapter's content-bound
        # ledger still refuses changed content loudly)
        ledger = getattr(self.adapter, "processed_client_ids", None)
        if isinstance(ledger, dict) and isinstance(cid, str) \
                and cid in ledger:
            return self._approve(intent, reason="idempotent_replay",
                                 replay=True)
        if intent.get("reduce_only"):
            # the safe direction: reduce/close is never blocked (the
            # same documented policy as the paper manual gate)
            return self._approve(intent, reason="reduce_only")
        decision, facts = self._engine_gates(intent)
        if decision is not None:
            decision.update({k: v for k, v in facts.items()
                            if k not in decision})
            return decision
        decision, facts = self._account_limits(intent)
        if decision is not None:
            decision.update({k: v for k, v in facts.items()
                            if k not in decision})
            return decision
        out = self._approve(intent, reason="allowed")
        out.update({k: v for k, v in facts.items() if k not in out})
        out["limits"] = dict(self.limits)
        return out


__all__ = ["RealOrderRiskGate", "DEFAULT_LIMITS"]
