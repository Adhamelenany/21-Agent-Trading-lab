"""REST API: engine state, manual cycles, data-source switch, backtest."""
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel


class SourceBody(BaseModel):
    source: str


def create_app(engine):
    app = FastAPI(title="Quantitative Engine", version="1.0.0")
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"],
        allow_methods=["*"], allow_headers=["*"])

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
