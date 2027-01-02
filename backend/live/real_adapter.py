"""The REAL trading adapter (v1.9 Gate E) - Live Trading Real.

This is the layer the whole lab has been building toward - and it
ships with the discipline that earned every earlier gate:

FIVE independent gates, ALL of which must hold before a single real
order can leave this process:

1. CODE GATE - ``paper.adapter.LIVE_TRADING_ALLOWED`` ships False and
   this adapter refuses to even CONSTRUCT over a real endpoint until
   it has been flipped by an approved, reviewed code change (the same
   constant that guards ``register_adapter(..., allow_live=True)``);
2. CONFIG GATE - the optional ``live_real`` block in config/config.json:
   ``enabled`` (default False, unknown keys are loud) AND the exact
   acknowledgement string (``REQUIRED_ACKNOWLEDGEMENT`` - a deliberate
   typed statement, never a default);
3. CREDENTIALS GATE - real credentials come ONLY from the environment
   (``LIVE_BROKER_API_KEY`` / ``LIVE_BROKER_API_SECRET``); they are
   never in the repo, never in a config file, never inside an order
   intent (the intent check is inherited from the demo adapter);
4. RUNTIME ARMING GATE - the adapter starts DISARMED. Arming is an
   explicit runtime action (``arm()`` with operator + reason + the
   exact confirm phrase) and it NEVER survives a restart - restore
   forces DISARMED by construction (the armed flag is runtime-only,
   never persisted; the arming EVENT stays in the audit trail);
5. ENDPOINT GATE - a real ``https://`` broker endpoint. Plain
   ``http://`` is accepted ONLY for a declared local test harness
   (``allow_insecure_http``), loudly reported in state().

Everything else is inherited from the demo adapter's proven
discipline: idempotent submit bound to the content fingerprint
(including the stop contract), Unknown-state recovery (a timeout is
never assumed to be "not received"), cancel/replace, reconciliation,
the kill switch, and the fail-closed durability contract (while the
adapter cannot durably record its state NO new order is sent).

Isolation (v1.8 exec-spec section 7): Real mode is NOT activatable
from the AI Assistant, the MCP server or the Strategy Builder - the
assistant's scope catalogue has no write scopes, NO live_real tool
exists in its closed registry, and the builder deploys to the paper
account only. The acceptance suite pins this end to end.
"""
from __future__ import annotations

import copy
import json
import math
import urllib.parse

try:                            # package-style vs sys.path-style import
    from .demo_adapter import (DemoBrokerAdapter, LiveAdapterError,
                               TERMINAL_STATES, _utcnow)
    from .http_transport import HTTPDemoTransport
except ImportError:             # 'backend' as the sys.path root
    from live.demo_adapter import (DemoBrokerAdapter, LiveAdapterError,  # type: ignore
                                   TERMINAL_STATES, _utcnow)
    from live.http_transport import HTTPDemoTransport  # type: ignore

# Gate 2 (config): the deliberate, typed acknowledgement. It is never
# a default value anywhere - the operator must type it into the
# config file with their own hands.
REQUIRED_ACKNOWLEDGEMENT = ("I ACCEPT REAL-MONEY RISK AND THE LOSS OF "
                            "MY DEPOSIT")

# Gate 4 (runtime): the arming confirmation phrase.
ARM_PHRASE = "ARM REAL TRADING"

# Gate 3 (credentials): the ONLY place real credentials may come from.
ENV_API_KEY = "LIVE_BROKER_API_KEY"
ENV_API_SECRET = "LIVE_BROKER_API_SECRET"


def _is_loopback(endpoint):
    """True when the endpoint's host is a LOOPBACK address (the only
    place a declared plain-http real endpoint may point - v2.0 Gate F,
    review P0-3: ``allow_insecure_http`` is for the LOCAL test harness,
    and that boundary is enforced IN THE CODE, not in a comment).

    Loopback = ``localhost``, any ``127.x.x.x`` IPv4, or ``::1``."""
    try:
        parsed = urllib.parse.urlparse(str(endpoint))
    except ValueError:
        return False
    host = (parsed.hostname or "").strip("[]").lower()
    if host == "localhost" or host == "::1" or host == "0:0:0:0:0:0:0:1":
        return True
    if host.startswith("127."):
        try:
            first = int(host.split(".")[0])
            return first == 127
        except ValueError:
            return False
    return False


def _live_trading_allowed():
    """The CODE GATE read at call time (function-level import: the
    constant is monkeypatchable by the acceptance suite, which
    simulates the approved flip without shipping it)."""
    try:
        from ..paper.adapter import LIVE_TRADING_ALLOWED
    except ImportError:
        from paper.adapter import LIVE_TRADING_ALLOWED  # type: ignore
    return bool(LIVE_TRADING_ALLOWED)


class RealHTTPTransport(HTTPDemoTransport):
    """The real-wire transport: ``https://`` (or a DECLARED plain
    ``http://`` for the local test harness only), authenticated with
    credentials from the environment.

    The whole request/response/error machinery is inherited from the
    demo HTTP transport (real sockets, real JSON, honest timeout and
    lost-response semantics); this subclass widens the accepted
    schemes to the real ones and contributes the auth headers through
    the documented ``_extra_headers`` hook. The credentials ride the
    request headers - they are never logged (the transport records
    methods/paths only) and never travel inside an order payload."""

    _ALLOWED_SCHEMES = ("https", "http")
    _WIRE_SCHEMES = {"https": "https", "http": "http"}

    def __init__(self, endpoint, *, api_key="", api_secret="",
                 timeout=5.0, allow_insecure_http=False):
        parsed = urllib.parse.urlparse(str(endpoint))
        if parsed.scheme == "http" and not allow_insecure_http:
            raise LiveAdapterError(
                "a real broker endpoint must be https:// - plain http "
                "is only accepted for a declared local test harness "
                "(allow_insecure_http)")
        if parsed.scheme == "http" and allow_insecure_http \
                and not _is_loopback(endpoint):
            # v2.0 (Gate F, review P0-3): the declared insecure harness
            # is LOCAL by definition - a plain-http endpoint that points
            # ANYWHERE else would ship the X-Live-Key/X-Live-Secret
            # headers over an unencrypted network hop.
            raise LiveAdapterError(
                "allow_insecure_http is for a LOCAL loopback test "
                "harness only - the plain-http real endpoint must "
                "resolve to localhost / 127.0.0.1 / ::1 (use https:// "
                "for any real broker host)")
        super().__init__(endpoint, timeout=timeout)
        self.allow_insecure_http = bool(allow_insecure_http)
        self.api_key = str(api_key or "")
        self.api_secret = str(api_secret or "")

    def _extra_headers(self, body):
        # the credentials ride the request headers (the names the
        # sandbox broker's capture hook records as the real-transport
        # proof) - they are never logged by the transport itself
        # (methods/paths only) and never travel inside an order
        # payload
        if not self.api_key:
            return {}
        return {"X-Live-Key": self.api_key,
                "X-Live-Secret": self.api_secret}


class RealBrokerAdapter(DemoBrokerAdapter):
    """The REAL broker adapter (Gate E) - the demo adapter's entire
    proven lifecycle plus the multi-gate arming sequence above."""

    def _validate_endpoint(self, endpoint, transport):
        """Gates 1 + 5: this adapter refuses to construct over a real
        endpoint unless the shipped-off constant has been flipped AND
        the endpoint is a real broker endpoint (https, or a declared
        local test harness)."""
        if not endpoint.startswith(("https://", "http://")):
            raise PermissionError(
                "the real adapter requires a real broker endpoint "
                "(https://host:port) - demo-scoped endpoints are not "
                "accepted here (the demo adapter is the demo path)")
        if endpoint.startswith("http://") and \
                not getattr(transport, "allow_insecure_http", False):
            raise PermissionError(
                "a plain-http real endpoint is only accepted for a "
                "declared local test harness (allow_insecure_http) - "
                "a real broker endpoint must be https://")
        if not _live_trading_allowed():
            raise PermissionError(
                "live real trading is not allowed in this build - "
                "paper.adapter.LIVE_TRADING_ALLOWED ships False; "
                "flipping it requires an independent safety review "
                "and the project owner's approval")

    def __init__(self, transport, *, symbols=None, state_path="",
                 account_id="live-real", expect_account_id="",
                 min_account_equity=0.0, risk_gate=None):
        # Gate 1 + 5 run inside _validate_endpoint (via super's
        # __init__): constructing a real adapter is refused outright
        # unless the code gate has been flipped by an approved change.
        super().__init__(transport, symbols=symbols, state_path=state_path,
                         account_id=account_id)
        # v2.0 (Gate F, review P0-1): DURABLE STATE IS NOT OPTIONAL
        # for the real adapter. An empty state_path made the inherited
        # _persist() report success without saving anything - the real
        # layer refuses to even CONSTRUCT in that state, so a
        # `durable: true` answer is never a claim without a place to
        # write to.
        if not self.state_path or not str(self.state_path).strip():
            raise LiveAdapterError(
                "durable_state_path_required: the REAL adapter refuses "
                "to run without a durable state path - live_real."
                "state_path must name a writable file (an adapter that "
                "cannot durably record its state must never send real "
                "orders)")
        # Gate 4: the runtime arming state - DISARMED at startup and
        # NEVER persisted (restore() forces disarmed by construction).
        self.armed = False
        self.arming = {"armed": False, "operator": None, "reason": None,
                       "armed_at": None}
        # v2.0 (Gate F, review P0-2/P0-5): the order risk gate (wired
        # by build_live_real for EVERY config-built adapter) and the
        # account identity/equity expectations verified at arming.
        self.risk_gate = risk_gate
        self.expect_account_id = str(expect_account_id or "")
        self.min_account_equity = float(min_account_equity or 0.0)

    # ------------------------------------------------------------- gate 4
    def _verify_account(self):
        """v2.0 (Gate F, review P0-5): arming requires the BROKER to
        answer with a well-formed account block - an identity check
        (the broker-reported account must match ``expect_account_id``
        when the operator declared one) and an equity sanity check
        (finite, non-negative, and at or above ``min_account_equity``
        when configured). A dead broker, a malformed block, an
        identity mismatch or an underfunded account each refuse the
        arming loudly BEFORE any order can leave this process."""
        try:
            snap = self.transport.snapshot()
        except Exception as exc:  # noqa: BLE001 - refusal, not a crash
            self._audit("account_verification_failed",
                        reason_code="broker_unreachable",
                        error=type(exc).__name__)
            raise LiveAdapterError(
                "account_verification_failed: the broker endpoint did "
                f"not answer a well-formed snapshot ({type(exc).__name__})"
                " - arming requires a reachable, verifiable account") \
                from exc
        account = snap.get("account") if isinstance(snap, dict) else None
        if not isinstance(account, dict):
            self._audit("account_verification_failed",
                        reason_code="malformed_account_block")
            raise LiveAdapterError(
                "account_verification_failed: the broker snapshot "
                "carries no account block - arming requires the account "
                "identity to be verifiable")
        broker_account_id = account.get("account_id")
        if not isinstance(broker_account_id, str) \
                or not broker_account_id.strip():
            self._audit("account_verification_failed",
                        reason_code="malformed_account_block")
            raise LiveAdapterError(
                "account_verification_failed: the broker account block "
                "has no account_id - arming requires the account "
                "identity to be verifiable")
        equity = account.get("equity")
        if equity is not None:
            if isinstance(equity, bool) \
                    or not isinstance(equity, (int, float)) \
                    or not math.isfinite(float(equity)) \
                    or float(equity) < 0:
                self._audit("account_verification_failed",
                            reason_code="malformed_account_block",
                            equity=equity)
                raise LiveAdapterError(
                    "account_verification_failed: the broker-reported "
                    "account equity is not a finite non-negative number")
            if float(equity) < self.min_account_equity:
                self._audit("account_verification_failed",
                            reason_code="account_equity_below_minimum",
                            equity=float(equity),
                            minimum=self.min_account_equity)
                raise LiveAdapterError(
                    "account_verification_failed: the broker-reported "
                    f"account equity {float(equity)} is below the "
                    f"configured minimum {self.min_account_equity}")
        if self.expect_account_id \
                and broker_account_id != self.expect_account_id:
            self._audit("account_verification_failed",
                        reason_code="account_identity_mismatch",
                        expected=self.expect_account_id,
                        broker_account_id=broker_account_id)
            raise LiveAdapterError(
                "account_verification_failed: the broker reports "
                f"account {broker_account_id!r} but live_real is "
                "configured for "
                f"{self.expect_account_id!r} - arming a DIFFERENT "
                "account than the operator declared is refused")
        self._audit("account_verified",
                    broker_account_id=broker_account_id,
                    equity=(float(equity) if equity is not None else None))
        return {"account_id": broker_account_id,
                "equity": (float(equity) if equity is not None else None)}

    def _durability_probe(self):
        """v2.0 (Gate F, review P0-1): arming requires a REAL
        write->read-back round trip through the state path - the
        persisted payload must exist, parse and carry the adapter's
        own schema. ``durable: true`` is a claim about a PLACE that can
        hold state, proved before arming, never assumed."""
        persisted = self._persist()
        if not persisted:
            self._audit("arm_refused_durability_probe",
                        reason_code="persist_failed")
            raise LiveAdapterError(
                "durability_probe_failed: the real adapter cannot write "
                f"its state to {self.state_path!r} - arming requires a "
                "proved-durable state path")
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            self._audit("arm_refused_durability_probe",
                        reason_code="read_back_failed",
                        error=type(exc).__name__)
            raise LiveAdapterError(
                "durability_probe_failed: the state written to "
                f"{self.state_path!r} does not read back as JSON "
                f"({type(exc).__name__}) - arming requires a "
                "proved-durable state path") from exc
        if not isinstance(data, dict) or \
                data.get("schema_version") != 1:
            self._audit("arm_refused_durability_probe",
                        reason_code="read_back_malformed")
            raise LiveAdapterError(
                "durability_probe_failed: the state read back from "
                f"{self.state_path!r} is not a well-formed adapter "
                "state (schema_version != 1) - arming requires a "
                "proved-durable state path")
        self._audit("durability_probe_passed",
                    state_path=self.state_path)
        return True

    def arm(self, operator="unknown", reason="not given", confirm=""):
        """Arm the real adapter. Requires the exact confirmation
        phrase; the broker's ACCOUNT is verified and the state path's
        DURABILITY is proved BEFORE the adapter becomes armed; the
        event is durably audited; the STATE is never persisted (a
        restart disarms)."""
        with self._lock:
            if str(confirm) != ARM_PHRASE:
                self._audit("real_arm_refused", operator=operator,
                            reason_code="wrong_confirm_phrase")
                raise LiveAdapterError(
                    f"not_armed: arming requires the exact "
                    f"confirmation phrase {ARM_PHRASE!r}")
            # v2.0 (Gate F): verify the account, then prove the state
            # path - both BEFORE the armed flag flips.
            account = self._verify_account()
            self._durability_probe()
            self.armed = True
            self.arming = {"armed": True, "operator": str(operator)[:80],
                           "reason": str(reason)[:300],
                           "armed_at": _utcnow(),
                           "verified_account": account}
            self._audit("real_adapter_armed", operator=operator)
            persisted = self._persist()
            return {"armed": True, "persisted": persisted,
                    "persistence_ok": self.persistence_ok,
                    "verified_account": account}

    def disarm(self, operator="unknown", reason="not given"):
        """Disarm - always possible (the safe direction), durably
        audited."""
        with self._lock:
            self.armed = False
            self.arming = {"armed": False, "operator": None, "reason": None,
                           "armed_at": None}
            self._audit("real_adapter_disarmed", operator=operator)
            persisted = self._persist()
            return {"armed": False, "persisted": persisted,
                    "persistence_ok": self.persistence_ok}

    # ------------------------------------------------------------ submit
    def submit_intent(self, intent):
        """Gate 4: an unarmed adapter refuses every new order loudly -
        nothing is recorded as sent and nothing reaches the broker.
        v2.0 (Gate F, review P0-2): when the risk gate is wired (EVERY
        config-built real adapter - see live/settings.build_live_real)
        a new order must ALSO carry an APPROVED real risk decision
        before the inherited submit discipline runs. The decision is
        audited (approved AND refused) and a refusal is loud - the
        client cannot bypass the engine's risk limits by calling the
        REST route, because the gate lives INSIDE the adapter."""
        with self._lock:
            if not self.armed:
                cid = intent.get("client_order_id") \
                    if isinstance(intent, dict) else None
                self._audit("order_refused", client_order_id=cid,
                            reason_code="not_armed")
                raise LiveAdapterError(
                    "not_armed: the real adapter is DISARMED - arming "
                    "is an explicit runtime action (operator + reason "
                    "+ the confirm phrase) and it never survives a "
                    "restart")
            if self.risk_gate is not None:
                decision = self.risk_gate(intent)
                self._audit("real_risk_decision",
                            client_order_id=(
                                intent.get("client_order_id")
                                if isinstance(intent, dict) else None),
                            approved=bool(decision.get("approved")),
                            reason_code=decision.get("reason_code"))
                if not decision.get("approved"):
                    exc = LiveAdapterError(
                        f"risk_refused: {decision.get('reason_code')} - "
                        "the real order was refused by the risk gate "
                        "(the engine's breaker/session/data-quality "
                        "gates and the account's exposure limits apply "
                        "to EVERY real order; the decision is in the "
                        "audit trail)")
                    exc.risk_decision = decision
                    raise exc
            return super().submit_intent(intent)

    # -------------------------------------------------------------- state
    def state(self):
        with self._lock:
            return {
                "mode": "live_real",
                "real": True,
                "demo_only": False,
                "live_trading_allowed": self.live_trading_allowed,
                "armed": self.armed,
                "arming": dict(self.arming),
                "note": ("REAL broker adapter (Gate E) - real orders "
                         "leave this process ONLY while armed; arming "
                         "never survives a restart and NO AI / Builder "
                         "/ MCP surface can activate it"),
                "account_id": self.account_id,
                "endpoint": str(getattr(self.transport, "endpoint", "")),
                "allow_insecure_http": bool(getattr(
                    self.transport, "allow_insecure_http", False)),
                "durable_state_path": self.state_path,
                "risk_gated": self.risk_gate is not None,
                "orders": copy.deepcopy(list(self.orders.values())),
                "open_orders": [o["order_id"] for o in self.orders.values()
                                if o["status"] not in TERMINAL_STATES],
                "kill_switch": dict(self.kill_switch),
                "persistence_ok": self.persistence_ok,
                "persistence_error": self.persistence_error,
                "restored_from": self.restored_from,
                "audit_count": len(self.audit),
            }

    # ----------------------------------------------------------- restore
    @classmethod
    def restore(cls, path, transport, *, symbols=None):
        """Fail-safe restore: the order/audit/kill-switch state
        survives; the ARMING never does. The armed flag is runtime-only
        (never in the persisted payload), so a restarted real adapter
        is DISARMED by construction - this override just makes the
        fact explicit in the audit trail. The code gate applies again
        on restore (super().restore constructs through cls())."""
        adapter = super().restore(path, transport, symbols=symbols)
        with adapter._lock:
            adapter.armed = False
            adapter.arming = {"armed": False, "operator": None,
                              "reason": None, "armed_at": None}
            adapter._audit("real_disarmed_on_restore")
            adapter._persist()
        return adapter
