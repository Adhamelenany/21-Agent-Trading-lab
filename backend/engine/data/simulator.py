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

v1.5 (spec 6.9 / T28): the wick/volume generators were seeded by the
series LENGTH alone, so two symbols with equal-length history shared
IDENTICAL wick/volume patterns - an artificial cross-asset correlation.
Each stream is now seeded from crc32(symbol|stream) mixed with the
length, and running the simulator twice reproduces the exact same bars.
The bars frame is trimmed to a bounded rolling window (the old concat
appended forever). NOTE: timestamps advance one 1-minute bar per engine
cycle (~1.5 s) - this is disclosed accelerated time, not real market
time (bar_meta carries the same disclosure).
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


class MarketSimulator:
    def __init__(self, config):
        self.config = config
        self.state = {}
        # v1.5.2 (spec 5.5): the timestamp anchor is configurable. Wall
        # clock (default) for live operation; a FIXED UTC anchor makes
        # two runs byte-identical (deterministic smoke replay, T145) -
        # bar CONTENT is already deterministic per symbol via crc32 seeds.
        anchor = getattr(config, "sim_anchor", None)
        end = pd.Timestamp(anchor, tz="UTC").floor("min") if anchor \
            else pd.Timestamp.now(tz="UTC").floor("min")
        for sym, start_price in config.sim_start_prices.items():
            rng = np.random.default_rng(zlib.crc32(sym.encode("utf-8")))
            prices = [float(start_price)]
            drift = 0.0
            vol = GARCH_VOL0
            for _ in range(400):
                shock = vol * self._std_t(rng)
                drift = 0.99 * drift + 0.01 * rng.normal(0.0, 0.0006)
                vol = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shock ** 2
                                    + GARCH_BETA * vol ** 2))
                prices.append(max(prices[-1] * (1 + drift + shock), 1e-6))
            self.state[sym] = {
                "rng": rng,
                "drift": drift,
                "vol": vol,
                "price": prices[-1],
                "bars": self._to_frame(prices, end - timedelta(minutes=len(prices)), sym),
            }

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
        """One-bar logless return: AR(1) drift + GARCH-scaled t(6) shock."""
        rng = st["rng"]
        shock = st["vol"] * self._std_t(rng)
        st["vol"] = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shock ** 2
                                  + GARCH_BETA * st["vol"] ** 2))
        st["drift"] = 0.99 * st["drift"] + 0.01 * rng.normal(0.0, 0.0006)
        return st["drift"] + shock

    @staticmethod
    def _seed_for(symbol, stream, n):
        """v1.5 (spec 6.9/T28): per-symbol, per-stream seed mixed with the
        length. The old seeds were the series LENGTH alone, so two symbols
        with equal-length history shared IDENTICAL wick/volume patterns -
        an artificial cross-asset correlation."""
        base = zlib.crc32(f"{symbol}|{stream}".encode("utf-8"))
        return int((base ^ (n * 2654435761)) % (2 ** 32))

    @staticmethod
    def _to_frame(prices, start, symbol):
        n = len(prices)
        closes = np.array(prices)
        opens = np.concatenate([[closes[0]], closes[:-1]])
        wick = np.abs(np.random.default_rng(
            MarketSimulator._seed_for(symbol, "wick", n)).normal(0, 0.0015, n)) + 1e-4
        highs = np.maximum(opens, closes) * (1 + wick)
        lows = np.minimum(opens, closes) * (1 - wick)
        vols = np.exp(np.random.default_rng(
            MarketSimulator._seed_for(symbol, "volume", n)).normal(11.0, 0.4, n))
        idx = pd.date_range(start=start, periods=n, freq="1min")
        return pd.DataFrame({"open": opens, "high": highs, "low": lows,
                             "close": closes, "volume": vols}, index=idx)

    def step(self, symbol):
        """Append one new simulated bar for the symbol."""
        st = self.state[symbol]
        ret = self._sim_return(st)
        st["price"] = max(st["price"] * (1 + ret), 1e-6)
        prev = st["bars"].iloc[-1]
        ts = prev.name + timedelta(minutes=1)
        row = pd.DataFrame({
            "open": [float(prev["close"])],
            "high": [max(float(prev["close"]), st["price"]) * 1.001],
            "low": [min(float(prev["close"]), st["price"]) * 0.999],
            "close": [st["price"]],
            "volume": [float(np.exp(st["rng"].normal(11.0, 0.4)))],
        }, index=[ts])
        st["bars"] = pd.concat([st["bars"], row])
        # v1.5: bounded rolling window - the old concat appended forever,
        # O(n) copy per step on an unbounded frame
        keep = max(int(getattr(self.config, "history_bars", 400)) + 200, 600)
        if len(st["bars"]) > keep * 2:
            st["bars"] = st["bars"].tail(keep)

    def get_bars(self, symbol):
        return self.state[symbol]["bars"]
