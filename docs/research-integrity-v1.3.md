# Research Integrity Release v1.3

This release implements every finding of the external software-engineering
review. It is a correctness release - temporal, statistical and portfolio
integrity - not an agent-count release, exactly as the review recommended.

## P0 findings and fixes

### 1. Candle sync and execution timing (the most dangerous operational bug)

**Finding:** the loop re-analysed the same 1-minute candle every 1.5 s
(~40 duplicate cycles per candle), and a queued order could be filled at
"next bar open" when that open was the same candle the signal came from -
a price that existed before the signal.

**Fix (`engine.py`, `agent_04_data_feed.py`, `agent_19_execution.py`):**
- every cycle fetches each symbol's bars ONCE and records the last bar's
  raw timestamp; a symbol's pipeline runs only when that timestamp was
  never processed before (candle guard). Each candle is analysed at most
  once. Counters `cycles_run` / `cycles_skipped` are exposed in
  `/api/state` under `candle_guard`.
- the timestamp index is never reset to a positional RangeIndex (the old
  `reset_index` made every candle carry the same id "N-1").
- every queued order carries `signal_ts`; execution refuses a fill when
  the current bar's timestamp equals the signal bar's - a fill can now
  only happen at a genuinely NEW candle's open.

### 2. Backtest was not actually non-blocking

**Finding:** `run_backtest()` held the engine `RLock` for the whole run,
so the live cycle and every `/api/state` snapshot froze until it finished.

**Fix (`engine.py`):** the backtest (and the new research suite) run on a
deep copy of the agents; the lock is taken only for the microseconds the
copy needs. Live trading and the dashboard stay responsive throughout.

### 3. Multi-asset backtest was not a shared portfolio

**Finding:** a fresh 100k portfolio per symbol meant no shared capital,
no cross-asset gross exposure, no simultaneous-margin constraints and no
correlation effects - three standalone accounts, not a portfolio.

**Fix (`agent_20_backtest.py`):** one shared `PortfolioAgent`, one risk
manager and one execution queue across ALL symbols, replayed on their
COMMON timestamp timeline (intersection). One equity point per timestamp.
Open positions are force-closed at the last bar with costs. The buy &
hold baseline is an equal-weight multi-asset portfolio WITH entry and
exit costs (the old baseline was frictionless).

## P1 findings and fixes

### 4. Mark-to-market before risk decisions

The old agent order (risk -> execution -> portfolio) let the risk manager
size decisions against cycle-N-1 prices. `run_cycle` now marks EVERY
position to market at the freshest closes BEFORE any pipeline runs
(`PortfolioAgent.mark_to_market`), so equity, VaR, the exposure cap and
the drawdown breaker all see the current bar.

### 5. The exposure cap could block risk reduction

`room = cap - gross; if room <= threshold: order = None` refused ANY
order - including de-risking ones - once gross exceeded the cap, locking
losses in. The risk manager now computes the expected gross exposure
AFTER the order; only exposure-INCREASING orders are capped (scaled to
the remaining room). Risk-reducing orders always pass.

### 6. Stop-loss was a close-based trigger, not a real stop

The stop was checked against the bar CLOSE only: candles that spiked
through the stop and closed back above it were never detected, and gaps
through the stop were invisible. Now the trigger uses the bar's
open/low/high, records whether the open gapped through the level, and
executes at the next new bar's open with `stop_slippage_mult` (default
2x) slippage - a triggered stop is a market order and pays the spread.

### 7. Equity curve sampling

The portfolio recorded a point per SYMBOL per cycle (3 duplicate-
timestamped points per bar) and metrics treated them as evenly spaced
returns. Equity is now recorded once per cycle (deduplicated on the
cycle key), after fills.

### 8. Annualization follows the instrument's calendar

The single factor `252*390/BarMinutes` assumed US equity sessions for
every asset: BTC volatility was understated by sqrt(525600/98280) ~ 2.31x
and FX by ~1.95x. `config.class_calendar` now carries per-class
trading-minutes-per-year (crypto 525,600; equity 98,280; fx 374,400 on
1-minute bars), exposed via `bars_per_year_for(symbol)`; mixed portfolios
use the conservative (smallest) factor since the equity curve lives on
the common timeline.

### 9. Trade metrics are net of commissions

`realized_pnl` and `commission` are stored separately and fees already
hit cash/equity, but win rate / profit factor were computed gross.
`compute_metrics` now nets fees per trade and reports `total_commission`.

### 10. Data quality gate

The old gate only dropped NaN/non-positive closes. It now validates OHLC
structure (high >= max(open,close), low <= min(open,close), high >= low),
repairs/count bad volume, deduplicates timestamps, detects a non-
monotonic index, REPORTS unexpected time gaps (sessions genuinely gap -
never silently dropped) and detects a stale last bar in live mode.
Findings surface via `ctx["data_quality"]` and the agent output.

## P2 findings and fixes

### 11. Research Validation Lab (`engine/research.py`, `/api/research`)

- **Ablation:** builds the system up family by family (baseline -> +
  momentum -> + reversion -> + flow -> full) with one shared portfolio,
  exposing which families add risk-adjusted value after costs - and which
  only add complexity.
- **Walk-forward:** contiguous out-of-sample folds, fresh portfolio per
  fold, chained OOS metrics.
- **Monte Carlo:** stationary block bootstrap over per-step returns ->
  drawdown/return distributions (p5/p50/p95).

### 12. Independent information sources

- **Sentiment agent reads real news** (`engine/data/newsfeed.py`): public
  Yahoo Finance RSS per symbol (no API keys, stdlib-only), cached with
  failure TTL, deterministic lexicon scoring. The price proxy remains
  only as an EXPLICITLY LABELLED fallback ("NOT real sentiment"); in
  replay/backtest news is excluded to avoid look-ahead leakage.
- **Session-anchored VWAP** (`indicators.vwap_session`): resets each
  calendar day, the traditional benchmark, instead of a rolling 30-bar
  window that mixed sessions.
- **Volatility analyst** is breakout-only: a squeeze no longer bets a
  direction from the mid-band side, and band-stretch no longer bets a
  rebound (that duplicated the mean-reversion analyst).
- **Momentum analyst:** Stochastic no longer injects a contrarian
  direction inside a momentum agent; it only trims strength at
  statistical extension.

## Tests

`backend/tests/test_engine_suite.py` grew from 30 to 52 tests, adding
coverage for: the candle guard, strict next-bar execution, intrabar stop
triggers (wick + gap), exposure-cap risk reduction, net-of-fee metrics,
per-class calendars, session VWAP, the hardened data-quality gate, the
shared-portfolio backtest, engine backtest isolation, ablation /
walk-forward / Monte Carlo, and the news sentiment agent (lexicon,
replay fallback, news-over-price precedence).

## API additions

- `POST /api/research` + `GET /api/research/status` (isolated, threaded).
- `/api/state` now includes `candle_guard` counters.

## Deliberately NOT done (per the review's own priority table)

- P3 "agent intelligence / adaptive optimization" - only after P0-P2
  prove the system's integrity.
- The reviewers' proposed architecture is adopted in spirit: research
  and live execution are now physically separated layers.
