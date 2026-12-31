"""Engine configuration, loaded from config/config.json (with defaults).

v1.3 (Research Integrity Release):
- per-asset-CLASS trading calendar for metric annualization. The old
  252*390 equity-session factor was applied to every symbol: on 1-minute
  bars BTC actually trades ~525,600 bars/year and FX ~374,400, so BTC
  volatility was understated by sqrt(525600/98280) ~ 2.31x and FX vol by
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
SEMANTICS_VERSION = ("v1.5.2-rc032-quarantine-idempotency-"
                     "attempt-conflict-truth-table-durable-evidence")

# v1.5.2-RC-02 (spec P1-03 8.3): the CLOSED enum of operational execution
# modes. source (what data we read) and execution_mode (how orders are
# processed) are DIFFERENT axes - a simulator run is never 'live', and
# real data can be used for research only.
EXECUTION_MODES = ("simulator", "replay", "paper", "live")
# v1.5.2-RC-02 (spec P1-04 9.2/9.6): the asset classes with a Session
# Calendar template and a cost contract. Any OTHER class (e.g. metal_spot
# for XAUUSD) is NOT SUPPORTED until a COMPLETE instrument definition is
# supplied in config.instruments - unknown values stay unknown, never
# inferred from the symbol name and never filled with an FX/equity default.
SUPPORTED_ASSET_CLASSES = ("crypto", "equity", "fx")
# Instrument-definition fields that MUST be explicitly provided (non-null)
# for an asset class outside SUPPORTED_ASSET_CLASSES (spec 9.2).
INSTRUMENT_REQUIRED_FIELDS = (
    "canonical_symbol", "provider_symbol", "asset_class", "venue",
    "quote_currency", "contract_multiplier", "tick_size", "price_precision",
    "quantity_min", "quantity_step", "quantity_precision", "commission_model",
    "spread_model", "slippage_model", "trading_timezone", "session_template",
    "daily_break", "weekly_open", "weekly_close", "holiday_calendar",
    "rollover_policy", "price_finality_policy", "price_side")


def _require_finite_positive(v, label):
    """v1.5.2-RC-03 (spec P1-07 9.2): the UNIFIED numeric validator for
    instrument fields - rejects bool (a Python int subtype that must
    never masquerade as a quantity), NaN/Infinity/-Infinity, non-numeric
    types and non-positive values."""
    import math as _math
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not _math.isfinite(float(v)) or float(v) <= 0:
        raise ValueError(f"{label} must be a positive finite number, "
                         f"got {v!r}")


def _require_nonneg_int(v, label):
    """v1.5.2-RC-03 (spec P1-07 9.3): precision fields are non-negative
    INTEGERS - bool is refused, floats/strings are refused."""
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{label} must be a non-negative integer, "
                         f"got {v!r}")


@dataclass
class EngineConfig:
    # "simulator" (offline fat-tailed prices) or "real" (public OHLCV via yfinance)
    source: str = "simulator"
    symbols: list = field(default_factory=lambda: ["BTC/USD", "AAPL", "EUR/USD"])
    initial_capital: float = 100000.0
    commission_bps: float = 5.0        # fallback cost when no class cost is defined
    slippage_bps: float = 2.0          # fallback cost when no class cost is defined
    spread_bps: float = 0.0            # fallback half-spread cost (bid/ask crossing)
    symbol_class: dict = field(default_factory=lambda: {
        "BTC/USD": "crypto", "AAPL": "equity", "EUR/USD": "fx"})
    # v1.6-dev2 (spec P0-04): the three cost channels are SEPARATE inputs:
    #   commission_bps - explicit broker fee, bps of notional per fill;
    #   spread_bps     - FULL quoted spread in bps; a fill crosses HALF of
    #                    it each way (bars carry LAST/mid, not bid/ask, so
    #                    the spread is an explicit ASSUMED input, never a
    #                    provider quote - see docs/DATA_SOURCES.md);
    #   slippage_bps   - execution impact beyond the spread.
    # Defaults below keep the pre-dev2 numeric behavior (spread 0) so old
    # runs remain reproducible; config/config.json declares the assumed
    # research values with their basis documented.
    class_costs: dict = field(default_factory=lambda: {
        # retail BTC taker fees are an order of magnitude above equity costs;
        # fx has no commission but a small spread. One global number lied.
        "crypto": {"commission_bps": 10.0, "slippage_bps": 4.0, "spread_bps": 0.0},
        "equity": {"commission_bps": 1.0, "slippage_bps": 2.0, "spread_bps": 0.0},
        "fx":     {"commission_bps": 0.0, "slippage_bps": 0.5, "spread_bps": 0.0},
    })
    # v1.6-dev2 (spec P0-04): every class cost is an ASSUMPTION, not a
    # provider quote - this note travels with the manifest so no default
    # is ever presented as the market's real cost. (Class constant, not a
    # dataclass field.)
    COST_BASIS = ("assumed research defaults - NOT provider quotes; "
                  "documented per source in docs/DATA_SOURCES.md")
    bar_minutes: float = 1.0           # bar frequency (metrics annualization)
    real_period: str = "5d"            # real-data window (was 1d = ~6.7h: no statistical value)
    real_interval: str = "1m"
    cycle_seconds: float = 1.5         # scheduler interval
    history_bars: int = 400            # rolling window fed to agents
    max_position_pct: float = 0.25     # max fraction of equity per symbol
    risk_per_trade: float = 0.01       # equity fraction lost at a 2-sigma stop
    gross_exposure_cap: float = 0.75   # max sum(|notional|) across all symbols / equity
    max_drawdown_pct: float = 0.10     # circuit breaker: trip at -10% from peak
    # ------------------------------------------------------------------
    # v1.6 (Handoff P1-02 / R4): the horizon-aware STOP MODEL.
    # All stop distances are PRICE RATIOS (a stop_dist of 0.01 = 1% of
    # the entry price). The previous behaviour tied the stop to ONE
    # bar's sigma (2*vol) even when the holding horizon spanned many
    # bars; the model is now explicit:
    # - stop_horizon_bars: the intended holding horizon H. The stop
    #   distance scales with H (independence-scaled sigma AND realized
    #   H-bar volatility are both measured; the CONSERVATIVE max wins).
    #   Default 1 = the exact v1.5 behaviour (final calibration values
    #   are a separate owner-approved hypothesis, not smuggled in).
    # - stop_vol_mult: the sigma multiplier (the old hardcoded 2.0).
    # - atr_stop_mult: ATR multiplier in ATR% of price (0 disables the
    #   ATR term - v1.5 default; ATR price units are converted to a
    #   ratio by dividing by the close before comparison).
    # - min_holding_bars: blocks ONLY the discretionary strategy-consensus
    #   exit/reversal while the position is younger than this many bars.
    #   It can NEVER block a stop-loss, circuit breaker, kill switch,
    #   manual close, forced liquidation or any risk-reducing path.
    #   Default 0 = disabled (v1.5 behaviour).
    stop_horizon_bars: int = 1
    stop_vol_mult: float = 2.0
    atr_stop_mult: float = 0.0
    min_holding_bars: int = 0
    # v1.7 (Gap Analysis v2 R4-04): the UPPER BOUND on the stop ratio -
    # a stop distance above this fraction of the entry price is a
    # REFUSED decision (stop_ratio_out_of_range), never a silently
    # clamped one. 0.5 is a deliberately generous financial bound: a
    # normal risk model produces single-digit-percent stops; anything
    # at half the entry price means the volatility inputs are broken.
    stop_ratio_max: float = 0.5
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
    # v1.6-dev2 (spec P0-1): PURGE/EMBARGO bars at split/fold boundaries.
    # A trade signalled near the end of one segment would still be live in
    # the next in production; the embargo removes those overlapping bars
    # from EVALUATION (indicator lookback into the past stays legal - it
    # is exactly what a live deployment would see). Defaults keep the
    # pre-dev2 behavior for reproducibility; config/config.json sets the
    # research values.
    oos_embargo_bars: int = 0
    wf_embargo_bars: int = 0
    # v1.5.2-RC-02 (spec P1-03): the EXPLICIT operational execution mode -
    # a closed enum (EXECUTION_MODES), validated AT LOAD. The engine cycle
    # derives ctx["execution_mode"] from THIS value; there is no hard-
    # coded "live" anywhere in the run path. Default = the safe simulator.
    execution_mode: str = "simulator"
    # v1.5.2-RC-02 (spec P1-03 8.3): 'live' needs an explicit enable key
    # that this batch deliberately does NOT ship by default - flipping
    # execution_mode to live without allow_live_execution=true is a loud
    # config error, never an implicit promotion of a simulation.
    allow_live_execution: bool = False
    # v1.5.2-RC-02 (spec P1-02 7.2): a risk-reducing order queued while
    # the session is closed is DEFERRED (never filled at a stale price).
    # v1.5.2-RC-03 (spec P1-05): expiry counts SESSIONS, not seconds - a
    # fixed 900s cap ended a deferred close during a weekend closure.
    # deferred_max_sessions = how many TRADABLE (session-open) evaluations
    # the deferred order may miss before it expires (default 1: valid
    # until the first tradable session; if it cannot execute there, it
    # expires at the NEXT one with an explicit record + alert).
    # deferred_order_ttl_sec is an OPTIONAL additional wall-clock hard cap
    # (None = session policy only; a value must be positive).
    deferred_max_sessions: int = 1
    deferred_order_ttl_sec: float = None
    # v1.5.2-RC-02 (spec P1-04 9.2): the Instrument Definition Contract.
    # One explicit record per instrument; unknown values stay None/
    # "unknown" - never inferred from the symbol name. Symbols of a class
    # outside SUPPORTED_ASSET_CLASSES (e.g. XAUUSD as metal_spot) are refused
    # AT LOAD unless a complete definition is present here.
    instruments: dict = field(default_factory=lambda: {
        "BTC/USD": {
            "canonical_symbol": "BTC/USD", "provider_symbol": {"yfinance": "BTC-USD"},
            "asset_class": "crypto", "venue": "aggregated_24_7", "quote_currency": "USD",
            "contract_multiplier": 1.0, "tick_size": 0.01, "price_precision": 2,
            "quantity_min": 1e-6, "quantity_step": 1e-6, "quantity_precision": 6,
            "commission_model": "class_costs.crypto (bps on notional)",
            "spread_model": "class_costs spread_bps/2 per side (ASSUMED - no real bid/ask feed; see docs/DATA_SOURCES.md)",
            "slippage_model": "bps of ref price (stop fills x stop_slippage_mult)",
            "trading_timezone": "UTC", "session_template": "crypto_24_7",
            "daily_break": "not_applicable (24/7 continuous trading)",
            "weekly_close": None, "weekly_open": None,
            "holiday_calendar": "not_applicable (24/7)",
            "rollover_policy": "not_applicable",
            "price_finality_policy": "simulator bars final by construction; "
                                     "real feed final by supersession",
            "price_side": "mid (simulated)"},
        "AAPL": {
            "canonical_symbol": "AAPL", "provider_symbol": {"yfinance": "AAPL"},
            "asset_class": "equity", "venue": "US_cash_session", "quote_currency": "USD",
            "contract_multiplier": 1.0, "tick_size": 0.01, "price_precision": 2,
            "quantity_min": 1.0, "quantity_step": 1.0, "quantity_precision": 0,
            "commission_model": "class_costs.equity (bps on notional)",
            "spread_model": "class_costs spread_bps/2 per side (ASSUMED - no real bid/ask feed; see docs/DATA_SOURCES.md)",
            "slippage_model": "bps of ref price (stop fills x stop_slippage_mult)",
            "trading_timezone": "America/New_York", "session_template": "equity_nyse_2024_2027",
            "daily_break": "not_applicable (continuous cash session)",
            "weekly_close": "Friday 16:00 America/New_York",
            "weekly_open": "Monday 09:30 America/New_York",
            "holiday_calendar": "static NYSE table, coverage 2024-01-01..2027-12-31",
            "rollover_policy": "not_applicable",
            "price_finality_policy": "real feed final by supersession",
            "price_side": "mid (simulated)"},
        "EUR/USD": {
            "canonical_symbol": "EUR/USD", "provider_symbol": {"yfinance": "EURUSD=X"},
            "asset_class": "fx", "venue": "interbank_24_5", "quote_currency": "USD",
            "contract_multiplier": 1.0, "tick_size": 0.00001, "price_precision": 5,
            "quantity_min": 1.0, "quantity_step": 1.0, "quantity_precision": 0,
            "commission_model": "class_costs.fx (0 bps commission, spread-based)",
            "spread_model": "class_costs spread_bps/2 per side (ASSUMED - no real bid/ask feed; see docs/DATA_SOURCES.md)",
            "slippage_model": "bps of ref price (stop fills x stop_slippage_mult)",
            "trading_timezone": "UTC", "session_template": "fx_24_5_utc",
            "daily_break": "not_applicable (24/5 continuous)",
            "weekly_close": "Friday 22:00 UTC",
            "weekly_open": "Sunday 22:00 UTC",
            "holiday_calendar": "none (24/5 UTC convention, no holiday table)",
            "rollover_policy": "not_applicable",
            "price_finality_policy": "real feed final by supersession",
            "price_side": "mid (simulated)"},
    })

    def instrument_for(self, symbol):
        """The instrument definition record for a symbol, or None.
        v1.5.2-RC-02 (spec 9.2): consumers must never guess an instrument
        spec from its name - an unknown instrument IS None (unsupported)."""
        ins = self.instruments.get(symbol)
        return dict(ins) if isinstance(ins, dict) else None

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
        # v1.6 (Handoff P1-02 / R4): the stop-model settings are load-time
        # validated - homogeneous units (price ratios), no negative or
        # unintentionally-zero horizons, no non-positive multipliers.
        import math as _m
        if isinstance(self.stop_horizon_bars, bool) or \
                not isinstance(self.stop_horizon_bars, int) or \
                self.stop_horizon_bars < 1:
            raise ValueError(
                f"stop_horizon_bars must be an integer >= 1 (bars), got "
                f"{self.stop_horizon_bars!r}")
        if isinstance(self.stop_vol_mult, bool) or \
                not isinstance(self.stop_vol_mult, (int, float)) or \
                not _m.isfinite(float(self.stop_vol_mult)) or \
                float(self.stop_vol_mult) <= 0:
            raise ValueError(
                f"stop_vol_mult must be a finite number > 0, got "
                f"{self.stop_vol_mult!r}")
        if isinstance(self.atr_stop_mult, bool) or \
                not isinstance(self.atr_stop_mult, (int, float)) or \
                not _m.isfinite(float(self.atr_stop_mult)) or \
                float(self.atr_stop_mult) < 0:
            raise ValueError(
                f"atr_stop_mult must be a finite number >= 0 "
                f"(0 = ATR term disabled), got {self.atr_stop_mult!r}")
        if isinstance(self.stop_ratio_max, bool) or \
                not isinstance(self.stop_ratio_max, (int, float)) or \
                not _m.isfinite(float(self.stop_ratio_max)) or \
                not (0.0 < float(self.stop_ratio_max) <= 0.5):
            raise ValueError(
                f"stop_ratio_max must be a finite ratio in (0, 0.5], got "
                f"{self.stop_ratio_max!r} (an upper bound outside this "
                "range cannot produce a valid stop price; the hard cap "
                "is 0.5 - half the entry price)")
        if isinstance(self.min_holding_bars, bool) or \
                not isinstance(self.min_holding_bars, int) or \
                self.min_holding_bars < 0:
            raise ValueError(
                f"min_holding_bars must be an integer >= 0 "
                f"(0 = disabled), got {self.min_holding_bars!r}")
        # v1.5.2-RC-02 (spec P1-03 8.3): the execution mode is a closed
        # enum validated AT LOAD - an unknown value refuses to start
        # (fail-closed), it is never mapped onto a permissive default.
        if self.execution_mode not in EXECUTION_MODES:
            raise ValueError(
                f"execution_mode must be one of {EXECUTION_MODES}, got "
                f"{self.execution_mode!r}")
        if self.execution_mode == "live" and not self.allow_live_execution:
            raise ValueError(
                "execution_mode='live' requires allow_live_execution=true "
                "- live enablement keys are NOT part of this batch (spec "
                "P1-03: paper/live readiness is not declared)")
        if self.execution_mode == "replay" and self.source == "real":
            # declared combination: real data replayed for research is
            # legitimate; nothing to enforce here beyond the record.
            pass
        # v1.5.2-RC-03 (spec P1-05): the deferred-order expiry policy -
        # None means the session policy governs alone; a wall-clock cap
        # is an ADDITIONAL bound and must be positive when present.
        if self.deferred_order_ttl_sec is not None:
            import math as _math
            if isinstance(self.deferred_order_ttl_sec, bool) or \
                    not isinstance(self.deferred_order_ttl_sec, (int, float)) or \
                    not _math.isfinite(float(self.deferred_order_ttl_sec)) or \
                    float(self.deferred_order_ttl_sec) <= 0:
                raise ValueError(
                    f"deferred_order_ttl_sec must be None or a positive "
                    f"number, got {self.deferred_order_ttl_sec!r}")
        if isinstance(self.deferred_max_sessions, bool) or \
                not isinstance(self.deferred_max_sessions, int) or \
                self.deferred_max_sessions < 1:
            raise ValueError(
                f"deferred_max_sessions must be a positive integer, got "
                f"{self.deferred_max_sessions!r}")
        # v1.5.2-RC-02 (spec P1-04 9.2/9.6 + RC16): instrument-definition
        # validation. A symbol of a SUPPORTED class with no explicit
        # definition keeps the documented generic contract (its class
        # template exists); a symbol of ANY OTHER class (e.g. XAUUSD as
        # metal_spot) is refused AT LOAD unless a COMPLETE instrument
        # definition is present - unknown stays unsupported, loudly.
        if not isinstance(self.instruments, dict):
            raise ValueError("instruments must be a dict")
        for sym in self.symbols:
            cls = (self.symbol_class.get(sym) or "").lower()
            if not cls:
                # an UNDECLARED class is the documented conservative case:
                # it keeps calendar_trust=unknown at runtime (fail-closed
                # entries, spec 9.1) - it is not a config error.
                continue
            if cls in SUPPORTED_ASSET_CLASSES:
                continue
            ins = self.instruments.get(sym)
            if not isinstance(ins, dict):
                raise ValueError(
                    f"{sym}: asset class {cls!r} is NOT supported - a "
                    "complete instrument definition (config.instruments) "
                    "is required before this symbol can be declared "
                    "supported (spec P1-04/RC16; never inferred from the "
                    "symbol name)")
            missing = [k for k in INSTRUMENT_REQUIRED_FIELDS
                       if ins.get(k) in (None, "", "unknown")]
            if missing:
                raise ValueError(
                    f"{sym}: incomplete instrument definition - missing "
                    f"fields: {', '.join(missing)} (spec 9.2: unknown "
                    "values stay unknown; no FX/equity defaults)")
            if (ins.get("asset_class") or "").lower() != cls:
                raise ValueError(
                    f"{sym}: instrument asset_class {ins.get('asset_class')!r} "
                    f"does not match symbol_class {cls!r}")
        # every DEFINED instrument must be internally consistent
        # v1.5.2-RC-03 (spec P1-07 9.2/9.3): the UNIFIED numeric contract -
        # isfinite everywhere, bool refused, precisions are non-negative
        # integers, and quantity_min must be consistent with quantity_step.
        for sym, ins in self.instruments.items():
            if not isinstance(ins, dict):
                raise ValueError(f"instruments[{sym}] must be a dict")
            for k in ("tick_size", "quantity_min", "quantity_step",
                      "contract_multiplier"):
                v = ins.get(k)
                if v is not None:
                    _require_finite_positive(
                        v, f"instruments[{sym}].{k}")
            for k in ("price_precision", "quantity_precision"):
                v = ins.get(k)
                if v is not None:
                    _require_nonneg_int(v, f"instruments[{sym}].{k}")
            qmin, qstep = ins.get("quantity_min"), ins.get("quantity_step")
            if qmin is not None and qstep is not None:
                ratio = float(qmin) / float(qstep)
                if abs(ratio - round(ratio)) > 1e-9:
                    raise ValueError(
                        f"instruments[{sym}]: quantity_min {qmin!r} is not "
                        "an integer multiple of quantity_step "
                        f"{qstep!r} (spec P1-07: quantity consistency)")
            # v1.5.2-RC-03.1 (spec RC031-P0-04 6.2): PATH A - the accounting
            # decision is DECLARED. The shipped accounting model is a
            # CASH-SPOT model with contract_multiplier = 1.0 everywhere:
            # the multiplier is consumed consistently by the valuation and
            # the exposure (qty * price * 1.0), but a DERIVATIVE-style
            # accounting model (margin/cash-movement/fee-basis/PnL per
            # contract) is NOT implemented in this batch, so an instrument
            # declared with any other multiplier is REFUSED AT LOAD with an
            # explicit message instead of running half-applied arithmetic
            # (spec 6.4/T37: refusing is the safe minimum; no silent
            # fallback to 1.0 - T41).
            m = ins.get("contract_multiplier")
            if m is not None and float(m) != 1.0:
                raise ValueError(
                    f"instruments[{sym}]: contract_multiplier {m!r} is "
                    "refused (RC-03.1 P0-04 PATH A): the shipped accounting "
                    "model is cash-spot with multiplier 1.0 only - a "
                    "derivative-margin accounting model is declared future "
                    "work, so an instrument with a non-1 multiplier is "
                    "refused at load instead of being mis-accounted")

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
        """(commission_bps, slippage_bps) for a symbol via its asset class.
        v1.4: both are scaled by cost_multiplier (the Cost Stress sweep
        sets 1.5 / 2.0).

        v1.5.2-RC-03 (spec P1-07 9.3): a DECLARED asset class with no
        explicit cost model is a LOUD error - the generic fallback must
        never silently price an instrument whose class has no cost
        contract (an unsupported instrument priced with generic costs is
        a hidden assumption). The global commission_bps/slippage_bps
        fallback applies ONLY to symbols with NO declared class (the
        documented research/undeclared path)."""
        d = self.cost_detail_for(symbol)
        return (d["commission_bps"], d["slippage_bps"])

    def cost_detail_for(self, symbol):
        """v1.6-dev2 (spec P0-04): the FULL cost contract as one dict -
        commission, spread and slippage kept SEPARATE (a fill crosses half
        the spread each way; slippage is impact on top of it), all scaled
        by cost_multiplier, plus the declared BASIS so no assumed number
        can masquerade as a provider quote. cost_for() is retained as the
        (commission, slippage) 2-tuple for existing callers."""
        cls = self.symbol_class.get(symbol, "")
        costs = self.class_costs.get(cls) or {}
        if cls and not costs:
            raise ValueError(
                f"{symbol}: asset class {cls!r} has no cost model in "
                "class_costs - refusing generic fallback costs for a "
                "declared class (spec P1-07: no implicit cost assumptions)")
        m = max(float(getattr(self, "cost_multiplier", 1.0)), 0.0)
        return {
            "commission_bps": float(costs.get("commission_bps",
                                              self.commission_bps)) * m,
            "spread_bps": float(costs.get("spread_bps",
                                          self.spread_bps)) * m,
            "slippage_bps": float(costs.get("slippage_bps",
                                            self.slippage_bps)) * m,
            "basis": self.COST_BASIS,
        }

    def contract_multiplier_for(self, symbol):
        """v1.5.2-RC-03 (spec P1-07 9.3): the CONTRACT MULTIPLIER is a
        first-class valuation input - the portfolio and the risk
        computations consume it, they do not merely store it. An
        instrument without a definition or multiplier defaults to 1.0
        (the declared spot contract)."""
        ins = self.instruments.get(symbol)
        v = ins.get("contract_multiplier") if isinstance(ins, dict) else None
        if v is None:
            return 1.0
        _require_finite_positive(v, f"instruments[{symbol}].contract_multiplier")
        return float(v)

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
