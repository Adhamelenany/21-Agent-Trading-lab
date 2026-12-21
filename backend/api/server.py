"""REST API: engine state, manual cycles, data-source switch, backtest.

v1.1: engine entry points are lock-guarded inside Engine, and an optional
API key (config.api_key) protects the mutating endpoints: when set, every
POST under /api/ requires an X-API-Key header. /api/health stays open for
probes. Leave api_key null for local development.
"""
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class SourceBody(BaseModel):
    source: str


def create_app(engine):
    app = FastAPI(title="Quantitative Engine", version="1.1.0")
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
        engine.config.source = body.source
        return {"ok": True, "source": engine.config.source}

    @app.post("/api/backtest")
    def backtest():
        return engine.run_backtest()

    @app.get("/api/health")
    def health():
        return {"status": "ok", "cycle": engine.cycle}

    return app
