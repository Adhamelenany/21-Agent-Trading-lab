"""Offline market simulator: GBM prices with slowly drifting drift (regimes).

Used when config.source == "simulator" so the whole engine runs with zero
network access. Prices are fully deterministic per symbol AND per process:
the seed is zlib.crc32(symbol), because Python's built-in hash() is
randomized per interpreter run (PYTHONHASHSEED) and would break reproducibility.
"""
import zlib

from datetime import timedelta

import numpy as np
import pandas as pd


class MarketSimulator:
    def __init__(self, config):
        self.config = config
        self.state = {}
        end = pd.Timestamp.now(tz="UTC").floor("min")
        for sym, start_price in config.sim_start_prices.items():
            rng = np.random.default_rng(zlib.crc32(sym.encode("utf-8")))
            prices = [float(start_price)]
            drift = 0.0
            for _ in range(400):
                drift = 0.99 * drift + 0.01 * rng.normal(0.0, 0.0006)
                prices.append(max(prices[-1] * (1 + drift + rng.normal(0, 0.0035)), 1e-6))
            self.state[sym] = {
                "rng": rng,
                "drift": drift,
                "price": prices[-1],
                "bars": self._to_frame(prices, end - timedelta(minutes=len(prices))),
            }

    @staticmethod
    def _to_frame(prices, start):
        n = len(prices)
        closes = np.array(prices)
        opens = np.concatenate([[closes[0]], closes[:-1]])
        wick = np.abs(np.random.default_rng(n).normal(0, 0.0015, n)) + 1e-4
        highs = np.maximum(opens, closes) * (1 + wick)
        lows = np.minimum(opens, closes) * (1 - wick)
        vols = np.exp(np.random.default_rng(n + 1).normal(11.0, 0.4, n))
        idx = pd.date_range(start=start, periods=n, freq="1min")
        return pd.DataFrame({"open": opens, "high": highs, "low": lows,
                             "close": closes, "volume": vols}, index=idx)

    def step(self, symbol):
        """Append one new simulated bar for the symbol."""
        st = self.state[symbol]
        rng = st["rng"]
        st["drift"] = 0.99 * st["drift"] + 0.01 * rng.normal(0.0, 0.0006)
        st["price"] = max(st["price"] * (1 + st["drift"] + rng.normal(0, 0.0035)), 1e-6)
        prev = st["bars"].iloc[-1]
        ts = prev.name + timedelta(minutes=1)
        row = pd.DataFrame({
            "open": [float(prev["close"])],
            "high": [max(float(prev["close"]), st["price"]) * 1.001],
            "low": [min(float(prev["close"]), st["price"]) * 0.999],
            "close": [st["price"]],
            "volume": [float(np.exp(rng.normal(11.0, 0.4)))],
        }, index=[ts])
        st["bars"] = pd.concat([st["bars"], row])

    def get_bars(self, symbol):
        return self.state[symbol]["bars"]
