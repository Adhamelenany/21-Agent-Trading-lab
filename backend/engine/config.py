"""Engine configuration, loaded from config/config.json (with defaults).

v1.3 (Research Integrity Release):
- per-asset-CLASS trading calendar for metric annualization. The old
  252*390 equity-session factor was applied to every symbol: on 1-minute
  bars BTC actually trades ~525,600 bars/year and FX ~374,400, so BTC
  volatility was understated by sqrt(525600/98280) ~ 2.31x and FX by
  ~1.95x. Annualization now follows the instrument's own calendar.
- stop-order slippage multiplier: a stop that triggers intrabar becomes
  a market order and pays the spread - flat slippage on stop fills
  flattered the risk model.
- news feed settings for the real-news sentiment agent (independent
  information source, no longer a second momentum reading).

v1.5 (spec 4.4/5.3/6.4/6.5/5.7):
- safety gates: min_families_agree (family quorum before any new entry),
  conflict thresholds with an explicit size factor at medium conflict;
- explicit source policy: allow_simulator_fallback must be true to permit
  the old silent real->simulator fallback; the default is a hard failure;
- regime_hold_bars: regime hysteresis (6.4);
- target_vol REMOVED (6.5): it had no consumer, so it only implied a
  volatility control that did not exist;
- local-safe API defaults: api_host 127.0.0.1, restricted CORS (5.7).

v1.5.1 (spec P0-03/P1-02/P1-04/P0-08):
- gate settings are validated AT LOAD (__post_init__): an unknown
  conflict level or a non-positive quorum is a LOUD config error;
- dq_recovery_bars: explicit DQ recovery after consecutive clean bars;
- max_stale_bars: event-clock alignment staleness limit;
- scheduler_fault_tolerance: supervisor fault-latch threshold.
"""
import json
import os
from dataclasses import dataclass, field, fields as dataclass_fields

# Bumped whenever execution/stop/liquidation semantics change, so results
# produced by different engines are never compared silently (spec 12).
# v1.5.2 (spec P0-13, Option B): the event-clock as-of separation, the
# future-signal fill guard, the fill-provenance contract and the calendar
# entry gate CHANGE fill eligibility - v1.5.1 results are NOT comparable
# under one semantics id. The v1.5.1 state migration is explicit
# (engine.PREV_SEMANTICS): positions/ledger preserved, pending orders
# cancelled (they predate the provenance contract).
SEMANTICS_VERSION = ("v1.5.2-integrity-closure-evt-v2-identity-watermark-"
                     "failclosed-calendar-transactional-commit")


@dataclass
class EngineConfig:
    # "simulator" (offline fat-tailed prices) or "real" (public OHLCV via yfinance)
    source: str = "simulator"
    symbols: list = field(default_factory=lambda: ["BTC/USD", "AAPL", "EUR/USD"])
    initial_capital: float = 100000.0
    commission_bps: float = 5.0        # fallback cost when no class cost is defined
    slippage_bps: float = 2.0          # fallback cost when no class cost is defined
    symbol_class: dict = field(default_factory=lambda: {
        "BTC/USD": "crypto", "AAPL": "equity", "EUR/USD": "fx"})
    class_costs: dict = field(default_factory=lambda: {
        # retail BTC taker fees are an order of magnitude above equity costs;
        # fx has no commission but a small spread. One global number lied.
        "crypto": {"commission_bps": 10.0, "slippage_bps": 4.0},
        "equity": {"commission_bps": 1.0, "slippage_bps": 2.0},
        "fx":     {"commission_bps": 0.0, "slippage_bps": 0.5},
    })
    bar_minutes: float = 1.0           # bar frequency (metrics annualization)
    real_period: str = "5d"            # real-data window (was 1d = ~6.7h: no statistical value)
    real_interval: str = "1m"
    cycle_seconds: float = 1.5         # scheduler interval
    history_bars: int = 400            # rolling window fed to agents
    max_position_pct: float = 0.25     # max fraction of equity per symbol
    risk_per_trade: float = 0.01       # equity fraction lost at a 2-sigma stop
    gross_exposure_cap: float = 0.75   # max sum(|notional|) across all symbols / equity
    max_drawdown_pct: float = 0.10     # circuit breaker: trip at -10% from peak
    # v1.5 (spec 4.4) safety gates on NEW entries:
    min_families_agree: int = 2        # family quorum before any new entry
    conflict_block_level: str = "high"      # conflict level that blocks new entries
    conflict_size_factor: float = 0.5       # size multiplier at medium conflict
    # v1.5 (spec 5.3) explicit source policy: a missing real feed is a hard
    # error unless this is set; any fallback is announced in bar_meta.
    allow_simulator_fallback: bool = False
    # v1.5 (spec 6.4) regime hysteresis: a new label must persist this many
    # consecutive classifications before the regime switches.
    regime_hold_bars: int = 2
    # v1.5.1 (spec P1-02): a blocked/degraded data-quality state recovers
    # one severity level only after this many CONSECUTIVE clean bars.
    dq_recovery_bars: int = 20
    # v1.5.1 (spec P1-04): event-clock alignment staleness limit - a symbol
    # whose last available bar is older than this many timeline bars is
    # UNAVAILABLE for the step (never marked with a stale price).
    max_stale_bars: int = 5
    # v1.5.1 (spec P0-08): consecutive scheduler exceptions tolerated by the
    # supervisor before the fault latch degrades the engine (no entries).
    scheduler_fault_tolerance: int = 3
    # v1.5.2 (spec 5.5): FIXED UTC anchor for the simulator's timestamps.
    # None (default) = wall clock (live operation). A fixed anchor makes
    # two runs byte-identical - the deterministic smoke replay (T145).
    sim_anchor: str = None
    # v1.5.2 (spec 5.5): the DECLARED clock the DQ freshness/session
    # assessment judges against. None = wall clock (live). A deterministic
    # run sets BOTH anchors (sim + DQ clock) and discloses that in its
    # artifact - a fixed market timeline judged by wall clock would
    # misreport every bar as stale.
    dq_time_anchor: str = None
    # v1.5 (spec 5.7) local-safe API defaults.
    api_host: str = "127.0.0.1"
    cors_origins: list = field(default_factory=lambda: ["http://localhost:3000"])
    api_key: str = None                # if set, POST endpoints need X-API-Key header
    persist_path: str = ""             # e.g. "state/state.json"; empty = no persistence
    sim_start_prices: dict = field(default_factory=lambda: {
        "BTC/USD": 64000.0, "AAPL": 225.0, "EUR/USD": 1.08})
    real_symbol_map: dict = field(default_factory=lambda: {
        "BTC/USD": "BTC-USD", "AAPL": "AAPL", "EUR/USD": "EURUSD=X"})
    # v1.3: stop fills are market orders after an intrabar trigger; they
    # pay the spread on top of normal slippage.
    stop_slippage_mult: float = 2.0
    # v1.3: real-news feed for the sentiment agent.
    news_refresh_seconds: float = 300.0
    news_max_headlines: int = 15
    # v1.3: trading minutes per YEAR per asset class. Annualization must
    # follow the instrument's calendar, not the equity session.
    class_calendar: dict = field(default_factory=lambda: {
        "crypto": 365 * 24 * 60,        # 525,600 1-min bars/year (24/7)
        "equity": 252 * 390,            # 98,280 (US cash session)
        "fx":     24 * 5 * 60 * 52,     # 374,400 (24/5)
    })
    # v1.4 (review Table 7 - Cost Stress): multiplier applied to every
    # commission/slippage. The research lab sweeps 1x / 1.5x / 2x to show
    # whether the strategy survives realistic or worse execution costs.
    cost_multiplier: float = 1.0
    # v1.4 (review Section 9.1): what the volume column MEANS per asset
    # class - treating tick volume as base volume misleads flow analysis.
    class_volume_type: dict = field(default_factory=lambda: {
        "crypto": "base_volume", "equity": "base_volume", "fx": "tick_volume"})
    # v1.4 (API-surface merge): validation knobs. backtest_modes lists the
    # modes POST /api/backtest runs when the request body omits them
    # (non-replay modes map onto the Research Validation Lab); wf_folds /
    # mc_paths / mc_block parameterize the walk-forward and Monte Carlo runs.
    backtest_modes: list = field(default_factory=lambda: ["replay"])
    wf_folds: int = 4
    mc_paths: int = 1000
    mc_block: int = 20

    def __post_init__(self):
        """v1.5.1 (spec P0-03): gate settings are validated AT LOAD TIME,
        not discovered mid-incident. An unknown conflict level or a
        non-positive quorum must fail fast with an explicit message."""
        if self.conflict_block_level not in ("low", "medium", "high"):
            raise ValueError(
                f"conflict_block_level must be low|medium|high, got "
                f"{self.conflict_block_level!r}")
        if not isinstance(self.min_families_agree, int) or self.min_families_agree < 1:
            raise ValueError(
                f"min_families_agree must be a positive integer, got "
                f"{self.min_families_agree!r}")
        if self.source not in ("simulator", "real"):
            raise ValueError(
                f"source must be 'simulator' or 'real', got {self.source!r}")

    @property
    def bars_per_year(self):
        """DEFAULT annualization base (equity calendar) for backward
        compatibility. New code should use bars_per_year_for(symbol) or
        bars_per_year_portfolio() - a single factor across BTC/equity/FX
        misstated BTC vol by ~2.31x and FX vol by ~1.95x."""
        minutes_per_day = 390.0 / max(self.bar_minutes, 1e-9)
        return 252.0 * minutes_per_day

    def bars_per_year_for(self, symbol):
        """Annualization base for ONE symbol, from its asset class calendar."""
        mpy = float(self.class_calendar.get(
            self.symbol_class.get(symbol, ""), 252 * 390))
        return mpy / max(self.bar_minutes, 1e-9)

    def bars_per_year_portfolio(self, symbols=None):
        """Annualization base for a MIXED portfolio. The equity curve is
        sampled on the COMMON timeline of all symbols (the intersection of
        their sessions), so the most conservative (smallest) per-symbol
        factor is the honest one."""
        syms = list(symbols) if symbols else list(self.symbols)
        vals = [self.bars_per_year_for(s) for s in syms]
        return float(min(vals)) if vals else self.bars_per_year

    def cost_for(self, symbol):
        """(commission_bps, slippage_bps) for a symbol via its asset class,
        falling back to the global commission_bps / slippage_bps. v1.4: both
        are scaled by cost_multiplier (the Cost Stress sweep sets 1.5 / 2.0)."""
        costs = self.class_costs.get(self.symbol_class.get(symbol, "")) or {}
        m = max(float(getattr(self, "cost_multiplier", 1.0)), 0.0)
        return (float(costs.get("commission_bps", self.commission_bps)) * m,
                float(costs.get("slippage_bps", self.slippage_bps)) * m)

    def volume_type_for(self, symbol):
        """What the volume column means for this symbol (base vs tick volume)."""
        return self.class_volume_type.get(self.symbol_class.get(symbol, ""), "unknown")

    @staticmethod
    def load(path=None):
        candidates = [
            path,
            os.environ.get("QENGINE_CONFIG"),
            os.path.join(os.path.dirname(__file__), "..", "..", "config", "config.json"),
        ]
        for c in candidates:
            if c and os.path.exists(c):
                with open(c) as f:
                    data = json.load(f)
                # v1.4: unknown keys in the config file must never crash the
                # engine (a stale extra key from an older deployment used to
                # raise TypeError before any cycle could run). They are
                # dropped loudly - printed, not silently swallowed.
                known = {f.name for f in dataclass_fields(EngineConfig)}
                unknown = sorted(set(data) - known)
                if unknown:
                    print(f"[config] ignoring unknown keys: {', '.join(unknown)}")
                # v1.5.1 (spec P0-03): __post_init__ validates the safety
                # gates - a bad value is a LOUD config error, not a
                # silently weaker gate.
                return EngineConfig(**{k: v for k, v in data.items()
                                       if k in known})
        return EngineConfig()
