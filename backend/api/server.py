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

v1.5 (spec 5.6/5.7/5.8):
- /api/health reflects the DERIVED engine status (healthy / degraded /
  critical with reason codes) instead of a constant ok, and exposes no
  secrets or account data.
- CORS restricted to the configured dashboard origins - no wildcard; the
  server binds 127.0.0.1 by default (run.py / config.api_host).
- research modes have an explicit contract: each mode runs ONLY the
  experiment its name states; the full suite is the explicit
  'research_suite' mode; unknown modes get 400 with the mode list and
  descriptions; the response announces what will run BEFORE starting.

v1.5.1 (spec P0-06): POST /api/safe_mode/clear is the ONLY documented
way to resume trading after a failed state restore - an explicit, logged
operator action (engine.journal records operator + reason); 409 when the
engine is not in SAFE mode.
"""
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    from ..engine import research as research_mod
    from ..engine.config import SEMANTICS_VERSION
except ImportError:  # 'backend' as the sys.path root
    from engine import research as research_mod
    from engine.config import SEMANTICS_VERSION


class SourceBody(BaseModel):
    source: str


class SafeModeBody(BaseModel):
    operator: str = "unknown"
    reason: str = "not given"


class BacktestBody(BaseModel):
    bars: int = 500
    modes: Optional[List[str]] = None


# v1.5 (spec 5.8): explicit mode contract - each research mode runs ONLY
# the experiment its name states; the full suite is the explicit
# "research_suite" mode. Unknown modes get 400 with the descriptions.
VALID_MODES = {"replay", "out_of_sample", "walk_forward", "monte_carlo",
               "ablation", "cost_stress", "regime_breakdown",
               "asset_attribution", "signal_independence", "data_audit",
               "research_suite"}


def create_app(engine):
    app = FastAPI(title="Quantitative Engine", version="1.5.1")
    # v1.5 (spec 5.7): CORS restricted to the configured dashboard origins -
    # the wildcard allowed any website to call the local engine.
    origins = list(getattr(engine.config, "cors_origins", None) or ["http://localhost:3000"])
    app.add_middleware(
        CORSMiddleware, allow_origins=origins,
        allow_methods=["GET", "POST"], allow_headers=["X-API-Key", "Content-Type"])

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
                                    detail={"error": f"unknown modes {bad}",
                                            "known_modes": research_mod.MODE_DESCRIPTIONS})
        started = engine.start_backtest(bars=bars)
        # v1.5 (spec 5.8): every requested mode runs ONLY the experiment
        # its name states (research.run_mode dispatch); "replay" stays a
        # pure replay in the backtest thread. All requested research modes
        # run sequentially in ONE research thread.
        non_replay = [m for m in (modes or []) if m != "replay"]
        research_started = None
        if non_replay:
            research_started = engine.start_research(bars=bars, modes=non_replay)
        return {"ok": started, "running": True,
                "modes": modes or ["replay"],
                "will_run": {m: research_mod.MODE_DESCRIPTIONS[m] for m in non_replay},
                "research_started": research_started,
                "detail": None if started else "a backtest is already running"}

    @app.get("/api/backtest/status")
    def backtest_status():
        return engine.backtest_status()

    @app.post("/api/research")
    @app.post("/api/research/{mode}")
    def research(mode: str = "research_suite"):
        # v1.5 (spec 5.8): the named mode runs only its own experiment;
        # unknown modes return 400 with the full descriptions.
        if mode not in research_mod.MODE_DESCRIPTIONS:
            raise HTTPException(status_code=400,
                                detail={"error": f"unknown research mode '{mode}'",
                                        "known_modes": research_mod.MODE_DESCRIPTIONS})
        started = engine.start_research(modes=[mode])
        return {"ok": started, "running": True, "mode": mode,
                "will_run": research_mod.MODE_DESCRIPTIONS[mode],
                "detail": None if started else "research is already running"}

    @app.get("/api/research/status")
    def research_status():
        return engine.research_status()

    @app.get("/api/health")
    def health():
        # v1.5 (spec 5.6): DERIVED status - healthy / degraded / critical
        # with reason codes, from agent errors, data freshness, DQ
        # severity, persistence state and the breaker. Never a constant ok;
        # exposes no secrets or account data. v1.5.1 adds entries_allowed
        # and separates market_closed from stale data (P1-06).
        return engine.health_status()

    @app.post("/api/safe_mode/clear")
    def clear_safe_mode(body: SafeModeBody):
        """v1.5.1 (spec P0-06): the ONLY documented way to resume trading
        after a failed state restore - an explicit, logged operator
        action (engine.journal records operator + reason). An 409 is
        returned when the engine is not in safe mode."""
        if engine.state_restored_ok:
            raise HTTPException(status_code=409,
                                detail="engine is not in SAFE mode")
        engine.clear_safe_mode(operator=body.operator, reason=body.reason)
        return {"ok": True, "entries_allowed": engine.entries_allowed,
                "note": engine.restore_note}

    return app
