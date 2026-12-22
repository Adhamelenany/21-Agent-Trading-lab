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

v1.5.1 (spec P0-08) - SCHEDULER SUPERVISOR: the old `while True:
engine.step()` died silently on any exception outside the agents' own
error handling (BaseAgent.run only covers process(); scheduling and
monitoring layers could still raise). The supervisor:
- records every exception (type / stack / time / cycle) on the engine;
- latches a fault after config.scheduler_fault_tolerance CONSECUTIVE
  failures (the latch blocks entries via the restore/execution gate -
  degraded, not dead; a healthy cycle resets the counter);
- backs off exponentially (cycle_seconds * 2^n, capped) so a persistently
  failing engine does not spin;
- honors a shutdown signal (SIGINT/SIGTERM) and writes a final
  state checkpoint before exiting.
A surviving thread alone is NOT evidence of engine health - health
exposes scheduler_exception / fault counts (engine.health_status()).
"""
import signal
import threading
import time
import traceback

import uvicorn

from api.server import create_app
from engine.pipeline import build_engine


def main():
    engine = build_engine()
    stop = threading.Event()

    def _handle_signal(signum, frame):
        engine.journal("shutdown_signal", {"signal": str(signum)})
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass  # not the main thread / unsupported platform

    tolerance = max(int(getattr(engine.config, "scheduler_fault_tolerance", 3)), 1)

    def supervised_step():
        """One supervised tick: exceptions never escape the loop."""
        engine.step()
        if engine.scheduler_fault_count:
            engine.scheduler_fault_count = 0   # a clean tick resets the count

    def loop():
        backoff = 0.0
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                supervised_step()
                backoff = 0.0
            except Exception as exc:                     # noqa: BLE001
                # spec P0-08: record type / stack / time / cycle, update
                # health, latch after tolerance, back off exponentially.
                engine.last_scheduler_error = \
                    f"cycle={engine.cycle} {type(exc).__name__}: {exc}"
                engine.scheduler_fault_count += 1
                engine.journal("scheduler_exception",
                               {"error": engine.last_scheduler_error[:300],
                                "count": engine.scheduler_fault_count})
                print(f"[supervisor] scheduler exception "
                      f"({engine.scheduler_fault_count}/{tolerance}): "
                      f"{engine.last_scheduler_error}")
                traceback.print_exc()
                if engine.scheduler_fault_count >= tolerance:
                    engine.execution_fault_latch = True   # blocks entries
                    engine.journal("scheduler_fault_latched", {})
            # base interval + capped exponential backoff after failures
            interval = engine.config.cycle_seconds + backoff
            delay = max(0.0, interval - (time.perf_counter() - t0))
            stop.wait(delay)
            if engine.scheduler_fault_count:
                backoff = min(backoff * 2.0 or engine.config.cycle_seconds * 2.0, 30.0)
        # graceful exit: one final committed checkpoint (spec P0-08)
        engine.shutdown()

    threading.Thread(target=loop, daemon=True).start()
    host = getattr(engine.config, "api_host", "127.0.0.1")
    print(f"Quantitative Engine API -> http://{host}:8000  (docs at /docs)")
    if host not in ("127.0.0.1", "localhost"):
        print("WARNING: binding to a non-loopback interface - make sure this is intended (spec 5.7)")
    try:
        uvicorn.run(create_app(engine), host=host, port=8000, log_level="warning")
    finally:
        stop.set()
        engine.shutdown()


if __name__ == "__main__":
    main()
