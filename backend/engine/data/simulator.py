"""Offline market simulator: fat-tailed prices with GARCH volatility
clustering and slowly drifting drift (regimes).

Used when config.source == "simulator" so the whole engine runs with zero
network access. Prices are fully deterministic per symbol AND per process:
the seed is zlib.crc32(symbol), because Python's built-in hash() is
randomized per interpreter run (PYTHONHASHSEED) and would break reproducibility.

v1.2: the old pure-GBM returns were Gaussian with constant sigma. That
made the defensive layers untestable dead code: a Gaussian never trips
the |z|>3.5 anomaly filter (~0.05% per bar) and never reaches the
high_volatility regime, so those paths were never exercised in any demo
or backtest. Now per-bar innovations are standardized Student-t(6) (fat
tails, kurtosis ~ 6) and per-bar sigma follows a GARCH(1,1) (volatility
clustering, alpha+beta = 0.98).

v1.3 (R1 - generation paths in sync): the initial history and the live
step() append used to be TWO different generators - the bootstrap history
had random wicks and lognormal volume, while live steps had hardcoded
0.1% wicks and a different volume draw. Any statistic calibrated on the
bootstrap silently drifted once live bars started appending. Now a single
bar-synthesis path (_next_row + _sim_return) builds BOTH the bootstrap
history and every live step; the only difference is the RNG stream
position. The regression test asserts schema/dtype/wick/volume parity
across the four generation paths (bootstrap, live step, backtest replay
injection, real feed schema).
"""
import zlib

from datetime import timedelta

import numpy as np
import pandas as pd

# GARCH(1,1) parameters: long-run per-bar sigma ~ 0.35% (as before),
# alpha+beta = 0.98 -> shocks decay very slowly -> visible vol regimes.
GARCH_ALPHA = 0.10
GARCH_BETA = 0.88
GARCH_VOL0 = 0.0035
GARCH_OMEGA = GARCH_VOL0 ** 2 * (1.0 - GARCH_ALPHA - GARCH_BETA)

WICK_SIGMA = 0.0015          # fractional wick scale (shared by ALL paths)
VOL_LOG_MU = 11.0            # lognormal volume parameters (shared)
VOL_LOG_SD = 0.4


class MarketSimulator:
    def __init__(self, config):
        self.config = config
        self.state = {}
        end = pd.Timestamp.now(tz="UTC").floor("min")
        for sym, start_price in config.sim_start_prices.items():
            seed = zlib.crc32(sym.encode("utf-8"))
            rng = np.random.default_rng(seed)
            wick_rng = np.random.default_rng(seed + 1)
            st = {"rng": rng, "wick_rng": wick_rng,
                  "drift": 0.0, "vol": GARCH_VOL0, "price": float(start_price)}
            prices = [float(start_price)]
            for _ in range(400):
                prices.append(max(prices[-1] * (1 + self._sim_return(st)), 1e-6))
            st["bars"] = self._frame_from_prices(prices, end - timedelta(minutes=len(prices)),
                                                 st["wick_rng"])
            st["price"] = prices[-1]
            self.state[sym] = st

    @staticmethod
    def _std_t(rng):
        """Standardized Student-t(6) innovation: fat tails, unit variance.

        t(4) was tried first and rejected: it has an INFINITE fourth
        moment, which makes sample kurtosis and squared-return
        autocorrelations unstable (the first calibration measured a
        negative autocorr on 400 samples). t(6) has kurtosis
        3*(6-2)/(6-4) = 6 - fat-tailed but estimable.
        """
        return rng.standard_t(6.0) / np.sqrt(6.0 / 4.0)   # var = 1.5

    def _sim_return(self, st):
        """One-bar return: AR(1) drift + GARCH-scaled t(6) shock."""
        rng = st["rng"]
        shock = st["vol"] * self._std_t(rng)
        st["vol"] = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shock ** 2
                                  + GARCH_BETA * st["vol"] ** 2))
        st["drift"] = 0.99 * st["drift"] + 0.01 * rng.normal(0.0, 0.0006)
        return st["drift"] + shock

    @staticmethod
    def _next_row(prev_close, price, ts, wick_rng):
        """THE single bar-synthesis path (v1.3).

        Builds one OHLCV row from a previous close and a new close, used
        identically by the bootstrap history and by every live step - same
        wick model, same volume model, same dtypes. Keeping this in one
        function is the whole point of R1: two divergent generators meant
        every statistic calibrated on the bootstrap drifted live.
        """
        wick = abs(float(wick_rng.normal(0.0, WICK_SIGMA))) + 1e-4
        return {"open": float(prev_close),
                "high": max(float(prev_close), float(price)) * (1 + wick),
                "low": min(float(prev_close), float(price)) * (1 - wick),
                "close": float(price),
                "volume": float(np.exp(wick_rng.normal(VOL_LOG_MU, VOL_LOG_SD)))}

    def _frame_from_prices(self, prices, start, wick_rng):
        """Bootstrap history via the SAME _next_row path as live steps."""
        rows = []
        prev = prices[0]
        for i, close in enumerate(prices):
            row = self._next_row(prev, close, None, wick_rng)
            rows.append(row)
            prev = close
        idx = pd.date_range(start=start, periods=len(prices), freq="1min")
        return pd.DataFrame(rows, index=idx)

    def step(self, symbol):
        """Append one new simulated bar for the symbol (same path as bootstrap)."""
        st = self.state[symbol]
        ret = self._sim_return(st)
        st["price"] = max(st["price"] * (1 + ret), 1e-6)
        prev_close = float(st["bars"]["close"].iloc[-1])
        ts = st["bars"].index[-1] + timedelta(minutes=1)
        row = self._next_row(prev_close, st["price"], ts, st["wick_rng"])
        st["bars"] = pd.concat([st["bars"], pd.DataFrame(row, index=[ts])])

    def get_bars(self, symbol):
        return self.state[symbol]["bars"]
