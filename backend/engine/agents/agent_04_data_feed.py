"""Agent 04/21 - Data Feed (executive).

Fetches/appends OHLCV bars from the configured source: offline fat-tailed
simulator or real public data (yfinance).

v1.3: the timestamp index is PRESERVED end to end; each bar reports its
raw last-bar timestamp for the engine's new-candle guard.

v1.4: bar_meta metadata (symbol, venue/provider, timeframe, timezone,
is_final, volume_type).

v1.5 (spec 5.2 / 5.3 / 5.4 / 4.1):
- FINALITY BY SUPERSESSION: a real-feed bar is only FINAL once a newer
  bar exists. The possibly-forming last row of a live cache is never
  served to the decision path, and the guard key (last_bar_ts) now
  tracks the last FINAL timestamp - the v1.4 guard deduplicated the
  forming bar but still analysed it once, so a decision could run on a
  candle that was not complete (T13).
- ENVELOPE PASSTHROUGH: the source label travels with the data
  (meta_source/meta_venue). Replay windows no longer rewrite a real
  feed's source to "replay" and backtest venue to "simulator" (spec
  5.4); the envelope also carries received_at + provider_event_id.
- NO SILENT FALLBACK: with source="real" a failing feed is a hard error
  unless config.allow_simulator_fallback is explicitly true; the
  fallback, when allowed, is announced loudly in bar_meta (T16).
- DISCLOSED TIME ACCELERATION: the simulator emits one 1-minute bar per
  ~1.5 s cycle; bar_meta.time_acceleration states this so accelerated
  timestamps are never mistaken for real market time (spec 6.9).

v1.5.1 (spec P1-05): the real feed's finality envelope
(is_final/completed_through/provider_timestamp/received_at/revision_id,
with the supersession policy honestly labeled as an inference) travels
inside bar_meta.finality so every consumer can audit HOW finality was
decided.
"""
from ..base_agent import BaseAgent
from ..data.simulator import MarketSimulator
from ..data.realfeed import RealDataFeed


class DataFeedAgent(BaseAgent):
    id = "data_feed"
    name = "Data Feed"
    role = "executive"
    description = "Supplies final, deduplicated OHLCV bars + metadata envelope."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.sim = MarketSimulator(config)
        self.real = None
        self.frames = {}          # symbol -> latest RAW bars (incl. forming row)
        self.last_final_ts = {}   # symbol -> last FINAL bar timestamp served

    def _envelope(self, sym, df, source, venue, is_final=True, note=None):
        import time as _t
        ts = df.index[-1] if len(df) else None
        meta = {"symbol": sym,
                "timeframe": f"{self.config.bar_minutes:g}m",
                "timezone": "UTC",
                "timestamp": str(ts) if ts is not None else None,
                "received_at": _t.time(),
                "source": source, "venue": venue,
                "is_final": bool(is_final),
                "provider_event_id": f"{sym}@{ts}" if ts is not None else None,
                "volume_type": self.config.volume_type_for(sym)}
        if note:
            meta["note"] = note
        if source == "simulator":
            meta["time_acceleration"] = (
                f"1 simulated {self.config.bar_minutes:g}m bar per "
                f"{self.config.cycle_seconds:g}s cycle - NOT real market time")
        return meta

    def process(self, ctx):
        sym = ctx["symbol"]
        tf = f"{self.config.bar_minutes:g}m"

        if ctx.get("bars_override"):
            # Replay/injection mode (backtest, adversarial tests): use the
            # bars already placed in ctx; the source label travels with the
            # data (meta_source) - it is never rewritten to "replay".
            df = ctx["bars"].tail(self.config.history_bars)
            ctx["bars"] = df                      # DatetimeIndex preserved
            meta_src = ctx.get("meta_source", "replay")
            meta = self._envelope(sym, df, meta_src,
                                  ctx.get("meta_venue", "injected"),
                                  is_final=ctx.get("meta_is_final", True))
            ctx["bar_meta"] = meta
            return {"agent": "data_feed", "symbol": sym, "source": meta_src,
                    "rows": int(len(df)), "price": float(df["close"].iloc[-1]),
                    "last_bar_ts": str(df.index[-1]) if len(df.index) else None,
                    "bar_meta": meta}

        if self.config.source == "real":
            try:
                if self.real is None:
                    self.real = RealDataFeed(self.config)
                df = self.real.get_bars(sym)
            except Exception as exc:
                if self.config.allow_simulator_fallback:
                    df = self.sim.get_bars(sym)
                    serving = df.tail(self.config.history_bars)
                    ctx["bars"] = serving
                    meta = self._envelope(sym, serving, "simulator",
                                          "internal-sim",
                                          note="FALLBACK: real feed unavailable "
                                               f"({type(exc).__name__}) - allow_simulator_fallback=true")
                    ctx["bar_meta"] = meta
                    ctx["fallback"] = True
                    return {"agent": "data_feed", "symbol": sym,
                            "source": "simulator (fallback)",
                            "rows": int(len(serving)),
                            "price": float(serving["close"].iloc[-1]),
                            "last_bar_ts": str(serving.index[-1]),
                            "bar_meta": meta}
                raise RuntimeError(
                    f"source='real' but the real data feed failed "
                    f"({type(exc).__name__}: {exc}); refusing to fall back to "
                    "the simulator silently (set allow_simulator_fallback=true to permit)")
            self.frames[sym] = df
            # finality by supersession: everything except the (possibly
            # forming) last row is final; serve final rows only.
            final = df.iloc[:-1] if len(df) > 1 else df.iloc[:0]
            if len(final) == 0:
                ctx["no_new_bar"] = True
                ctx["bars"] = final.tail(self.config.history_bars)
                meta = self._envelope(sym, final, "real", "yfinance", is_final=False)
                ctx["bar_meta"] = meta
                return {"agent": "data_feed", "symbol": sym, "source": "real",
                        "rows": 0, "price": None,
                        "last_bar_ts": None, "bar_meta": meta,
                        "note": "no final bar yet (only a forming candle)"}
            self.last_final_ts[sym] = final.index[-1]
            serving = final.tail(self.config.history_bars)
            ctx["bars"] = serving
            meta = self._envelope(sym, serving, "real", "yfinance")
            # v1.5.1 (spec P1-05): finality envelope travels with the data -
            # is_final / completed_through / provider_timestamp / received_at
            # / revision_id, with the supersession policy honestly labeled
            # as an inference (the provider does not declare finality).
            fin = getattr(df, "attrs", {}).get("finality")
            if fin:
                meta["finality"] = fin
            ctx["bar_meta"] = meta
            return {"agent": "data_feed", "symbol": sym, "source": "real",
                    "rows": int(len(serving)),
                    "price": float(serving["close"].iloc[-1]),
                    "last_bar_ts": str(serving.index[-1]),
                    "bar_meta": meta}

        # simulator: every cycle appends a NEW final bar by construction
        self.sim.step(sym)
        df = self.sim.get_bars(sym)
        self.frames[sym] = df
        self.last_final_ts[sym] = df.index[-1]
        serving = df.tail(self.config.history_bars)
        ctx["bars"] = serving
        meta = self._envelope(sym, serving, "simulator", "internal-sim")
        ctx["bar_meta"] = meta
        return {"agent": "data_feed", "symbol": sym, "source": "simulator",
                "rows": int(len(serving)),
                "price": float(serving["close"].iloc[-1]),
                "last_bar_ts": str(serving.index[-1]),
                "bar_meta": meta}
