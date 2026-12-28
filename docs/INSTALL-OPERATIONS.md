# Installation & Operations Guide — 21 Agents Trading Lab (v1.6)

One lab, one local machine: a research/paper trading environment. It is
NOT a live trading platform and never sends orders to a broker.

---

## 1. Requirements

| Component | Version | Needed for |
|---|---|---|
| Python | 3.10+ (verified 3.12) | backend |
| Node.js | 18+ (verified 24) | dashboard |
| npm | 9+ | dashboard install |
| Internet | — | NOT needed for `source=simulator`; needed only for `source=real` (market data via yfinance) and the real-news feed |

## 2. One-command operations

Linux / macOS (`scripts/lab.sh`):

```bash
./scripts/lab.sh setup      # venv + pip install -r requirements-lock.txt + npm ci + next build
./scripts/lab.sh start      # preflight (deps, config, ports, storage) -> backend + frontend
./scripts/lab.sh health     # derived backend status + frontend check (exit 1 if down)
./scripts/lab.sh stop       # SIGTERM -> graceful checkpoint -> exit (kills the real listener)
./scripts/lab.sh backup     # timestamped state backup (engine + paper), keeps newest 10
./scripts/lab.sh restore backups/state-<timestamp>
```

Windows 10+ (`scripts/lab.ps1`, PowerShell):

```powershell
.\scripts\lab.ps1 setup
.\scripts\lab.ps1 start
.\scripts\lab.ps1 health
.\scripts\lab.ps1 stop
.\scripts\lab.ps1 backup
.\scripts\lab.ps1 restore backups\state-<timestamp>
```

After `start`:
- Dashboard: http://127.0.0.1:3000
- API: http://127.0.0.1:8000 (docs at `/docs`)
- Health: `curl http://127.0.0.1:8000/api/health`

The stop command sends SIGTERM (Ctrl+C-equivalent): the scheduler
stops, the engine writes a final checkpoint, the paper account is
saved. A restart resumes from the last committed state — old paper
orders are cancelled, never re-executed.

## 3. What the preflight checks

`lab.sh start` / `lab.ps1 start` refuse to run with a practical message
when: Python or Node are missing, backend deps are not installed, the
config file is missing or invalid, port 8000/3000 is already in use,
or the storage directory is not writable.

## 4. Configuration

Everything lives in `config/config.json`. The engine prints
`ignoring unknown keys: paper` at startup — this is EXPECTED: the
`paper` block is owned by the paper layer (Developer 3) and read by
`backend/paper/settings.py`, not by the engine config.

Paper block (defaults shown):

```json
"paper": {
  "enabled": true,
  "initial_cash": 100000.0,
  "max_position_pct": 0.25,
  "gross_exposure_cap": 0.75,
  "max_price_age_sec": 120.0,
  "order_ttl_sec": 900.0,
  "max_orders_per_session": 200,
  "state_path": "state/paper_state.json"
}
```

Unknown keys in the `paper` block are a loud config error.

## 5. Security model (local-first)

- The API binds **127.0.0.1** by default. Exposing any non-loopback
  host WITHOUT an `api_key` is a **refused startup** (both in
  `run.py` and in the API factory).
- To access the lab from another machine: set a strong `api_key`,
  change `api_host`, restart — then enter the key in the dashboard
  (top-right key field; it is kept in the browser session, never
  baked into the JavaScript bundle). Prefer an SSH tunnel over
  opening ports.
- CORS allows only the configured dashboard origins.
- No secrets in `NEXT_PUBLIC_*` (verified: the frontend ships zero
  `NEXT_PUBLIC_` values).
- Logs (`logs/backend.log`, 10 MB x 5 rotating) never contain API
  keys — the key is only compared, never logged.
- State files (`backend/state/`) contain portfolio/paper data — treat
  them as private; `backup`/`restore` copy them locally.

## 6. Logs and rotation

- `logs/backend.log` — rotating operator log (10 MB, 5 backups).
- `logs/backend-console.log`, `logs/frontend-console.log` — console
  output of the two services (overwritten per start).

## 7. Update / rollback (with state preserved)

Update:
```bash
./scripts/lab.sh stop
./scripts/lab.sh backup            # safety net before touching code
git pull --ff-only
./scripts/lab.sh setup             # reinstall pinned deps + rebuild
./scripts/lab.sh start
```

Rollback to a previous release, keeping the current state:
```bash
./scripts/lab.sh stop
./scripts/lab.sh backup
git checkout <previous-tag-or-sha>
./scripts/lab.sh setup
./scripts/lab.sh start             # state files are forward-checked by
                                   # schema version; a mismatch triggers
                                   # SAFE mode (engine) / refused restore
                                   # (paper) instead of silent corruption
```

To roll back the STATE as well: `./scripts/lab.sh restore backups/state-<ts>`.

Note: engine state carries a semantics version; mixing a state file
from an older semantics with a newer engine puts the engine in SAFE
mode until an operator clears it explicitly (POST /api/safe_mode/clear)
— that is intentional.

## 8. Internet requirements (honest)

- `source=simulator`: fully offline (fat-tailed synthetic prices).
- `source=real`: needs internet (yfinance OHLCV). If the real feed
  fails there is NO silent simulator fallback (hard error unless
  `allow_simulator_fallback=true`).
- Real-news sentiment feed: needs internet.

## 9. Reproducible installs

- Backend: `requirements-lock.txt` (exact pins, verified on 3.12).
- Frontend: `package-lock.json` + `npm ci` (never `npm install`).

## 10. The user journey, reproducible

`./scripts/journey_check.sh` runs the full P0-1 journey (clean deps
check -> start -> health -> simulator data -> backtest with run
identity -> paper order fill -> graceful stop -> restart -> paper +
gine state restored -> replay idempotency) and writes a timestamped
evidence table under `docs/evidence/JOURNEY-*.md`.
