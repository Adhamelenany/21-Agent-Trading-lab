"""Engine configuration, loaded from config/config.json (with defaults)."""
import json
import os
from dataclasses import dataclass, field


@dataclass
class EngineConfig:
    # "simulator" (offline GBM prices) or "real" (public OHLCV via yfinance)
    source: str = "simulator"
    symbols: list = field(default_factory=lambda: ["BTC/USD", "AAPL", "EUR/USD"])
    initial_capital: float = 100000.0
    commission_bps: float = 5.0        # 0.05% per trade
    slippage_bps: float = 2.0          # 0.02% per fill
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
