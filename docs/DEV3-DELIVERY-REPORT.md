# Developer 3 Delivery Report — Product, Integration, Operations & Paper Trading (v1.6)

Branch: `work/dev3-product-operations` (from `main @ f8a51fd`)
Scope: spec `03_Developer_Product_Operations_Paper.md` (P0-1, P0-2,
P0-3, P1-1, P1-2, P1-3). No engine files (`engine.py`, `contracts.py`,
`agent_05_data_quality.py`, research) were modified.

## 1. Changed / added files

| Area | Files |
|---|---|
| Paper layer (new) | `backend/paper/{__init__,broker,adapter,settings}.py` |
| API | `backend/api/server.py` (error envelope, strict validation, run tracker, paper endpoints, exposure guard) |
| Entry point | `backend/run.py` (rotating logs, startup guard, uvicorn graceful shutdown fix) |
| Frontend | `frontend/lib/api.js`, `app/page.js`, `components/{OpsPanel,PaperPanel,BacktestPanel}.js`, `app/globals.css` |
| Operations (new) | `scripts/lab.sh`, `scripts/lab.ps1`, `scripts/journey_check.sh` |
| Lockfiles (new) | `requirements-lock.txt`, `frontend/package-lock.json` |
| Config | `config/config.json` (+ documented `paper` block) |
| Tests (new) | `backend/tests/test_dev3_paper.py` (16), `backend/tests/test_dev3_api_contract.py` (15) |
| Docs (new) | `INSTALL-OPERATIONS.md`, `API-CONTRACT.md`, `PAPER-TRADING-REPORT.md`, `openapi-v1.6.json`, `evidence/JOURNEY-*.md`, this report |
| Docs (updated) | `README.md`, `.gitignore` |

## 2. P0-1 — Usage journey from a clean install

Verified end-to-end and REPRODUCIBLE: `./scripts/journey_check.sh`
writes a timestamped evidence table (14 steps: deps, lockfiles, config
validity, start, derived health, simulator candles/agents/portfolio,
backtest completion with run identity, paper order fill, graceful
stop, restart, paper + engine state restored, replay idempotency).
Latest run: **14/14 PASS** — `docs/evidence/JOURNEY-20261228-153533.md`.

Notable operational bug found and fixed during the journey: `run.py`
replaced uvicorn's own SIGTERM handler, so a stop signal froze the
scheduler but never stopped the server. `main()` now runs uvicorn as a
`Server` object and the handler sets `should_exit` — SIGTERM drains
requests, saves the paper state and writes the final engine checkpoint.

## 3. P0-2 — API contract & failure handling

- Unified error envelope on every refusal (`{detail, error:{code,
  reason, message}}`), backward compatible with the old consumers.
- Strict validation: cycles 1..500 and bars 100..5000 are enforced
  with 400 + allowed range (no silent clamping); unknown sources and
  research modes keep the 400-with-descriptions contract.
- Run identity: every backtest/research run gets `run_id`, an explicit
  state machine (`running|busy|completed|failed`), start/finish
  timestamps and config identity (bars, modes, semantics version,
  execution mode, source). The status payload wraps the result with
  its sample identity — an old result can no longer be presented as
  the outcome of a new run. Conflicting starts are refused (`busy`).
- Frontend: 10 s request timeouts, unified error rendering, busy
  states surfaced.
- Integration tests pin the contract against the real FastAPI app
  (`test_dev3_api_contract.py`) + OpenAPI snapshot `openapi-v1.6.json`.

## 4. P0-3 — Operational truth on the dashboard

New `OpsPanel` renders ONLY real API fields:
- data source + execution mode (never a misleading label);
- per-symbol committed finality (tri-state), last final bar time;
- market session state SEPARATE from data staleness (closed-vs-stale
  and calendar-unknown are distinct rows);
- DQ severity + reason codes per symbol;
- quarantine counters + last rejection reasons;
- health status with reason-code chips (healthy/degraded/critical);
- circuit breaker, `durable_commit_pending`, SAFE mode banner;
- agent counts success/abstain/error/skipped (abstain never rendered
  as neutral success);
- empty/unknown values render as "unknown", never as 0.
BacktestPanel labels results with run id, start time, sample size and
semantics version.

## 5. P1-1 — Paper trading (isolated)

Full report: `PAPER-TRADING-REPORT.md`. In short: independent virtual
account; documented order cycle with explicit reason codes; ASSUMED
costs labelled on every fill; unique ids + client-order-id
idempotency (verified across a restart, live); atomic schema-versioned
persistence; restore cancels (never re-executes) queued orders;
ledger-based reconciliation with breach blocking entries only; kill
switch preserving risk-reduction; stale/non-final data can never
produce an entry fill; session order budget; exportable audit log;
three independent no-broker proofs (AST import scan, adapter registry
gate, contract). The dashboard paper panel carries the permanent
"virtual only" banner.

## 6. P1-2 — Local security & operations

- Non-loopback binding without `api_key` = REFUSED STARTUP (API
  factory + run.py, tested).
- CORS restricted to configured origins; loopback default kept.
- Zero secrets in the frontend bundle: no `NEXT_PUBLIC_*` values ship;
  the optional key is entered at runtime and kept in sessionStorage.
- Rotating operator log (10 MB x 5) that never contains keys; console
  logs per service.
- Graceful stop with final checkpoint (engine) + paper save; verified
  by the journey (restart restore steps).
- Documented state backup/restore/rotation (retention 10) and update /
  rollback with state preservation (`INSTALL-OPERATIONS.md` §7).
- Internet boundaries documented: simulator is fully offline; real
  feed + news need internet; no silent fallback.

## 7. P1-3 — Packaging Windows/Linux

- `scripts/lab.sh` (Linux/macOS) and `scripts/lab.ps1` (Windows 10+):
  setup / start / stop / health / backup / restore (+ preflight).
- Reproducible installs: `requirements-lock.txt` (verified pins on
  Python 3.12) and `frontend/package-lock.json` (`npm ci`).
- Preflight: python, node, deps, config validity, both ports, storage
  writability — practical errors with the action to take.
- Logs with rotation and size caps; no sensitive data in logs.
- Restart-after-crash behavior covered by the journey (graceful stop
  + restart + restore, and paper non-re-execution proof).

## 8. Acceptance criteria

- [x] Documented clean run from scratch on Linux (this environment,
  `scripts/journey_check.sh` 14/14) + Windows path via `lab.ps1`
  (same commands; PowerShell port ships untested on a Windows machine
  — needs one run on the user's Windows box).
- [x] Backend/frontend start, stop, restart without ambiguous manual
  steps (unified commands).
- [x] Every core UI element bound to a real API contract + covered by
  integration tests.
- [x] Errors / loading / missing data / stale results are distinct
  and labeled.
- [x] Dashboard shows source, finality, DQ, health, quarantine,
  breaker, safe mode.
- [x] Backtest/Research show run state, sample, costs and never
  present an old result as new.
- [x] Paper trading separate from simulator & live: persistence,
  restore, idempotency, reconciliation, audit, kill switch.
- [x] Tests prove paper never contacts a broker (3 proofs).
- [x] No secrets in frontend; sensitive ops protected; CORS + local
  binding enforced.
- [x] Evidence of clean install, research cycle, stop/restart/restore
  (`docs/evidence/JOURNEY-*.md`).
- [x] No live orders, no live-trading claims anywhere.

## 9. Test results

- New Dev3 suites: **31/31 passed** (`test_dev3_paper.py` 16,
  `test_dev3_api_contract.py` 15).
- Frontend: `npm ci` + `next build` pass; bundle contains no secrets.
- Full backend suite on this machine: 441 passed / 18 failed. **The
  same 18 tests fail IDENTICALLY on the untouched baseline `f8a51fd`**
  (verified by stashing all Dev3 changes and re-running): they are
  pre-existing, wall-clock/session/DST-dependent engine tests
  (e.g. "weekend close must not be stale"), not Dev3 regressions. On
  the project owner's machine the same suite reports 428/428 per the
  RC-03.2 evidence; the delta is environmental.

## 10. Deferred features (P2 — explicitly out of scope, per spec)

Not started, per the spec's instruction that they need a separate
design, security scope, tests and explicit owner approval:
1. AI Assistant (text/voice), 2. Natural-language Strategy Builder,
3. MCP integration (ChatGPT/Claude), 4. Android/native client,
5. Subscriptions / licensing / activation codes.

## 11. Notes for Developer 1 / 2 (coordination, spec §8)

- The engine emits `[config] ignoring unknown keys: paper` at startup
  by design of the engine's own loader — the `paper` block is read by
  the Dev3 layer (`backend/paper/settings.py`). If Dev1 prefers, a
  whitelist entry would silence the message; not required for
  function.
- No engine/research files were touched; the paper layer consumes
  only public engine surfaces (`agents["data_feed"].frames`,
  `last_final_ts`, config tables).
- If the engine later wants to ROUTE its own signals into paper
  execution, the adapter contract (`backend/paper/adapter.py`) is the
  intended integration point (via a small PR + documented contract).
