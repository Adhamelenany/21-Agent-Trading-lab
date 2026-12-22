"""REST API: engine state, manual cycles, data-source switch, backtest, research.

v1.1: engine entry points are lock-guarded inside Engine, and an optional
API key (config.api_key) protects the mutating endpoints: when set, every
POST under /api/ requires an X-API-Key header. /api/health stays open for
probes. Leave api_key null for local development.

v1.2: the backtest runs in a background thread (POST /api/backtest starts
it, GET /api/backtest/status polls it) - the old synchronous endpoint held
the engine lock for minutes and froze every other request. Switching the
data source is refused while positions are open: mixing simulated fills
with real market prices turns equity and PnL into nonsense.

v1.3: POST /api/research + GET /api/research/status expose the Research
Validation Lab (ablation, walk-forward, Monte Carlo) - it runs on an
isolated copy of the agents in a background thread, exactly like the
backtest, and can never block or corrupt the live engine.

v1.4 (API-surface merge): POST /api/backtest accepts an optional
{bars, modes} body (replay, out_of_sample, walk_forward, monte_carlo).
The replay runs in the backtest thread; every non-replay mode maps to the
Research Validation Lab suite (walk-forward folds, Monte Carlo block
bootstrap, ablation, cost stress, regime breakdown), which is started in
its own thread - the backtest agent stays a pure replay and the heavy
validation is never duplicated in two code paths.
"""
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class SourceBody(BaseModel):
    source: str


class BacktestBody(BaseModel):
    bars: int = 500
    modes: Optional[List[str]] = None


VALID_MODES = {"replay", "out_of_sample", "walk_forward", "monte_carlo"}


def create_app(engine):
    app = FastAPI(title="Quantitative Engine", version="1.4.0")
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"],
        allow_methods=["*"], allow_headers=["*"])

    @app.middleware("http")
    async def require_api_key(request: Request, call_next):
        key = getattr(engine.config, "api_key", None)
        if key and request.method == "POST" and request.url.path.startswith("/api/"):
            if request.headers.get("X-API-Key") != key:
                return JSONResponse(status_code=401,
                                    content={"detail": "invalid or missing X-API-Key"})
        return await call_next(request)

    @app.get("/api/state")
    def state():
        return engine.snapshot()

    @app.post("/api/cycles/{n}")
    def cycles(n: int):
        n = max(1, min(n, 500))
        for _ in range(n):
            engine.run_cycle()
        return {"ok": True, "cycle": engine.cycle}

    @app.post("/api/config")
    def set_source(body: SourceBody):
        if body.source not in ("simulator", "real"):
            raise HTTPException(status_code=400,
                                detail="source must be 'simulator' or 'real'")
        if body.source != engine.config.source:
            open_pos = engine.agents["portfolio"].positions
            if open_pos:
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot switch source with {len(open_pos)} open "
                           "position(s) - close them first (mixing simulated "
                           "fills with real prices corrupts the portfolio)")
        engine.config.source = body.source
        return {"ok": True, "source": engine.config.source}

    @app.post("/api/backtest")
    def backtest(body: BacktestBody = None):
        payload = body or BacktestBody()
        bars = max(100, min(int(payload.bars), 5000))
        modes = payload.modes or getattr(engine.config, "backtest_modes", None)
        if modes:
            bad = [m for m in modes if m not in VALID_MODES]
            if bad:
                raise HTTPException(status_code=400,
                                    detail=f"unknown modes {bad}; valid: {sorted(VALID_MODES)}")
        started = engine.start_backtest(bars=bars)
        # Non-replay modes map onto the Research Validation Lab: it already
        # implements walk-forward, Monte Carlo, ablation, cost stress and
        # regime breakdown on an isolated agent copy - no second copy of
        # that logic lives in the backtest agent.
        non_replay = [m for m in (modes or []) if m != "replay"]
        research_started = None
        if non_replay:
            research_started = engine.start_research(bars=bars)
        return {"ok": started, "running": True,
                "modes": modes or ["replay"],
                "research_started": research_started,
                "detail": None if started else "a backtest is already running"}

    @app.get("/api/backtest/status")
    def backtest_status():
        return engine.backtest_status()

    @app.post("/api/research")
    def research():
        started = engine.start_research()
        return {"ok": started, "running": True,
                "detail": None if started else "research is already running"}

    @app.get("/api/research/status")
    def research_status():
        return engine.research_status()

    @app.get("/api/health")
    def health():
        mon = engine.agents["monitor"].last_output or {}
        return {"status": "ok", "cycle": engine.cycle,
                "agents_ok": mon.get("agents_ok"),
                "agents_error": mon.get("agents_error"),
                "slowest": mon.get("slowest")}

    return app
