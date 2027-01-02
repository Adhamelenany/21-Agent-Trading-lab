"""A REAL HTTP sandbox broker for the Live Trading Demo (Gate B, v1.9).

The prior build shipped only an in-process ``demo://in-memory``
transport - the demo execution path never crossed a network boundary.
This module completes Gate B with REAL sockets, REAL HTTP and REAL
JSON - while staying inside the sandbox: the server is a stdlib
``ThreadingHTTPServer`` (zero new dependencies) that implements the
SAME broker contract the in-memory transport models in-process:

    GET  /health                          -> {"ok": true, ...}
    POST /orders                          -> submit (idempotent by
                                             client_order_id; the stop
                                             contract travels in the
                                             payload)
    GET  /orders/{cid}                    -> query one order
    POST /orders/{cid}/cancel             -> cancel a working order
    POST /orders/{cid}/replace            -> replace qty / limit_price
    POST /orders/{cid}/fill               -> demo market event
                                             {qty, price, commission}
    POST /prices                         -> the price tick: evaluate
                                             protective stops against
                                             {symbol: price} (Gate F)
    GET  /snapshot                        -> {account, orders,
                                             positions, fills}
    POST /control/timeout_next_submit     -> accept the NEXT order,
                                             then delay past the
                                             client's timeout (the
                                             honest "broker received
                                             it, response lost" case)
    POST /control/drop_next_submit_response
                                          -> accept the NEXT order,
                                             answer 204 No Content

Usage (demo/tests):
    server = SandboxBrokerServer(host="127.0.0.1", port=0)   # ephemeral
    server.start()
    try:
        transport = HTTPDemoTransport(server.endpoint_url("demo-http"))
        adapter = DemoBrokerAdapter(transport, symbols=["BTC/USD"], ...)
    finally:
        server.stop()

Security: bind to loopback by default; the endpoint scheme the
adapter accepts remains demo-scoped (``demo-http://`` /
``demo-https://``) - a REAL broker endpoint can never be configured.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .demo_adapter import InMemoryDemoTransport, LiveAdapterError


class _BrokerHandler(BaseHTTPRequestHandler):
    """One request -> one JSON response. No logging noise."""

    server_version = "SandboxBroker/1.0"

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):        # silence the default chatter
        pass

    def _send_json(self, code, payload):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise LiveAdapterError("a JSON request body is required")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise LiveAdapterError(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise LiveAdapterError("the JSON body must be an object")
        return data

    # ------------------------------------------------------------- routing
    def do_GET(self):
        try:
            self._route("GET")
        except LiveAdapterError as exc:
            self._send_json(400, {"error": str(exc)})

    def do_POST(self):
        try:
            self._route("POST")
        except LiveAdapterError as exc:
            self._send_json(400, {"error": str(exc)})

    def _route(self, method):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        engine = self.server.engine

        if method == "GET" and url.path == "/health":
            return self._send_json(200, {
                "ok": True, "service": "sandbox-broker",
                "orders": len(engine.orders), "fills": len(engine.fills)})

        if method == "GET" and url.path == "/snapshot":
            return self._send_json(200, engine.snapshot())

        if method == "POST" and url.path == "/prices":
            # v2.0 (Gate F, review P0-4): the broker-side price tick
            # - the stop-monitoring cycle. Each tick evaluates every
            # protected position against the observed price and
            # executes the triggered protective stops (the same
            # conservative semantics the paper layer uses).
            body = self._read_json()
            try:
                triggered = engine.evaluate_stops(body)
            except LiveAdapterError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(200, {
                "ok": True,
                "evaluated": sorted(body.keys()),
                "triggered": triggered})

        if method == "POST" and url.path == "/orders":
            order = self._read_json()
            # capture the request headers (the real-transport tests
            # prove the HMAC auth headers actually travel the wire)
            self.server.last_headers = {
                k: v for k, v in self.headers.items()
                if k.lower().startswith(("x-live-", "content-type",
                                         "authorization"))}
            if self.server.drop_next_submit_response:
                self.server.drop_next_submit_response = False
                engine.submit(order)          # accepted broker-side
                self.send_response(204)       # response lost on purpose
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.server.timeout_next_submit_delay is not None:
                delay = self.server.timeout_next_submit_delay
                self.server.timeout_next_submit_delay = None
                engine.submit(order)          # accepted broker-side ...
                time.sleep(delay)             # ... response beyond timeout
                return self._send_json(200, engine.submit(order))
            return self._send_json(200, engine.submit(order))

        if method == "POST" and parts[:1] == ["control"]:
            return self._route_control(parts[1:])

        if len(parts) >= 2 and parts[0] == "orders":
            cid = parts[1]
            if method == "GET" and len(parts) == 2:
                order = engine.query_order(cid)
                if order is None:
                    return self._send_json(404, {"error": "unknown order"})
                return self._send_json(200, order)
            if method == "POST" and len(parts) == 3 \
                    and parts[2] == "cancel":
                order = engine.cancel(cid)
                if order is None:
                    return self._send_json(404, {"error": "unknown order"})
                return self._send_json(200, order)
            if method == "POST" and len(parts) == 3 \
                    and parts[2] == "replace":
                changes = self._read_json()
                try:
                    order = engine.replace(cid, changes)
                except LiveAdapterError as exc:
                    return self._send_json(400, {"error": str(exc)})
                if order is None:
                    return self._send_json(404, {"error": "unknown order"})
                return self._send_json(200, order)
            if method == "POST" and len(parts) == 3 \
                    and parts[2] == "fill":
                body = self._read_json()
                try:
                    order = engine.fill(cid, body.get("qty"),
                                       body.get("price"),
                                       body.get("commission", 0.0))
                except LiveAdapterError as exc:
                    return self._send_json(400, {"error": str(exc)})
                if order is None:
                    return self._send_json(404, {"error": "unknown order"})
                return self._send_json(200, order)

        return self._send_json(404, {"error": "unknown route"})

    def _route_control(self, rest):
        if rest == ["timeout_next_submit"]:
            body = self._read_json()
            self.server.timeout_next_submit_delay = \
                float(body.get("delay", 1.5))
            return self._send_json(200, {"ok": True})
        if rest == ["drop_next_submit_response"]:
            self.server.drop_next_submit_response = True
            return self._send_json(200, {"ok": True})
        return self._send_json(404, {"error": "unknown control route"})


class SandboxBrokerServer:
    """A loopback HTTP broker speaking the demo contract.

    v2.0 (Gate F): the sandbox carries a broker-side ACCOUNT block
    (``account_id`` / ``equity`` - a simulated demo balance) that the
    real adapter VERIFIES at arming, and a ``POST /prices`` route -
    the price-monitoring stop lifecycle."""

    def __init__(self, host="127.0.0.1", port=0, *,
                 account_id="sandbox-account", equity=100000.0):
        self._engine = InMemoryDemoTransport(account_id=account_id,
                                             equity=equity)
        self._httpd = ThreadingHTTPServer((host, port), _BrokerHandler)
        self._httpd.daemon_threads = True
        self._httpd.engine = self._engine
        self._httpd.timeout_next_submit_delay = None
        self._httpd.drop_next_submit_response = False
        self._httpd.last_headers = {}       # the real-transport proof
        self._thread = None

    # ------------------------------------------------------------ lifecycle
    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5.0)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # ------------------------------------------------------------ accessors
    @property
    def engine(self):
        """The in-process broker engine behind the HTTP surface (for
        direct inspection in tests / demo tooling)."""
        return self._engine

    def endpoint_url(self, scheme="demo-http"):
        """The endpoint URL for a transport.

        Demo-scoped schemes (demo-http / demo-https) for the demo
        adapter; plain http/https are accepted for the LOCAL test
        harnesses (the real adapter's own gate - LIVE_TRADING_ALLOWED
        + acknowledgement + arming - is what guards real trading)."""
        if scheme not in ("demo-http", "demo-https", "http", "https"):
            raise LiveAdapterError(
                "endpoint_url scheme must be demo-http, demo-https, "
                "http (local test harness) or https")
        host, port = self._httpd.server_address[:2]
        return f"{scheme}://{host}:{port}"
