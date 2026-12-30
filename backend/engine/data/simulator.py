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

v1.6 (Handoff P1-01 / R1): ONE candle-generation path. The bootstrap
history and every live step() row are built by the SAME builder
(_candle) over the SAME explicit state (price/vol/drift + independent
per-symbol wick/volume RNG streams), so the historical candle and the
live candle are products of one mechanism. The live step previously
used fixed 1.001/0.999 high/low multipliers and drew volume from the
price-series RNG - both retired: the live wick now comes from the
per-symbol wick stream (|N(0, 0.0015)| + 1e-4) and the live volume from
the per-symbol volume stream, exactly like the bootstrap path. The
bootstrap itself is UNCHANGED byte-for-byte (same seeds, same draw
order); the impact on the live-step distribution is documented in
docs/evidence/R1-SIMULATOR-UNIFICATION.md.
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

# wick/volume stream parameters (v1.6 R1: the SINGLE source of both the
# bootstrap and the live-step wick/volume distribution)
WICK_SIGMA = 0.0015
WICK_FLOOR = 1e-4
WICK_CAP = 0.99          # pathological-draw guard: low stays positive
VOLUME_LOG_MEAN = 11.0
VOLUME_LOG_SIGMA = 0.4

# bootstrap history length (unchanged from v1.5)
BOOTSTRAP_BARS = 400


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
            st = {
                # the price/vol/drift stream: one RNG per symbol, seeded
                # crc32(symbol) (deterministic per symbol AND process)
                "rng": np.random.default_rng(
                    zlib.crc32(sym.encode("utf-8"))),
                "drift": 0.0,
                "vol": GARCH_VOL0,
                "price": float(start_price),
            }
            prices = [float(start_price)]
            # v1.6 R1: the bootstrap consumes the SAME _advance_price the
            # live step consumes (identical math and draw order, so the
            # bootstrap price path is unchanged from v1.5).
            for _ in range(BOOTSTRAP_BARS):
                st["price"] = self._advance_price(st)
                prices.append(st["price"])
            # v1.6 R1: the wick and volume streams are PERSISTENT
            # per-symbol generators - the bootstrap seeds them exactly as
            # v1.5 did (crc32(symbol|stream) mixed with the bootstrap
            # length) and every later live step CONTINUES the same stream
            # instead of drawing volume from the price-series RNG.
            n = len(prices)
            st["wick_rng"] = np.random.default_rng(
                self._seed_for(sym, "wick", n))
            st["volume_rng"] = np.random.default_rng(
                self._seed_for(sym, "volume", n))
            st["bars"] = self._to_frame(
                prices, end - timedelta(minutes=n), sym, st)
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

    def _advance_price(self, st):
        """v1.6 R1: THE single one-bar price advance, used by the
        bootstrap history AND by every live step() - one price mechanism,
        one draw order (shock -> vol update -> drift update). The growth
        factor keeps v1.5's evaluation order (1 + drift) + shock so the
        bootstrap price path is byte-identical to v1.5."""
        rng = st["rng"]
        shock = st["vol"] * self._std_t(rng)
        st["vol"] = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shock ** 2
                                  + GARCH_BETA * st["vol"] ** 2))
        st["drift"] = 0.99 * st["drift"] + 0.01 * rng.normal(0.0, 0.0006)
        growth = 1.0 + st["drift"] + shock
        new_price = st["price"] * growth
        if not np.isfinite(new_price) or new_price < 1e-6:
            new_price = 1e-6
        return new_price

    @staticmethod
    def _seed_for(symbol, stream, n):
        """v1.5 (spec 6.9/T28): per-symbol, per-stream seed mixed with the
        length. The old seeds were the series LENGTH alone, so two symbols
        with equal-length history shared IDENTICAL wick/volume patterns -
        an artificial cross-asset correlation."""
        base = zlib.crc32(f"{symbol}|{stream}".encode("utf-8"))
        return int((base ^ (n * 2654435761)) % (2 ** 32))

    # ---------------------------------------------------------------
    # v1.6 R1: THE single OHLCV row builder. Both the bootstrap history
    # (_to_frame) and every live step() row go through _candle - there is
    # exactly ONE candle-generation mechanism in the simulator.
    # ---------------------------------------------------------------
    def _candle(self, st, prev_close, close, ts):
        """Build ONE OHLCV row from the explicit stream state.

        Invariants (proven by tests): high >= max(open, close),
        low <= min(open, close), all prices positive and finite, volume
        positive and finite. The wick is drawn from the per-symbol WICK
        stream and the volume from the per-symbol VOLUME stream - never
        from the price-series RNG (an artificial coupling v1.5 had in the
        live path), and never a fixed multiplier (v1.5's 1.001/0.999)."""
        wick = abs(float(st["wick_rng"].normal(0.0, WICK_SIGMA))) \
            + WICK_FLOOR
        wick = min(wick, WICK_CAP)
        o, c = float(prev_close), float(close)
        high = max(o, c) * (1.0 + wick)
        low = min(o, c) * (1.0 - wick)
        volume = float(np.exp(
            st["volume_rng"].normal(VOLUME_LOG_MEAN, VOLUME_LOG_SIGMA)))
        # guards: positivity and finiteness are structural, not assumed
        if not np.isfinite(high) or high <= 0.0:
            high = max(o, c)
        if not np.isfinite(low) or low <= 0.0:
            low = min(o, c) * 0.5
        if not np.isfinite(volume) or volume <= 0.0:
            volume = float(np.exp(VOLUME_LOG_MEAN))
        high = max(high, o, c)
        low = min(low, o, c)
        return pd.DataFrame({
            "open": [o], "high": [high], "low": [low],
            "close": [c], "volume": [volume]}, index=[ts])

    def _to_frame(self, prices, start, symbol, st):
        """Bootstrap history: one _candle row per price point (open =
        previous close; the first row opens at its own close, as v1.5
        did). Same seeds and draw order as v1.5 -> byte-identical bars."""
        rows = []
        prev_close = prices[0]
        for i, close in enumerate(prices):
            ts = start + timedelta(minutes=i)
            rows.append(self._candle(st, prev_close, close, ts))
            prev_close = close
        return pd.concat(rows)

    def step(self, symbol):
        """Append one new simulated bar for the symbol - through the SAME
        _candle builder the bootstrap used (v1.6 R1)."""
        st = self.state[symbol]
        prev = st["bars"].iloc[-1]
        ts = prev.name + timedelta(minutes=1)
        close = self._advance_price(st)
        st["price"] = close
        row = self._candle(st, float(prev["close"]), close, ts)
        st["bars"] = pd.concat([st["bars"], row])
        # v1.5: bounded rolling window - the old concat appended forever,
        # O(n) copy per step on an unbounded frame
        keep = max(int(getattr(self.config, "history_bars", 400)) + 200, 600)
        if len(st["bars"]) > keep * 2:
            st["bars"] = st["bars"].tail(keep)

    def get_bars(self, symbol):
        return self.state[symbol]["bars"]
