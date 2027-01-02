"""REST API: engine state, manual cycles, data-source switch, backtest,
research, health, safe mode and the isolated paper-trading layer.

v1.1-v1.5.2 history: see git log (API key middleware, background
backtest/research threads, research mode contract, derived health,
CORS restriction, safe-mode clear). The v1.5.x behaviours are preserved.

v1.6 (Developer 3, spec P0-2 / P1-1 / P1-2):

- UNIFIED ERROR ENVELOPE: every error response carries BOTH the legacy
  ``detail`` (backward compatibility) and a structured
  ``error: {"code", "reason", "message"}`` block the frontend can render
  safely - machine-readable code, specific reason, user-safe message
  (never stack traces, paths or secrets).
- STRICT INPUT VALIDATION: out-of-range values are REJECTED with 400
  and the allowed range instead of silently clamped (cycles 1..500,
  backtest bars 100..5000); unknown sources / research modes keep the
  400-with-description contract.
- RUN IDENTITY: every backtest/research run gets a run_id, state
  (running / completed / failed / busy), start/finish timestamps and
  the run's config identity (semantics version, execution mode, source,
  bars) so the dashboard can never present an old result as the result
  of the current run. Engine files are untouched - the tracker wraps
  the engine's own job API.
- PAPER TRADING (spec P1-1): the isolated PaperBroker is exposed at
  /api/paper/* - state, order (idempotent by client_order_id), kill
  switch, reconciliation and the exportable audit log. It is VIRTUAL
  ONLY: no broker transport exists or can be registered in this build.
- NETWORK EXPOSURE GUARD (spec P1-2): create_app refuses to start when
  the configured API host is non-loopback and no api_key is set - the
  old default allowed unauthenticated remote control.
"""
import hmac
import time
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    from ..engine import research as research_mod
    from ..engine.config import SEMANTICS_VERSION
    from ..paper import PaperOrderError
    from ..paper import settings as paper_settings
    from ..live import LiveAdapterError
    from ..live import settings as live_settings
    from ..strategy import (StrategyValidationError, compile_strategy,
                            run_strategy_research, strategy_paper_cycle,
                            validate_strategy)
    from ..assistant import ToolError as AssistantToolError
    from ..assistant import settings as assistant_settings
except ImportError:  # 'backend' as the sys.path root
    from engine import research as research_mod
    from engine.config import SEMANTICS_VERSION
    from paper import PaperOrderError
    from paper import settings as paper_settings
    from live import LiveAdapterError
    from live import settings as live_settings
    from strategy import (StrategyValidationError,  # type: ignore
                          compile_strategy, run_strategy_research,
                          strategy_paper_cycle, validate_strategy)
    from assistant import ToolError as AssistantToolError  # type: ignore
    from assistant import settings as assistant_settings


class SourceBody(BaseModel):
    source: str


class SafeModeBody(BaseModel):
    operator: str = "unknown"
    reason: str = "not given"


class BacktestBody(BaseModel):
    bars: int = 500
    modes: Optional[List[str]] = None


class PaperOrderBody(BaseModel):
    symbol: str
    side: str
    qty: float
    reduce_only: bool = False
    client_order_id: Optional[str] = None
    # P0-05: the manual API path can NOT declare an origin. The server
    # fixes origin='manual' itself (a client-sent 'origin' field is
    # ignored by this model and never reaches the broker) -
    # 'strategy' provenance exists ONLY inside the trusted bridge.


class KillSwitchBody(BaseModel):
    operator: str = "unknown"
    reason: str = "not given"


# v1.9 (Gate B): the live-demo order body. The stop contract
# (stop_dist / stop_basis) travels explicitly - the SAME validation
# and fingerprint binding the PaperBroker applies.
class LiveDemoOrderBody(BaseModel):
    client_order_id: str
    symbol: str
    side: str
    qty: float
    order_type: str = "market"
    limit_price: Optional[float] = None
    stop_dist: Optional[float] = None
    stop_basis: Optional[str] = None


class LiveDemoReplaceBody(BaseModel):
    order_id: str
    qty: Optional[float] = None
    limit_price: Optional[float] = None


class LiveDemoCancelBody(BaseModel):
    order_id: str


# v1.9 (Gate E): the real-adapter arming body - the operator, the
# reason and the exact confirmation phrase (never a default).
class LiveRealArmBody(BaseModel):
    operator: str = "unknown"
    reason: str = "not given"
    confirm: str = ""


# v1.5 (spec 5.8): explicit mode contract - each research mode runs ONLY
# the experiment its name states; the full suite is the explicit
# "research_suite" mode. Unknown modes get 400 with the descriptions.
VALID_MODES = {"replay", "out_of_sample", "walk_forward", "monte_carlo",
               "ablation", "cost_stress", "regime_breakdown",
               "asset_attribution", "signal_independence", "data_audit",
               "research_suite"}

CYCLES_MIN, CYCLES_MAX = 1, 500
BARS_MIN, BARS_MAX = 100, 5000


def api_error(status: int, code: str, reason: str, message: str,
              legacy_detail=None, extra=None):
    """The unified error contract (spec P0-2). ``legacy_detail`` keeps
    the old ``detail`` field (e.g. the research mode descriptions) so
    existing consumers keep working. ``extra`` merges additional
    structured facts into the error block (e.g. the real order risk
    decision - v2.0 Gate F)."""
    detail = legacy_detail if legacy_detail is not None else message
    error = {"code": code, "reason": reason, "message": message}
    if extra:
        error.update(extra)
    return JSONResponse(
        status_code=status,
        content={"detail": detail,
                 "error": error})


def validate_network_exposure(config):
    """Spec P1-2: a non-loopback API host without authentication is a
    refused startup, not a warning. Returns the reason when binding is
    allowed (loopback = trusted local process by default)."""
    host = str(getattr(config, "api_host", "127.0.0.1"))
    key = getattr(config, "api_key", None)
    if host not in ("127.0.0.1", "localhost", "::1"):
        if not key:
            return (f"refusing to expose the API on {host} without "
                    "authentication: set a strong 'api_key' in "
                    "config/config.json (spec 5.7/P1-2). Local binding "
                    "127.0.0.1 needs no key.")
    return None


class RunTracker:
    """Run identity for background jobs (spec P0-2). Wraps the engine's
    start_* / *_status pair WITHOUT touching engine files: assigns a
    run_id, records start/finish timestamps and the run's config
    identity, and derives an explicit state machine
    running -> completed / failed (or 'busy' when a second start was
    refused)."""

    def __init__(self):
        self._runs = {}

    @staticmethod
    def _now_iso():
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def begin(self, kind, started: bool, **identity):
        run = {"run_id": None if not started else
               f"{kind}-{identity.get('bars', '')}-{int(time.time())}",
               "kind": kind, "state": "running" if started else "busy",
               "started_at": self._now_iso(),
               "finished_at": None,
               "config_identity": identity}
        if started:
            self._runs[kind] = run
        return run

    def attach(self, kind, status_getter):
        """Merge the engine's live job status with the tracked run."""
        live = status_getter()
        run = self._runs.get(kind)
        out = dict(live)
        if run:
            if not live.get("running"):
                if run["state"] == "running":
                    run["state"] = "failed" if live.get("error") \
                        else "completed"
                    run["finished_at"] = self._now_iso()
            out["run"] = dict(run)
            out["state"] = run["state"]
        return out


def create_app(engine):
    exposure_problem = validate_network_exposure(engine.config)
    if exposure_problem:
        raise RuntimeError(exposure_problem)

    app = FastAPI(title="Quantitative Engine", version="1.6.0")
    # v1.5 (spec 5.7): CORS restricted to the configured dashboard origins -
    # the wildcard allowed any website to call the local engine.
    origins = list(getattr(engine.config, "cors_origins", None)
                   or ["http://localhost:3000"])
    app.add_middleware(
        CORSMiddleware, allow_origins=origins,
        allow_methods=["GET", "POST"], allow_headers=["X-API-Key",
                                                      "Content-Type"])

    # the isolated paper layer (spec P1-1). None when disabled in config.
    paper = paper_settings.build_paper_broker(engine)
    # v1.9 (Gate B): the LIVE DEMO execution path - a demo-scoped
    # adapter (in-memory OR a real-HTTP sandbox broker) wired through
    # the same honest durability contract as the paper account.
    # None (the default) when the operator has not enabled it; REAL
    # trading stays gated off (LIVE_TRADING_ALLOWED=False, D7).
    try:
        live_demo = live_settings.build_live_demo(engine)
    except (ValueError, PermissionError) as exc:
        raise RuntimeError(f"live_demo config refused: {exc}") from exc
    # v1.9 (Gate E): the LIVE REAL execution path - OFF by default and
    # gated by a five-gate arming sequence (code constant + config
    # acknowledgement + environment credentials + a real https://
    # endpoint + the runtime arming action that never survives a
    # restart). None when disabled; a partially-armed config is a loud
    # startup failure, never a silent downgrade.
    try:
        live_real = live_settings.build_live_real(engine)
    except (ValueError, PermissionError) as exc:
        raise RuntimeError(f"live_real config refused: {exc}") from exc
    # v1.9 (feature 4): the AI Assistant - a deterministic, read-only
    # front-end over the closed tool registry (the SAME registry the
    # MCP server exposes). None when disabled in config; every
    # operation is written to the assistant operation log.
    try:
        assistant = assistant_settings.build_assistant(
            engine, paper, live_demo)
    except ValueError as exc:
        raise RuntimeError(f"assistant config refused: {exc}") from exc
    runs = RunTracker()

    # unified error envelope: HTTPException -> detail + error block
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return api_error(exc.status_code,
                         code=f"http_{exc.status_code}",
                         reason="request_refused",
                         message=str(exc.detail)
                         if not isinstance(exc.detail, dict) else
                         "request refused - see detail",
                         legacy_detail=exc.detail)

    def _key_ok(request):
        key = getattr(engine.config, "api_key", None)
        if not key:
            return True
        supplied = request.headers.get("X-API-Key")
        if not supplied:
            return False
        return hmac.compare_digest(str(supplied), str(key))

    @app.middleware("http")
    async def require_api_key(request: Request, call_next):
        # SEC-01: when API authentication is enabled, EVERY /api/*
        # endpoint is protected - GET reads of the engine snapshot,
        # paper account/audit, research/backtest status included. The
        # ONLY public endpoint is the minimal GET /api/health (status +
        # reason codes + entry flag); its full detail requires the key.
        # Secrets are never logged.
        key = getattr(engine.config, "api_key", None)
        path = request.url.path
        public_health = (request.method in ("GET", "HEAD")
                         and path == "/api/health")
        if key and path.startswith("/api/") and not public_health:
            if not _key_ok(request):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "invalid or missing X-API-Key",
                             "error": {"code": "unauthorized",
                                       "reason": "invalid_or_missing_api_key",
                                       "message": "invalid or missing "
                                                  "X-API-Key header"}})
        return await call_next(request)

    def _identity():
        return {"semantics_version": SEMANTICS_VERSION,
                "execution_mode": getattr(engine.config, "execution_mode",
                                          "simulator"),
                "source": getattr(engine.config, "source", "-"),
                "cycle": engine.cycle}

    # ------------------------------------------------------------------
    # engine state / control
    # ------------------------------------------------------------------
    @app.get("/api/state")
    def state():
        return engine.snapshot()

    @app.post("/api/cycles/{n}")
    def cycles(n: int):
        # strict bounds (spec P0-2): invalid input is rejected with the
        # allowed range, never silently clamped
        if not CYCLES_MIN <= n <= CYCLES_MAX:
            return api_error(
                400, "invalid_value", "cycles_out_of_range",
                f"cycles must be between {CYCLES_MIN} and {CYCLES_MAX}")
        for _ in range(n):
            engine.run_cycle()
        return {"ok": True, "cycle": engine.cycle}

    @app.post("/api/config")
    def set_source(body: SourceBody):
        if body.source not in ("simulator", "real"):
            raise HTTPException(
                status_code=400,
                detail={"error": f"unknown source {body.source!r}",
                        "allowed": ["simulator", "real"]})
        if body.source != engine.config.source:
            open_pos = engine.agents["portfolio"].positions
            if open_pos:
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot switch source with {len(open_pos)} open "
                           "position(s) - close them first (mixing simulated "
                           "fills with real prices corrupts the portfolio)")
            # v1.6-closure C9: the PAPER account is a separate book - a
            # source switch under open paper exposure (positions or
            # pending orders) would mix two price sources inside one
            # account. Refused until the paper account is flat.
            if paper is not None:
                paper_pos = {s: p for s, p in paper.positions.items()
                             if abs(p.get("qty", 0.0)) > 1e-12}
                paper_open = [o for o in paper.orders.values()
                              if o.get("status") == "queued"]
                if paper_pos or paper_open:
                    raise HTTPException(
                        status_code=409,
                        detail=("cannot switch source with an open PAPER "
                                f"account ({len(paper_pos)} position(s), "
                                f"{len(paper_open)} pending order(s)) - "
                                "close/settle the paper account first or "
                                "re-initialise it deliberately (C9: one "
                                "price source per paper account)"))
        engine.config.source = body.source
        return {"ok": True, "source": engine.config.source}

    @app.post("/api/backtest")
    def backtest(body: BacktestBody = None):
        payload = body or BacktestBody()
        if not BARS_MIN <= int(payload.bars) <= BARS_MAX:
            return api_error(
                400, "invalid_value", "bars_out_of_range",
                f"bars must be between {BARS_MIN} and {BARS_MAX}")
        bars = int(payload.bars)
        modes = payload.modes or getattr(engine.config, "backtest_modes",
                                          None)
        if modes:
            bad = [m for m in modes if m not in VALID_MODES]
            if bad:
                raise HTTPException(
                    status_code=400,
                    detail={"error": f"unknown modes {bad}",
                            "known_modes": research_mod.MODE_DESCRIPTIONS})
        started = engine.start_backtest(bars=bars)
        non_replay = [m for m in (modes or []) if m != "replay"]
        research_started = None
        if non_replay:
            research_started = engine.start_research(bars=bars,
                                                     modes=non_replay)
        run = runs.begin("backtest", started, bars=bars,
                         modes=modes or ["replay"], **_identity())
        return {"ok": started, "running": started,
                "state": run["state"], "run_id": run["run_id"],
                "modes": modes or ["replay"],
                "will_run": {m: research_mod.MODE_DESCRIPTIONS[m]
                             for m in non_replay},
                "research_started": research_started,
                "detail": None if started
                else "a backtest is already running"}

    @app.get("/api/backtest/status")
    def backtest_status():
        out = runs.attach("backtest", engine.backtest_status)
        if out.get("result") is not None:
            out["result"] = {"sample_bars": out["run"]["config_identity"]
                              .get("bars") if out.get("run") else None,
                              "semantics_version": SEMANTICS_VERSION,
                              "engine_result": out["result"]}
        return out

    @app.post("/api/research")
    @app.post("/api/research/{mode}")
    def research(mode: str = "research_suite"):
        if mode not in research_mod.MODE_DESCRIPTIONS:
            raise HTTPException(
                status_code=400,
                detail={"error": f"unknown research mode '{mode}'",
                        "known_modes": research_mod.MODE_DESCRIPTIONS})
        started = engine.start_research(modes=[mode])
        run = runs.begin("research", started, modes=[mode],
                         **_identity())
        return {"ok": started, "running": started,
                "state": run["state"], "run_id": run["run_id"],
                "mode": mode,
                "will_run": research_mod.MODE_DESCRIPTIONS[mode],
                "detail": None if started
                else "research is already running"}

    @app.get("/api/research/status")
    def research_status():
        return runs.attach("research", engine.research_status)

    @app.get("/api/health")
    def health(request: Request):
        # v1.5 (spec 5.6): DERIVED status - healthy / degraded / critical
        # with reason codes. SEC-01: unauthenticated callers receive the
        # MINIMAL public health (status, reason codes, entry flag) when
        # auth is enabled; authenticated callers (or local no-key mode)
        # receive the full engine health details.
        full = engine.health_status()
        key = getattr(engine.config, "api_key", None)
        if key and not _key_ok(request):
            return {"status": full.get("status"),
                    "reason_codes": list(full.get("reason_codes") or []),
                    "entries_allowed": bool(full.get("entries_allowed")),
                    "semantics_version": SEMANTICS_VERSION,
                    "public": True}
        return full

    @app.post("/api/safe_mode/clear")
    def clear_safe_mode(body: SafeModeBody):
        """v1.5.1 (spec P0-06): the ONLY documented way to resume trading
        after a failed state restore - an explicit, logged operator
        action. 409 when the engine is not in safe mode."""
        if engine.state_restored_ok:
            raise HTTPException(status_code=409,
                                detail="engine is not in SAFE mode")
        engine.clear_safe_mode(operator=body.operator, reason=body.reason)
        return {"ok": True, "entries_allowed": engine.entries_allowed,
                "note": engine.restore_note}

    # ------------------------------------------------------------------
    # paper trading (spec P1-1) - virtual only, no broker transport
    # ------------------------------------------------------------------
    def _paper_or_404():
        if paper is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "paper layer disabled",
                        "hint": "set config 'paper.enabled' = true"})
        return paper

    @app.get("/api/paper/state")
    def paper_state():
        # v1.6-closure C1: a GET is READ-ONLY. It returns the snapshot
        # and changes NOTHING - no price feeding, no fill evaluation,
        # no cash/positions/orders/audit mutation. The paper processing
        # cycle runs on the explicit POST /api/paper/tick (and after
        # order submission), never as a side effect of reading.
        b = _paper_or_404()
        return b.state()

    @app.post("/api/paper/tick")
    def paper_tick():
        """v1.6-closure C1/C2: the EXPLICIT paper processing worker.

        Feeds the engine's committed candles into the broker, runs the
        event-clock fill evaluation (orders fill only on a candle
        STRICTLY newer than their decision watermark, at the new
        candle's open) and persists. Every mutation of the paper
        account happens on this documented path (or on order
        submission), never inside a GET."""
        b = _paper_or_404()
        try:
            paper_settings.feed_prices_from_engine(b, engine)
        except PaperOrderError as exc:
            return api_error(400, "invalid_market_data",
                             "paper_feed_refused", str(exc))
        fills = b.tick()
        return {"ok": True, "fills": fills, "state": b.state()}

    @app.post("/api/paper/strategy/cycle")
    def paper_strategy_cycle():
        """v1.7-closure (P0-02 + P0-07): the automatic strategy path.

        1. RESUME undelivered strategy events (P0-07) - a crash between
           the engine commit and the mirror can never lose an order:
           the engine state's delivery outbox re-delivers the newest
           undelivered event per symbol with the SAME deterministic
           client_order_id (the broker replays instead of duplicating);
        2. SYNC the decision portfolio from the committed PAPER state
           (P0-02) - the paper account is the account of record in
           paper mode; the sync is atomic and its divergence report is
           declared in the response;
        3. run ONE engine cycle (new final candle -> 21 agents -> risk
           decision -> the engine queues its own order - the engine's
           semantics are untouched);
        4. mirror the risk-approved queued order into the paper account
           as a POSITION DELTA (P0-01) - delta = target - paper position,
           through the broker's content-bound idempotency ledger (P0-08);
        5. feed the new candle + run the paper event-clock fill cycle
           (the mirrored order fills on the NEXT candle's open) and the
           paper stop evaluation (P0-03).

        The path ends at the PaperBroker - no live transport exists
        (D7). Manual orders remain available via /api/paper/order,
        labelled origin='manual' in the audit trail (D6/P0-05)."""
        b = _paper_or_404()
        # P0-07: deliver outstanding strategy events BEFORE the engine
        # can consume its pending queue for a new cycle.
        resumed = paper_settings.resume_strategy_deliveries(engine, b)
        # P0-02: the paper account is the account of record.
        sync = paper_settings.sync_engine_portfolio_from_paper(engine, b)
        engine.run_cycle()
        # feed the engine's committed candles FIRST so the mirrored
        # order's risk check has the current price and its watermark is
        # the CURRENT bar (the fill then happens on the NEXT candle)
        try:
            paper_settings.feed_prices_from_engine(b, engine)
        except PaperOrderError as exc:
            return api_error(400, "invalid_market_data",
                             "paper_feed_refused", str(exc))
        mirror = paper_settings.mirror_engine_orders_to_paper(engine, b)
        fills = b.tick()
        return {"ok": True, "engine_cycle": engine.cycle,
                "resumed_deliveries": resumed,
                "account_of_record": sync,
                "mirror": mirror, "fills": fills, "state": b.state()}

    @app.post("/api/paper/order")
    def paper_order(body: PaperOrderBody):
        b = _paper_or_404()
        # PAPER-01 (D5 hardened): a MANUAL order must not exceed the
        # same Risk Manager / Data Quality entry limits the strategy
        # runs under (breaker + session + the DQ contract's independent
        # entry_eligible fact). Risk-reducing orders always stay
        # possible (current policy). The gate applies ONLY to
        # well-formed intents - malformed ones keep the broker's own
        # 400 contract (never shadowed by a 409).
        well_formed = (
            body.symbol in b.symbols and body.side in ("buy", "sell")
            and isinstance(body.qty, (int, float))
            and not isinstance(body.qty, bool) and body.qty > 0)
        if well_formed:
            pos_qty = b.positions.get(body.symbol, {}).get("qty", 0.0)
            new_qty = pos_qty + (body.qty if body.side == "buy"
                                 else -body.qty)
            increases = (pos_qty == 0 and new_qty != 0) or \
                (pos_qty * new_qty < 0) or (abs(new_qty) > abs(pos_qty))
            if increases:
                refusal = paper_settings.manual_paper_gate(
                    engine, b, body.symbol, body.side, body.qty,
                    body.reduce_only)
                if refusal:
                    return api_error(
                        409, "strategy_limit", refusal,
                        "manual paper orders may not exceed the "
                        "strategy's Risk Manager / Data Quality limits "
                        "(reduce/close orders remain possible)")
        # P0-05: the server fixes the origin itself - a client-supplied
        # 'origin' (any value, including 'strategy') never reaches the
        # broker; the audit trail keeps the honest 'manual' label.
        intent = body.model_dump(exclude={"origin"})
        intent["origin"] = "manual"
        try:
            order = b.submit_intent(intent)
        except PaperOrderError as exc:
            return api_error(400, "invalid_intent", "paper_intent_refused",
                             str(exc))
        # the explicit processing path: feed the committed candles and
        # run the event-clock fill evaluation (C2 - fills happen only on
        # a candle strictly newer than the order's decision watermark)
        try:
            paper_settings.feed_prices_from_engine(b, engine)
        except PaperOrderError as exc:
            return api_error(400, "invalid_market_data",
                             "paper_feed_refused", str(exc))
        b.tick()
        # the response carries the order's state AFTER the fill
        # evaluation (the submit-time copy can be a stale 'queued')
        order = dict(b.orders[order["order_id"]])
        state = b.state()
        return {"ok": order["status"] != "rejected",
                "order": order, "state": state}

    @app.post("/api/paper/kill")
    def paper_kill(body: KillSwitchBody):
        b = _paper_or_404()
        # v1.9 (P0-06 close-out): the activation is ALWAYS applied in
        # memory (the safe direction), but `durable` states honestly
        # whether it survived the disk write - a failed save must
        # never be reported as durable success.
        out = b.activate_kill_switch(operator=body.operator,
                                     reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": b.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                b.state().get("persistence_ok"))
            resp["warning"] = ("kill switch is ACTIVE in memory but NOT "
                               "durably saved - it may be inactive again "
                               "after a restart")
        return resp

    @app.post("/api/paper/kill/clear")
    def paper_kill_clear(body: KillSwitchBody):
        b = _paper_or_404()
        # v1.9 (P0-06 close-out): the same honest contract for the
        # clear - a failed save leaves the DURABLE switch active, so a
        # restart returns SAFE (active), which the caller must know.
        out = b.deactivate_kill_switch(operator=body.operator,
                                       reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": b.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                b.state().get("persistence_ok"))
            resp["warning"] = ("kill switch is INACTIVE in memory but "
                               "NOT durably saved - it will be ACTIVE "
                               "again after a restart")
        return resp

    @app.post("/api/paper/reconcile")
    def paper_reconcile():
        b = _paper_or_404()
        # v1.9 (P0-06 close-out): a breach that could not be saved is
        # surfaced as durable=False instead of a misleading ok-only
        # success (a restart would lose the breach block).
        result = b.reconcile()
        durable = result.get("ok") is True or \
            bool(result.get("breach_persisted", True))
        resp = {"ok": result["ok"], "durable": durable,
                "reconciliation": result}
        if not durable:
            resp["warning"] = ("reconciliation breach NOT durably saved - "
                               "it may be lost after a restart")
        return resp

    @app.get("/api/paper/audit")
    def paper_audit():
        b = _paper_or_404()
        log = b.export_audit()
        return {"count": len(log), "audit": log}

    # ------------------------------------------------------------------
    # v1.9 (Gate B): the LIVE DEMO execution path (/api/live/demo/*).
    # OFF by default (live_demo.enabled in config). Demo-scoped only:
    # the adapter refuses every non-demo endpoint, real trading
    # remains gated off. Every mutating response carries `durable`
    # - the same honest durability contract as the paper layer.
    # ------------------------------------------------------------------
    def _live_demo_or_404():
        if live_demo is None:
            raise HTTPException(
                status_code=404,
                detail="live demo disabled in config - set "
                       "live_demo.enabled=true (real trading stays "
                       "gated off regardless)")
        return live_demo

    @app.get("/api/live/demo/state")
    def live_demo_state():
        return _live_demo_or_404().state()

    @app.post("/api/live/demo/order")
    def live_demo_order(body: LiveDemoOrderBody):
        ld = _live_demo_or_404()
        try:
            order = ld.submit_intent(body.model_dump())
        except LiveAdapterError as exc:
            return api_error(400, "invalid_intent",
                             "live_demo_intent_refused", str(exc))
        return {"ok": order["status"] not in ("Rejected",),
                "order": order,
                "durable": bool(order.get("durable", False)),
                "state": ld.state()}

    @app.post("/api/live/demo/cancel")
    def live_demo_cancel(body: LiveDemoCancelBody):
        ld = _live_demo_or_404()
        try:
            order = ld.cancel(body.order_id)
        except LiveAdapterError as exc:
            return api_error(400, "invalid_request",
                             "live_demo_cancel_refused", str(exc))
        return {"ok": True, "order": order,
                "durable": bool(order.get("durable", False))}

    @app.post("/api/live/demo/replace")
    def live_demo_replace(body: LiveDemoReplaceBody):
        ld = _live_demo_or_404()
        try:
            order = ld.replace(body.order_id, qty=body.qty,
                               limit_price=body.limit_price)
        except LiveAdapterError as exc:
            return api_error(400, "invalid_request",
                             "live_demo_replace_refused", str(exc))
        return {"ok": True, "order": order,
                "durable": bool(order.get("durable", False))}

    @app.post("/api/live/demo/sync")
    def live_demo_sync():
        ld = _live_demo_or_404()
        try:
            changed = ld.sync()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_demo_sync_refused", str(exc))
        return {"ok": True, "changed": changed,
                "durable": all(o.get("durable", False)
                               for o in changed) if changed else True}

    @app.post("/api/live/demo/recover")
    def live_demo_recover():
        ld = _live_demo_or_404()
        try:
            recovered = ld.recover_unknown()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_demo_recover_refused", str(exc))
        return {"ok": True, "recovered": recovered,
                "durable": all(o.get("durable", False)
                               for o in recovered) if recovered else True}

    @app.post("/api/live/demo/reconcile")
    def live_demo_reconcile():
        ld = _live_demo_or_404()
        try:
            result = ld.reconcile()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_demo_reconcile_refused", str(exc))
        durable = result.get("ok") is True or \
            bool(result.get("durable", True))
        resp = {"ok": result["ok"], "durable": durable,
                "reconciliation": result}
        if not durable:
            resp["warning"] = ("demo reconciliation breach NOT durably "
                               "saved - it may be lost after a restart")
        return resp

    @app.post("/api/live/demo/kill")
    def live_demo_kill(body: KillSwitchBody):
        ld = _live_demo_or_404()
        out = ld.activate_kill_switch(operator=body.operator,
                                     reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": ld.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                ld.state().get("persistence_ok"))
            resp["warning"] = ("demo kill switch is ACTIVE in memory "
                               "but NOT durably saved - it may be "
                               "inactive again after a restart")
        return resp

    @app.post("/api/live/demo/kill/clear")
    def live_demo_kill_clear(body: KillSwitchBody):
        ld = _live_demo_or_404()
        out = ld.deactivate_kill_switch(operator=body.operator,
                                        reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": ld.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                ld.state().get("persistence_ok"))
            resp["warning"] = ("demo kill switch is INACTIVE in memory "
                               "but NOT durably saved - it will be ACTIVE "
                               "again after a restart")
        return resp

    # ------------------------------------------------------------------
    # v1.9 (Gate E): the LIVE REAL execution path (/api/live/real/*).
    #
    # OFF by default (live_real.enabled in config, plus the code
    # constant, the typed acknowledgement and the environment
    # credentials). The adapter starts DISARMED: arming is an explicit
    # runtime action that never survives a restart, and NO AI /
    # Builder / MCP surface can activate it. Every mutating response
    # carries `durable` - the same honest durability contract as the
    # paper and demo layers.
    # ------------------------------------------------------------------
    def _live_real_or_404():
        if live_real is None:
            raise HTTPException(
                status_code=404,
                detail="live real disabled in config - the five-gate "
                       "arming sequence is documented in "
                       "backend/live/real_adapter.py and "
                       "docs/API-CONTRACT.md")
        return live_real

    @app.get("/api/live/real/state")
    def live_real_state():
        return _live_real_or_404().state()

    @app.post("/api/live/real/arm")
    def live_real_arm(body: LiveRealArmBody):
        lr = _live_real_or_404()
        try:
            out = lr.arm(operator=body.operator, reason=body.reason,
                         confirm=body.confirm)
        except LiveAdapterError as exc:
            return api_error(400, "not_armed",
                             "real_adapter_arm_refused", str(exc))
        resp = {"ok": True, "armed": True,
                "durable": bool(out.get("persisted")),
                "arming": lr.state()["arming"]}
        if not out.get("persisted"):
            resp["persistence_ok"] = bool(out.get("persistence_ok"))
            resp["warning"] = ("armed in memory but the arming audit "
                               "could NOT be durably saved")
        return resp

    @app.post("/api/live/real/disarm")
    def live_real_disarm(body: KillSwitchBody):
        lr = _live_real_or_404()
        out = lr.disarm(operator=body.operator, reason=body.reason)
        return {"ok": True, "armed": False,
                "durable": bool(out.get("persisted")),
                "arming": lr.state()["arming"]}

    @app.post("/api/live/real/order")
    def live_real_order(body: LiveDemoOrderBody):
        lr = _live_real_or_404()
        try:
            order = lr.submit_intent(body.model_dump())
        except LiveAdapterError as exc:
            msg = str(exc)
            if msg.startswith("not_armed"):
                return api_error(409, "not_armed",
                                 "real_adapter_not_armed", msg)
            if msg.startswith("risk_refused"):
                # v2.0 (Gate F, review P0-2): a real order the risk
                # gate refused - the refusal is a FIRST-CLASS result
                # with the decision attached (the engine's breaker /
                # session / data-quality gates and the account's
                # exposure limits apply to EVERY real order).
                return api_error(
                    409, "risk_refused", "real_order_risk_refused", msg,
                    extra={"risk_decision": getattr(
                        exc, "risk_decision", None)})
            return api_error(400, "invalid_intent",
                             "live_real_intent_refused", msg)
        return {"ok": order["status"] not in ("Rejected",),
                "order": order,
                "durable": bool(order.get("durable", False)),
                "armed": lr.state()["armed"],
                "state": lr.state()}

    @app.post("/api/live/real/cancel")
    def live_real_cancel(body: LiveDemoCancelBody):
        lr = _live_real_or_404()
        try:
            order = lr.cancel(body.order_id)
        except LiveAdapterError as exc:
            return api_error(400, "invalid_request",
                             "live_real_cancel_refused", str(exc))
        return {"ok": True, "order": order,
                "durable": bool(order.get("durable", False))}

    @app.post("/api/live/real/replace")
    def live_real_replace(body: LiveDemoReplaceBody):
        lr = _live_real_or_404()
        try:
            order = lr.replace(body.order_id, qty=body.qty,
                               limit_price=body.limit_price)
        except LiveAdapterError as exc:
            return api_error(400, "invalid_request",
                             "live_real_replace_refused", str(exc))
        return {"ok": True, "order": order,
                "durable": bool(order.get("durable", False))}

    @app.post("/api/live/real/sync")
    def live_real_sync():
        lr = _live_real_or_404()
        try:
            changed = lr.sync()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_real_sync_refused", str(exc))
        return {"ok": True, "changed": changed,
                "durable": all(o.get("durable", False)
                               for o in changed) if changed else True}

    @app.post("/api/live/real/recover")
    def live_real_recover():
        lr = _live_real_or_404()
        try:
            recovered = lr.recover_unknown()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_real_recover_refused", str(exc))
        return {"ok": True, "recovered": recovered,
                "durable": all(o.get("durable", False)
                               for o in recovered) if recovered else True}

    @app.post("/api/live/real/reconcile")
    def live_real_reconcile():
        lr = _live_real_or_404()
        try:
            result = lr.reconcile()
        except LiveAdapterError as exc:
            return api_error(502, "broker_error",
                             "live_real_reconcile_refused", str(exc))
        durable = result.get("ok") is True or \
            bool(result.get("durable", True))
        resp = {"ok": result["ok"], "durable": durable,
                "reconciliation": result}
        if not durable:
            resp["warning"] = ("real reconciliation breach NOT durably "
                               "saved - it may be lost after a restart")
        return resp

    @app.post("/api/live/real/kill")
    def live_real_kill(body: KillSwitchBody):
        lr = _live_real_or_404()
        out = lr.activate_kill_switch(operator=body.operator,
                                      reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": lr.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                lr.state().get("persistence_ok"))
            resp["warning"] = ("real kill switch is ACTIVE in memory "
                               "but NOT durably saved - it may be "
                               "inactive again after a restart")
        return resp

    @app.post("/api/live/real/kill/clear")
    def live_real_kill_clear(body: KillSwitchBody):
        lr = _live_real_or_404()
        out = lr.deactivate_kill_switch(operator=body.operator,
                                        reason=body.reason)
        durable = bool(out.get("persisted"))
        resp = {"ok": True, "durable": durable,
                "kill_switch": lr.state()["kill_switch"]}
        if not durable:
            resp["persistence_ok"] = bool(
                lr.state().get("persistence_ok"))
            resp["warning"] = ("real kill switch is INACTIVE in memory "
                               "but NOT durably saved - it will be "
                               "ACTIVE again after a restart")
        return resp

    # ------------------------------------------------------------------
    # v1.9 (feature 4): the AI ASSISTANT (/api/assistant/*).
    #
    # A deterministic, read-only, permissioned front-end over the
    # closed tool registry - the SAME registry the MCP server (feature
    # 5) exposes. Refusals (unknown intent, ungranted scope, refused
    # tool arguments) are RESULTS with a refusal envelope, not HTTP
    # errors: the assistant's whole job is to say no clearly. Every
    # operation is written to the assistant operation log.
    # ------------------------------------------------------------------
    def _assistant_or_404():
        if assistant is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "assistant disabled",
                        "hint": "set config 'assistant'.enabled' = true"})
        return assistant

    @app.get("/api/assistant/tools")
    def assistant_tools():
        """The closed toolset with the granted scopes - what THIS
        assistant can do, with one example utterance per tool."""
        a = _assistant_or_404()
        return {"tools": a.registry.list(),
                "granted": list(a.grants)}

    @app.post("/api/assistant/ask")
    async def assistant_ask(request: Request):
        """Route one utterance through the assistant. Body:
        {"text": "...", "arguments": {...}, "session_id": "..."}.
        The structured arguments are the honest channel for payloads
        (the strategy document, the research window) - the text is for
        intent, not for scraping documents out of prose."""
        a = _assistant_or_404()
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - any parse failure is a 400
            return api_error(
                400, "invalid_body", "body_not_json",
                'the request body must be JSON: {"text": "...", '
                '"arguments": {...}}')
        if not isinstance(body, dict):
            return api_error(
                400, "invalid_body", "body_not_object",
                "the request body must be a JSON object")
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return api_error(
                400, "invalid_body", "text_missing",
                'a non-empty "text" string is required')
        arguments = body.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            return api_error(
                400, "invalid_body", "arguments_not_object",
                '"arguments" must be a JSON object when present')
        session_id = body.get("session_id")
        if session_id is not None and \
                (not isinstance(session_id, str) or not session_id):
            return api_error(
                400, "invalid_body", "session_id_invalid",
                '"session_id" must be a non-empty string when present')
        try:
            return a.handle(text, arguments=arguments,
                            session_id=session_id)
        except ValueError as exc:
            return api_error(400, "invalid_input",
                             "assistant_input_refused", str(exc))

    # ------------------------------------------------------------------
    # v1.9 (priority 3): the STRATEGY BUILDER (/api/strategy/*).
    #
    # A user-authored strategy is a DECLARATIVE DSL document (no code,
    # no eval - see backend/strategy/dsl.py). The routes follow the
    # author's workflow: validate -> compile -> research -> deploy to
    # the isolated paper account. The document is STATELESSLY the
    # deployment: there is no server-side strategy registry, so a saved
    # strategy can never drift from its validated source - the
    # behaviour fingerprint IS the identity, and it feeds the
    # deterministic client_order_id of the paper path (content-bound
    # idempotency, the same discipline the engine's own bridge uses).
    #
    # Bodies are read raw (request.json) - NOT via pydantic models -
    # because the DSL document is validated by the strategy validator
    # (whose error report is the contract), and FastAPI's own 422
    # would bypass the unified error envelope.
    # ------------------------------------------------------------------
    async def _strategy_doc_or_400(request: Request):
        """Extract {"strategy": {...}} from the body; None + a ready
        JSONResponse when the request is not a well-formed envelope."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - any parse failure is a 400
            return None, api_error(
                400, "invalid_body", "body_not_json",
                "the request body must be JSON: "
                '{"strategy": {...}, ...}')
        if not isinstance(body, dict) or \
                not isinstance(body.get("strategy"), dict):
            return None, api_error(
                400, "invalid_body", "strategy_not_object",
                'the body must carry the strategy document under '
                '"strategy" as an object')
        return body, None

    def _compile_or_400(strategy):
        try:
            return compile_strategy(strategy, engine_config=engine.config), \
                None
        except StrategyValidationError as exc:
            report = exc.report
            return None, api_error(
                400, "invalid_strategy", "strategy_validation_failed",
                f"the strategy document has {len(report['errors'])} "
                f"error(s) - see detail",
                legacy_detail={"errors": report["errors"],
                               "warnings": report["warnings"]})

    @app.post("/api/strategy/validate")
    async def strategy_validate_route(request: Request):
        """Validate a DSL document. A validation refusal is a RESULT
        (200 with valid:false and the full error/warning report), not
        an HTTP error - this endpoint's job is precisely to say what
        is wrong. Only a malformed request envelope is a 400."""
        body, envelope_error = await _strategy_doc_or_400(request)
        if envelope_error is not None:
            return envelope_error
        report = validate_strategy(body["strategy"],
                                   engine_config=engine.config)
        return {"ok": report["valid"], "valid": report["valid"],
                "errors": report["errors"],
                "warnings": report["warnings"],
                "strategy_fingerprint": report["strategy_fingerprint"],
                "warmup_bars": report["warmup_bars"]}

    @app.post("/api/strategy/compile")
    async def strategy_compile_route(request: Request):
        """Validate + compile. An invalid document is REFUSED with the
        full report in the 400 envelope - a partial compilation of a
        broken document must never exist."""
        body, envelope_error = await _strategy_doc_or_400(request)
        if envelope_error is not None:
            return envelope_error
        compiled, validation_error = _compile_or_400(body["strategy"])
        if validation_error is not None:
            return validation_error
        return {"ok": True, "compiled": compiled.describe()}

    @app.post("/api/strategy/research")
    async def strategy_research_route(request: Request):
        """Replay the strategy over history (isolated, deterministic,
        next-open fills, full cost discipline, honest verdict). Runs
        synchronously - a single-window replay is vectorised and fast,
        and a synchronous response cannot present a stale result as
        the current run's (the response IS the completed run record,
        with start/finish timestamps and its config identity)."""
        body, envelope_error = await _strategy_doc_or_400(request)
        if envelope_error is not None:
            return envelope_error
        bars = body.get("bars", 500)
        if isinstance(bars, bool) or not isinstance(bars, int) \
                or not 100 <= bars <= 5000:
            return api_error(
                400, "invalid_value", "bars_out_of_range",
                "bars must be between 100 and 5000")
        compiled, validation_error = _compile_or_400(body["strategy"])
        if validation_error is not None:
            return validation_error
        try:
            return run_strategy_research(compiled, engine, bars=bars)
        except RuntimeError as exc:
            return api_error(500, "strategy_research_failed",
                             "research_frame_refused", str(exc))

    @app.post("/api/strategy/paper/cycle")
    async def strategy_paper_route(request: Request):
        """One strategy cycle into the ISOLATED paper account: decide on
        the engine's latest FINAL bar, submit the position delta as
        ONE audited, content-bound idempotent intent (origin
        'strategy', deterministic client_order_id). The broker's own
        risk gates (kill switch, breaker, budgets, caps) still apply -
        a builder order never bypasses them. Requires the paper layer
        (404 when disabled)."""
        b = _paper_or_404()
        body, envelope_error = await _strategy_doc_or_400(request)
        if envelope_error is not None:
            return envelope_error
        compiled, validation_error = _compile_or_400(body["strategy"])
        if validation_error is not None:
            return validation_error
        try:
            return strategy_paper_cycle(compiled, engine, b)
        except PaperOrderError as exc:
            msg = str(exc)
            if msg.startswith("durability_failure"):
                return api_error(503, "durability_failure",
                                 "strategy_paper_not_persisted", msg)
            return api_error(400, "invalid_intent",
                             "strategy_paper_intent_refused", msg)

    @app.on_event("shutdown")
    def _save_paper_state():
        if paper is not None:
            try:
                paper.save_state()
            except Exception:  # noqa: BLE001 - never block shutdown
                pass

    return app
