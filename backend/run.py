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

v1.5.2 (spec P0-04): the supervisor separates THREE facts instead of
one blob:
- `last_scheduler_error`        - HISTORICAL: the last exception ever,
                                  kept after recovery for audit;
- `scheduler_fault_active`      - ACTIVE: the scheduler is in trouble
                                  RIGHT NOW (set on any tick failure,
                                  cleared on the next clean tick);
- `scheduler_recovery_ts` / `last_scheduler_success_ts` /
  `last_scheduler_error_ts`     - WHEN recovery/success/failure happened.
health_status() degrades on the ACTIVE state only; the historical error
stays visible in the health checks but must never keep the status
degraded after a successful recovery (the old behaviour degraded on the
historical record alone).

v1.5.1 hardening (item 4): the loop body is extracted into
`supervised_loop` so the REAL loop (exception handling, fault counting,
latching, backoff, graceful checkpoint) is itself testable - the tests
drive the same function main() runs, not a reimplementation of it.
"""
import logging
import logging.handlers
import signal
import threading
import time
import traceback
from datetime import datetime, timezone

import uvicorn

from api.server import create_app
from engine.pipeline import build_engine


def _setup_logging(log_dir="logs"):
    """v1.6 (spec P1-2/P1-3): rotating operator log - capped size (10 MB
    x 5 backups), no API keys or secrets are ever written (the key is
    only compared inside the middleware, never logged)."""
    import os
    try:
        os.makedirs(log_dir, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            os.path.join(log_dir, "backend.log"),
            maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fmt = logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s")
        fh.setFormatter(fmt)
        logging.basicConfig(level=logging.INFO, handlers=[fh])
    except OSError:
        # read-only fs: keep console-only logging rather than failing
        logging.basicConfig(level=logging.INFO)


def supervised_loop(engine, stop, base_interval=None, on_exit=None):
    """The REAL supervised scheduler loop (spec P0-08 + hardening item 4).

    Runs until `stop` is set. Every tick is engine.step(); an exception is
    recorded (type/time/cycle) on the engine, counted, journaled, and
    after config.scheduler_fault_tolerance CONSECUTIVE failures the fault
    latch blocks entries. Backoff grows exponentially after failures.
    On exit `on_exit` is called (the graceful shutdown checkpoint).

    Returns a summary dict so tests can assert the loop's final state."""
    tolerance = max(int(getattr(engine.config, "scheduler_fault_tolerance", 3)), 1)
    base = float(base_interval if base_interval is not None
                 else engine.config.cycle_seconds)
    backoff = 0.0

    def _tick():
        """One supervised tick: exceptions never escape the loop.
        v1.5.2 (spec P0-04): a clean tick updates the success timestamp
        and, if the scheduler was in an active fault, records the
        RECOVERY (timestamp + active flag cleared + consecutive count
        reset). The historical `last_scheduler_error` is never touched
        here - it stays as the audit trail of the previous failure."""
        engine.step()
        now = datetime.now(timezone.utc).isoformat()
        engine.last_scheduler_success_ts = now
        if engine.scheduler_fault_count or engine.scheduler_fault_active:
            engine.scheduler_recovery_ts = now
        engine.scheduler_fault_count = 0   # a clean tick resets the count
        engine.scheduler_fault_active = False

    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            _tick()
            backoff = 0.0
        except Exception as exc:                     # noqa: BLE001
            # spec P0-08: record type / stack / time / cycle, update
            # health, latch after tolerance, back off exponentially.
            # v1.5.2 (spec P0-04): the ACTIVE fault flag is set on the
            # first failure; a later clean tick clears it and records the
            # recovery - and a NEW failure after recovery re-activates it.
            engine.last_scheduler_error = \
                f"cycle={engine.cycle} {type(exc).__name__}: {exc}"
            engine.last_scheduler_error_ts = \
                datetime.now(timezone.utc).isoformat()
            engine.scheduler_fault_count += 1
            engine.scheduler_fault_active = True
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
        interval = base + backoff
        delay = max(0.0, interval - (time.perf_counter() - t0))
        stop.wait(delay)
        if engine.scheduler_fault_count:
            backoff = min(backoff * 2.0 or base * 2.0, 30.0)
    # graceful exit: one final committed checkpoint (spec P0-08).
    # v1.5.2 (spec P0-04 test 8): an exception inside the exit callback
    # must NOT corrupt the loop's outcome or the fault record - it is
    # reported, never swallowed silently into the fault history.
    if on_exit:
        try:
            on_exit()
        except Exception as exc:                     # noqa: BLE001
            engine.journal("shutdown_checkpoint_failed",
                           {"error": f"{type(exc).__name__}: {exc}"[:300]})
            print(f"[supervisor] shutdown checkpoint failed: {exc}")
    return {"latched": engine.execution_fault_latch,
            "fault_count": engine.scheduler_fault_count,
            "fault_active": engine.scheduler_fault_active,
            "last_error": engine.last_scheduler_error}


def main():
    _setup_logging()
    engine = build_engine()
    # v1.6 (spec P1-2): the network-exposure guard - the same rule the
    # API server enforces - checked BEFORE anything binds: a non-
    # loopback host without an api_key is a REFUSED startup, not a
    # warning (unauthenticated remote control was possible before).
    from api.server import validate_network_exposure
    problem = validate_network_exposure(engine.config)
    if problem:
        print("REFUSING TO START: " + problem)
        logging.getLogger(__name__).error("startup refused: %s", problem)
        raise SystemExit(2)
    stop = threading.Event()

    threading.Thread(target=supervised_loop, daemon=True,
                     kwargs={"engine": engine, "stop": stop,
                             "on_exit": engine.shutdown}).start()
    host = getattr(engine.config, "api_host", "127.0.0.1")
    print(f"Quantitative Engine API -> http://{host}:8000  (docs at /docs)")
    logging.getLogger(__name__).info(
        "backend starting: source=%s execution_mode=%s host=%s",
        getattr(engine.config, "source", "-"),
        getattr(engine.config, "execution_mode", "-"), host)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: binding to a non-loopback interface - the API key"
              " requirement was verified at startup (spec 5.7 / P1-2)")
    # v1.6 (spec P1-2): uvicorn runs as a SERVER OBJECT so the signal
    # handler can request a graceful exit (drain requests -> shutdown
    # event saves the paper state -> final engine checkpoint). The old
    # uvicorn.run() install replaced uvicorn's own SIGTERM handler, so
    # SIGTERM set the scheduler stop but never stopped the server.
    uvi = uvicorn.Server(uvicorn.Config(
        create_app(engine), host=host, port=8000, log_level="warning"))

    def _handle_signal(signum, frame):
        engine.journal("shutdown_signal", {"signal": str(signum)})
        stop.set()               # scheduler loop exits -> engine.checkpoint
        uvi.should_exit = True   # uvicorn drains and exits cleanly

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass  # not the main thread / unsupported platform
    try:
        uvi.run()
    finally:
        stop.set()
        engine.shutdown()


if __name__ == "__main__":
    main()
