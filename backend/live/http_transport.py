"""The real-socket demo/sandbox transport (Gate B, v1.9).

``HTTPDemoTransport`` completes the Live Trading Demo path: orders
leave the process over REAL HTTP+JSON (stdlib ``urllib`` - zero new
dependencies) and reach a SandboxBrokerServer (or any sandbox broker
implementing the same contract). The adapter's construction guard still
refuses every non-demo endpoint: this transport's endpoint MUST use
the ``demo-http://`` / ``demo-https://`` scheme, so a REAL broker URL
can never be configured in this build.

Error semantics (the Phase E contract, now over the wire):
- a socket timeout raises ``DemoTimeout`` - the order outcome is UNKNOWN
  (the broker MAY have received it; never "not received");
- a closed connection / partial response raises ``DemoTimeout`` too
  (no response = unknown);
- HTTP 404 maps to ``None`` for query/cancel/replace (unknown order);
- any other non-2xx response is a loud ``LiveAdapterError`` with the
  broker's message;
- HTTP 204 No Content maps to ``None`` on submit - the documented
  "accepted broker-side, response lost" case the adapter records as
  Unknown and reconciles.

v1.9 (feature 6): the scheme rules and the wire mapping are CLASS
attributes so the REAL transport (live/real_adapter) can reuse the
whole request/response/error machinery under https://, and subclasses
may contribute authentication headers via ``_extra_headers(body)``.
"""
from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request

from .demo_adapter import DemoTimeout, LiveAdapterError

_ALLOWED_SCHEMES = ("demo-http", "demo-https")
_WIRE_SCHEMES = {"demo-http": "http", "demo-https": "https"}


class HTTPDemoTransport:
    """An HTTP client transport for a demo/sandbox broker.

    v1.9 (feature 6): the scheme rules and the wire mapping are CLASS
    attributes so the REAL transport (live/real_adapter) can reuse
    the whole request/response/error machinery under https://, and
    subclasses may contribute authentication headers via
    ``_extra_headers(body_bytes)``."""

    _ALLOWED_SCHEMES = ("demo-http", "demo-https")
    _WIRE_SCHEMES = {"demo-http": "http", "demo-https": "https"}

    def __init__(self, endpoint, *, timeout=5.0):
        parsed = urllib.parse.urlparse(str(endpoint))
        if parsed.scheme not in self._ALLOWED_SCHEMES \
                or not parsed.hostname:
            raise LiveAdapterError(
                "the HTTP demo transport requires a demo-scoped endpoint "
                "(demo-http://host:port or demo-https://host:port) - "
                f"got {endpoint!r}")
        self.endpoint = str(endpoint)
        self._base = f"{self._WIRE_SCHEMES[parsed.scheme]}://{parsed.netloc}"
        self._timeout = float(timeout)
        self.calls = []                     # interface parity (introspection)

    def _extra_headers(self, body):
        """Subclass hook: extra request headers (auth)."""
        return {}

    # ------------------------------------------------------------------
    def _call(self, method, path, body=None):
        """One HTTP round trip -> (status, parsed body or None)."""
        url = self._base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        headers.update(self._extra_headers(data))
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        self.calls.append((method, path))
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
                if resp.status == 204 or not raw:
                    return resp.status, None
                return resp.status, json.loads(raw.decode("utf-8"))
        except socket.timeout as exc:
            raise DemoTimeout(
                f"sandbox broker timeout after {self._timeout}s") from exc
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            try:
                detail = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeDecodeError):
                detail = {}
            message = detail.get("error") or f"HTTP {exc.code}"
            if exc.code == 404:
                raise _NotFoundError(message) from exc
            raise LiveAdapterError(
                f"broker refused the request: {message}") from exc
        except (http.client.RemoteDisconnected,
                http.client.IncompleteRead,
                ConnectionError) as exc:
            # no response at all -> the outcome is unknown, never "lost"
            raise DemoTimeout(
                "sandbox broker connection closed without a "
                "response") from exc
        except urllib.error.URLError as exc:
            if isinstance(getattr(exc, "reason", None), socket.timeout):
                raise DemoTimeout(
                    f"sandbox broker timeout after {self._timeout}s"
                ) from exc
            raise LiveAdapterError(
                f"sandbox broker unreachable: {exc.reason}") from exc

    # ------------------------------------------------------------------
    # the transport contract (interface parity with InMemoryDemoTransport)
    # ------------------------------------------------------------------
    def submit(self, order):
        status, body = self._call("POST", "/orders", body=order)
        if status == 204:
            return None             # accepted broker-side, response lost
        return body

    def cancel(self, client_order_id):
        path = "/orders/" + urllib.parse.quote(str(client_order_id),
                                               safe="") + "/cancel"
        try:
            status, body = self._call("POST", path)
        except _NotFoundError:
            return None
        return body

    def replace(self, client_order_id, changes):
        path = "/orders/" + urllib.parse.quote(str(client_order_id),
                                               safe="") + "/replace"
        body = {k: v for k, v in (changes or {}).items()
                if k in ("qty", "limit_price")}
        try:
            status, body = self._call("POST", path, body=body)
        except _NotFoundError:
            return None
        return body

    def query_order(self, client_order_id):
        path = "/orders/" + urllib.parse.quote(str(client_order_id),
                                               safe="")
        try:
            status, body = self._call("GET", path)
        except _NotFoundError:
            return None
        return body

    def fill(self, client_order_id, qty, price, commission=0.0):
        """Demo market event over the wire: apply a (partial) fill."""
        path = "/orders/" + urllib.parse.quote(str(client_order_id),
                                               safe="") + "/fill"
        status, body = self._call("POST", path, body={
            "qty": qty, "price": price, "commission": commission})
        return body

    def snapshot(self):
        status, body = self._call("GET", "/snapshot")
        return body or {"orders": {}, "positions": {}, "fills": []}

    # ------------------------------------------------------------------
    # demo/test affordances: fault injection against a SandboxBrokerServer
    # (a no-op against brokers that do not implement the control routes)
    # ------------------------------------------------------------------
    def control_timeout_next_submit(self, delay=1.5):
        """Make the NEXT submit be accepted broker-side but answered
        only after ``delay`` seconds (beyond the client timeout)."""
        return self._call("POST", "/control/timeout_next_submit",
                          body={"delay": float(delay)})

    def control_drop_next_submit_response(self):
        """Make the NEXT submit be accepted broker-side with the
        response deliberately lost (HTTP 204 No Content)."""
        return self._call("POST", "/control/drop_next_submit_response")


class _NotFoundError(LiveAdapterError):
    """Internal marker: HTTP 404 -> the caller maps it to None."""
