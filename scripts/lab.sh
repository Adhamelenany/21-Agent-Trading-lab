#!/usr/bin/env bash
# lab.sh - unified operations for the 21 Agents Trading Lab
# (Developer 3, spec P0-1 / P1-3)
#
#   ./scripts/lab.sh setup        install backend + frontend dependencies
#   ./scripts/lab.sh start       preflight + start backend & frontend
#   ./scripts/lab.sh stop        graceful stop (engine writes a checkpoint)
#   ./scripts/lab.sh health      health-check both services
#   ./scripts/lab.sh backup      timestamped backup of state files
#   ./scripts/lab.sh restore <dir>   restore state from a backup
#
# Errors are practical and never reveal sensitive paths/secrets.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"
RUN="$ROOT/.run"
LOGS="$ROOT/logs"
BACKUPS="$ROOT/backups"
RETENTION=10
BACKEND_URL="http://127.0.0.1:8000"
FRONTEND_URL="http://127.0.0.1:3000"

mkdir -p "$RUN" "$LOGS" "$BACKUPS"

fail() { echo "ERROR: $*" >&2; exit 1; }
note() { echo "[lab] $*"; }

preflight() {
  note "preflight: python / deps / node / ports / config / storage"
  command -v python3 >/dev/null || fail "python3 not found - install Python 3.10+ first"
  command -v node >/dev/null || fail "node not found - install Node 18+ first"
  python3 - <<'PY' || fail "backend dependencies missing - run: ./scripts/lab.sh setup"
import importlib.util, sys
missing = [mod for mod in ("fastapi", "uvicorn", "pandas", "numpy")
           if importlib.util.find_spec(mod) is None]
sys.exit(1 if missing else 0)
PY
  [ -f "$ROOT/config/config.json" ] || fail "config/config.json missing - copy the example or create it"
  python3 - <<'PY' || fail "config/config.json is not valid for this build"
import json, sys
json.load(open("config/config.json"))
sys.exit(0)
PY
  python3 - <<'PY' || fail "port 8000 is already in use - stop the running instance or change the port"
import socket, sys
s = socket.socket()
try:
    s.bind(("127.0.0.1", 8000)); s.close()
except OSError:
    sys.exit(1)
PY
  python3 - <<'PY' || fail "port 3000 is already in use - stop the running instance or change the port"
import socket, sys
s = socket.socket()
try:
    s.bind(("127.0.0.1", 3000)); s.close()
except OSError:
    sys.exit(1)
PY
  mkdir -p "$ROOT/state" && [ -w "$ROOT/state" ] || fail "state directory is not writable - check permissions"
  [ -f "$FRONTEND/package-lock.json" ] || fail "frontend lockfile missing - run: ./scripts/lab.sh setup"
  note "preflight OK"
}

cmd_setup() {
  note "creating a virtual environment (.venv) and installing pinned deps"
  python3 -m venv "$ROOT/.venv" 2>/dev/null || note "venv exists (or venv unavailable - installing globally)"
  if [ -x "$ROOT/.venv/bin/pip" ]; then
    "$ROOT/.venv/bin/pip" install -q -r "$ROOT/requirements-lock.txt"
  else
    python3 -m pip install -q -r "$ROOT/requirements-lock.txt" \
      || fail "pip install failed - check your Python installation"
  fi
  note "installing frontend dependencies from the lockfile (npm ci)"
  (cd "$FRONTEND" && npm ci --no-audit --no-fund >/dev/null) \
    || fail "npm ci failed - check your Node installation (18+ required)"
  note "building the frontend for production"
  (cd "$FRONTEND" && npm run build >/dev/null) || fail "frontend build failed"
  note "setup complete"
}

start_backend() {
  note "starting backend (API on 127.0.0.1:8000)"
  (cd "$BACKEND" && nohup python3 run.py >> "$LOGS/backend-console.log" 2>&1 </dev/null & echo $! > "$RUN/backend.pid")
  for _ in $(seq 1 60); do
    if curl -sf "$BACKEND_URL/api/health" >/dev/null 2>&1; then
      note "backend healthy: $(curl -s "$BACKEND_URL/api/health" | head -c 200)"
      local real; real="$(pid_on_port 8000)"
      [ -n "$real" ] && echo "$real" > "$RUN/backend.pid"
      return 0
    fi
    sleep 1
  done
  fail "backend did not become healthy in 60s - see logs/backend-console.log"
}

start_frontend() {
  note "starting frontend (dashboard on 127.0.0.1:3000)"
  (cd "$FRONTEND" && nohup node "$FRONTEND/node_modules/next/dist/bin/next" start -p 3000 >> "$LOGS/frontend-console.log" 2>&1 </dev/null & echo $! > "$RUN/frontend.pid")
  for _ in $(seq 1 60); do
    if curl -sf "$FRONTEND_URL" >/dev/null 2>&1; then
      note "frontend up at $FRONTEND_URL"
      local real; real="$(pid_on_port 3000)"
      [ -n "$real" ] && echo "$real" > "$RUN/frontend.pid"
      return 0
    fi
    sleep 1
  done
  fail "frontend did not come up in 60s - see logs/frontend-console.log"
}

cmd_start() {
  preflight
  start_backend
  start_frontend
  note "lab running: dashboard $FRONTEND_URL - API $BACKEND_URL (docs at /docs)"
}

pid_alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

# resolve the process actually LISTENING on a port - the recorded pid may
# be a launcher shim (uv/python wrappers, npm) whose CHILD holds the port
pid_on_port() {
  ss -ltnp 2>/dev/null | grep "LISTEN" | grep "[:.]$1 " \
    | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2
}
stop_by_port() { # stop_by_port <port> <name>
  local port="$1" name="$2" pid tries
  pid="$(pid_on_port "$port")"
  if [ -n "$pid" ]; then
    note "stopping $name (listener pid $pid) - SIGTERM, graceful checkpoint"
    kill -TERM "$pid" 2>/dev/null || true
    # also TERM the recorded launcher pid (if different) so wrappers die
    if pid_alive "$RUN/$name.pid"; then
      kill -TERM "$(cat "$RUN/$name.pid")" 2>/dev/null || true
    fi
    for tries in $(seq 1 20); do
      [ -z "$(pid_on_port "$port")" ] && break
      sleep 1
    done
    if [ -n "$(pid_on_port "$port")" ]; then
      note "$name did not exit in 20s - SIGKILL (checkpoint already ran on SIGTERM)"
      kill -KILL "$pid" 2>/dev/null || true
      [ -n "$(pid_on_port "$port")" ] && kill -KILL "$(pid_on_port "$port")" 2>/dev/null || true
    fi
    rm -f "$RUN/$name.pid"
  elif pid_alive "$RUN/$name.pid"; then
    kill -TERM "$(cat "$RUN/$name.pid")" 2>/dev/null || true
    rm -f "$RUN/$name.pid"
  else
    note "$name not running"
  fi
}

cmd_stop() {
  stop_by_port 3000 frontend
  stop_by_port 8000 backend
  note "stopped"
}

cmd_health() {
  ok=0
  if curl -sf "$BACKEND_URL/api/health" >/dev/null 2>&1; then
    note "backend: $(curl -s "$BACKEND_URL/api/health" \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], "; reasons:", d["reason_codes"] or "none")' 2>/dev/null \
      || echo "responding")"
  else
    note "backend: DOWN - start with ./scripts/lab.sh start"
    ok=1
  fi
  if curl -sf "$FRONTEND_URL" >/dev/null 2>&1; then
    note "frontend: UP at $FRONTEND_URL"
  else
    note "frontend: DOWN"
    ok=1
  fi
  exit $ok
}

cmd_backup() {
  ts=$(date +%Y%m%d-%H%M%S)
  dest="$BACKUPS/state-$ts"
  mkdir -p "$dest"
  # the engine persists relative to backend/ (run.py cwd); the paper
  # layer writes the same directory. Root state/ is captured too if used.
  if [ -d "$BACKEND/state" ]; then mkdir -p "$dest/engine-state"; cp -r "$BACKEND/state/." "$dest/engine-state/"; fi
  if [ -d "$ROOT/state" ] && [ -n "$(ls -A "$ROOT/state" 2>/dev/null)" ]; then mkdir -p "$dest/state"; cp -r "$ROOT/state/." "$dest/state/"; fi
  note "backup written to $dest"
  # retention: keep the newest $RETENTION backups
  ls -1dt "$BACKUPS"/state-* 2>/dev/null | tail -n +$((RETENTION + 1)) \
    | while read -r old; do rm -rf "$old"; note "pruned old backup $old"; done
}

cmd_restore() {
  [ "${1:-}" ] || fail "usage: ./scripts/lab.sh restore backups/state-<timestamp>"
  [ -d "$1" ] || fail "backup directory not found: $1"
  cmd_stop >/dev/null 2>&1 || true
  if [ -d "$1/engine-state" ]; then
    mkdir -p "$BACKEND/state"
    cp -r "$1"/engine-state/. "$BACKEND/state/"
  fi
  if [ -d "$1/state" ]; then
    mkdir -p "$ROOT/state"
    cp -r "$1"/state/. "$ROOT/state/"
  fi
  note "state restored from $1 - restart with ./scripts/lab.sh start"
}

case "${1:-}" in
  setup) cmd_setup ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  health) cmd_health ;;
  backup) cmd_backup ;;
  restore) cmd_restore "${2:-}" ;;
  preflight) preflight ;;
  *) echo "usage: $0 {setup|start|stop|health|backup|restore <dir>|preflight}"; exit 64 ;;
esac
