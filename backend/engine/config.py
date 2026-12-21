"""Engine configuration, loaded from config/config.json (with defaults).

v1.2: per-asset-class trading costs (crypto/equity/fx - a single global
commission was wrong three ways), the bar frequency used to annualize
performance metrics, and the window requested from the real data feed.
"""
import json
import os
from dataclasses import dataclass, field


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
    target_vol: float = 0.15
    gross_exposure_cap: float = 0.75   # max sum(|notional|) across all symbols / equity
    max_drawdown_pct: float = 0.10     # circuit breaker: trip at -10% from peak
    api_key: str = None                # if set, POST endpoints need X-API-Key header
    persist_path: str = ""             # e.g. "state/state.json"; empty = no persistence
    sim_start_prices: dict = field(default_factory=lambda: {
        "BTC/USD": 64000.0, "AAPL": 225.0, "EUR/USD": 1.08})
    real_symbol_map: dict = field(default_factory=lambda: {
        "BTC/USD": "BTC-USD", "AAPL": "AAPL", "EUR/USD": "EURUSD=X"})

    @property
    def bars_per_year(self):
        """Annualization factor base for Sharpe/vol given the bar frequency.

        Metrics computed on per-bar returns must be annualized with
        sqrt(bars_per_year). The old code always used sqrt(252), i.e. it
        treated every 1-minute equity point as a trading day - every
        Sharpe it reported was wrong by sqrt(390) ~ 19.75x.
        """
        minutes_per_day = 390.0 / max(self.bar_minutes, 1e-9)
        return 252.0 * minutes_per_day

    def cost_for(self, symbol):
        """(commission_bps, slippage_bps) for a symbol via its asset class,
        falling back to the global commission_bps / slippage_bps."""
        costs = self.class_costs.get(self.symbol_class.get(symbol, "")) or {}
        return (float(costs.get("commission_bps", self.commission_bps)),
                float(costs.get("slippage_bps", self.slippage_bps)))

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
                return EngineConfig(**data)
        return EngineConfig()
