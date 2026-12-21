"""Entry point: starts the scheduler thread and the FastAPI server.

v1.3 (R5): the loop no longer dies silently. Any exception from a cycle
is caught, rings the engine's fault bell (note_fault) and the loop keeps
running - the bell RE-ARMS after every fault and is cleared by the next
successful cycle. The health monitor reports active alarms in every
snapshot, and a stalled loop (> 5 cycles without completion) alarms too.

Usage:
    cd backend
    pip install -r ../requirements.txt
    python run.py            # API on http://localhost:8000
Then (in another terminal):
    cd frontend && npm install && npm run dev   # dashboard on http://localhost:3000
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
            try:
                engine.step()
            except Exception as exc:              # R5: never let the loop die
                engine.note_fault(exc)            # ring the bell, keep cycling
            time.sleep(engine.config.cycle_seconds)

    threading.Thread(target=loop, daemon=True).start()
    print("Quantitative Engine API -> http://localhost:8000  (docs at /docs)")
    uvicorn.run(create_app(engine), host="0.0.0.0", port=8000, log_level="warning")


if __name__ == "__main__":
    main()
