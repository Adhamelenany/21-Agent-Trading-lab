# R1 — Simulator Unification Impact Report (Handoff P1-01)

**Change:** ONE candle-generation path. `backend/engine/data/simulator.py`
now builds both the bootstrap history and every live `step()` row through
the SAME builder (`_candle`) over the SAME explicit stream state
(price/vol/drift RNG + persistent per-symbol wick/volume RNG streams),
and both paths advance the price through the SAME `_advance_price`.

**What changed vs. v1.5 (main@2bcafeb5):**

1. The live `step()` no longer uses fixed `1.001/0.999` high/low
   multipliers — the live wick comes from the per-symbol WICK stream
   (`|N(0, 0.0015)| + 1e-4`), exactly like the bootstrap.
2. The live volume no longer comes from the PRICE-series RNG (an artificial
   coupling) — it comes from the per-symbol VOLUME stream, exactly like the
   bootstrap.
3. The bootstrap loop now consumes the shared `_advance_price` (identical
   math and RNG draw order to the v1.5 bootstrap loop; the growth factor
   keeps v1.5's `(1 + drift) + shock` evaluation order).

**Bootstrap byte-identity (proven by test + verification script):**
for a fixed `sim_anchor` and the same start prices, the ENTIRE bootstrap
history of every symbol is **byte-identical to v1.5** (`df.equals(old_df)`
per symbol: BTC/USD, AAPL, EUR/USD) — same seeds (`crc32(symbol)` for the
price stream, `crc32(symbol|stream) ^ length` for wick/volume), same draw
order. No statistical property of the historical data changed.

**Live-step distribution impact (3,000 live steps, BTC/USD, fixed anchor):**

| Statistic | v1.5 live step | v1.6 unified live step |
|---|---|---|
| per-bar return mean | +0.000093 | +0.000076 |
| per-bar return std | 0.003641 | 0.003629 |
| return kurtosis (sample) | 8.52 | 5.59 |
| squared-return autocorr(1) (GARCH clustering) | 0.181 | 0.273 |
| wick mean (high/max(o,c)−1) | 0.001000 (fixed) | 0.001295 (random, mean ≈ bootstrap's) |
| wick std | 0.000000 (deterministic) | 0.000881 |
| volume mean | 65,749 | 66,272 |

The price mechanism (t(6) shocks, GARCH(1,1), AR(1) drift) is UNCHANGED —
the residual differences are (a) the wick/volume now drawing from their
own streams (v1.5's live volume drew from the price RNG, shifting the
price stream's subsequent draws), and (b) fat-tail sample statistics
(kurtosis / autocorr) that are draw-sequence dependent — both sequences
remain fat-tailed and volatility-clustered by construction.

**Cross-symbol independence:** wick correlation BTC/AAPL = −0.19 (sample),
volume correlation = +0.06 — the streams are seeded per
`crc32(symbol|stream)` so no two symbols share wick/volume patterns
(tested).

**Acceptance criteria (all proven in `backend/tests/test_v16_handoff.py`
and `scripts/verify_r1_simulator.py`):**

1. Bootstrap AND `step()` route through the SAME `_candle` builder
   (spy test + verification script §5).
2. Same settings + seed + anchor → identical bars, twice (bootstrap and
   after 50 live steps, all symbols).
3. OHLCV invariants (high ≥ max(o,c), low ≤ min(o,c), positive finite
   prices/volume, unique increasing timestamps) hold after bootstrap and
   after 5,000 live steps.
4. Cross-symbol stream independence (no identical wick/volume patterns).
5. The bars frame stays bounded (rolling window cap).

**Known limitation (unchanged, disclosed):** simulator timestamps advance
one 1-minute bar per engine cycle (~1.5 s) — accelerated time, disclosed
in bar_meta — and the simulator is `synthetic_experiment` tier only: it
can never support an OOS research claim.
