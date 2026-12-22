"""Entry point: starts the scheduler thread and the FastAPI server.

Usage:
    cd backend
    pip install -r ../requirements.txt
    python run.py            # API on http://localhost:8000
Then (in another terminal):
    cd frontend && npm install && npm run dev   # dashboard on http://localhost:3000

v1.5 (spec 5.7): the server binds 127.0.0.1 by default (config.api_host);
binding a non-loopback interface requires an explicit config change and
prints a warning - the old 0.0.0.0 default exposed the engine to the
local network.
"""
import threading
import time

import uvicorn

from api.server import create_app
from engine.pipeline import build_engine


def main():
    engine = build_engine()

    def loop():
        while True:
            engine.step()
            time.sleep(engine.config.cycle_seconds)

    threading.Thread(target=loop, daemon=True).start()
    host = getattr(engine.config, "api_host", "127.0.0.1")
    print(f"Quantitative Engine API -> http://{host}:8000  (docs at /docs)")
    if host not in ("127.0.0.1", "localhost"):
        print("WARNING: binding to a non-loopback interface - make sure this is intended (spec 5.7)")
    uvicorn.run(create_app(engine), host=host, port=8000, log_level="warning")


if __name__ == "__main__":
    main()
