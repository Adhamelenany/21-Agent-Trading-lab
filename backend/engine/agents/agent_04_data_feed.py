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

v1.5.2-RC-03.2 (spec RC032-P0-03): THE ATTEMPT-CONFLICT PRODUCER. The
feed adapter is the SINGLE OWNER OF TRUTH for the attempt-conflict
state (spec 6.2 rule 1): every envelope it emits carries
bar_meta.attempt_conflict = {state, source, checked_at, attempt_ids,
payload_fingerprints, ...}:
- "clear": DECLARED - this adapter's contract delivers EXACTLY ONE
  trusted payload per request (the simulator emits one bar per step,
  the real feed reads one cache snapshot, the injection path receives
  one frame per call); the declaration carries the attempt id and the
  SHA-256 payload fingerprint of the served candle as proof. It is a
  documented source contract, never a guess from a missing field.
- a provider-DECLARED attempt history (ctx["attempt_conflict"] on the
  injection path) is validated against the closed enum and passed
  through VERBATIM - a provider that saw two conflicting payloads
  declares "conflicted" (optionally "resolved" with the chosen attempt
  id + fingerprint) and DQ enforces the truth-table consequences.
If the envelope is ever stripped or malformed, DQ classifies the state
as UNKNOWN (fail-closed) - the absence of a declaration is never read
as "no conflict".
"""
import time as _t

from ..base_agent import BaseAgent
from ..contracts import (ATTEMPT_CONFLICT_STATES,
                         canonical_payload_fingerprint)
from ..data.simulator import MarketSimulator
from ..data.realfeed import RealDataFeed

# ATTEMPT_CONFLICT_STATES is imported from engine.contracts above - the
# single definition of the closed enum (PMRR spec 4).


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

    def _payload_fingerprint(self, df, symbol=None, timeframe=None):
        """RC032-P0-03 / PMRR spec 4.2: the SHA-256 fingerprint of the
        served candle's payload over the SHARED canonical scheme (engine.
        contracts.canonical_payload_fingerprint): symbol + timeframe +
        bar timestamp + OHLC(V). Non-finite OHLCV is REFUSED (None) -
        a NaN candle can never produce a valid fingerprint, so its
        declaration becomes unknown downstream (fail-closed)."""
        return canonical_payload_fingerprint(df, symbol=symbol,
                                             timeframe=timeframe)

    def _attempt_conflict_envelope(self, df, source, symbol=None,
                                   timeframe=None):
        """RC032-P0-03 6.2 / PMRR spec 4.4 rule 4: the OWNER's
        declaration. This adapter's documented contract is ONE trusted
        payload per request, so the declared state is "clear" WITH
        PROOF (attempt id + payload fingerprint + the event binding:
        symbol/timeframe/bar_ts) - never an implicit default from a
        missing field. The fingerprint uses the SHARED canonical scheme
        so DQ can recompute and MATCH it against the payload actually
        delivered. A provider-declared history (injection path) is
        validated and passed through verbatim."""
        attempt_id = None
        try:
            attempt_id = f"{df.index[-1]}" if len(df.index) else None
        except Exception:
            attempt_id = None
        fp = self._payload_fingerprint(df, symbol=symbol,
                                       timeframe=timeframe)
        return {"state": "clear",
                "source": source,
                "checked_at": _t.time(),
                "symbol": symbol,
                "timeframe": timeframe,
                "bar_ts": attempt_id,
                "attempt_ids": ([attempt_id] if attempt_id else []),
                "payload_fingerprints": ([fp] if fp else []),
                "single_result_contract": True}

    def _envelope(self, sym, df, source, venue, is_final=True, note=None,
                  attempt_conflict=None, declared_replay=False):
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
        # ------------------------------------------------------------------
        # RC032-P0-03 / PMRR spec 4.4 (rules 2-4): the attempt-conflict
        # declaration travels in EVERY envelope.
        # - a provider-declared dict with a state in the CLOSED enum is
        #   passed through VERBATIM (the adapter never re-interprets it;
        #   DQ + the central validator enforce the contract);
        # - a PRESENT but malformed declaration (unknown state, non-dict)
        #   is NEVER replaced by an internal clear - it becomes UNKNOWN
        #   with the rejection reason recorded (fail-closed);
        # - an ABSENT declaration on the adapter's OWN documented
        #   single-result paths (simulator / real feed / a DECLARED
        #   replay) is the owner's clear WITH PROOF; on an UNDECLARED
        #   injection path the absence of a declaration is UNKNOWN -
        #   never an implicit "no conflict".
        # ------------------------------------------------------------------
        tf = f"{self.config.bar_minutes:g}m"
        if isinstance(attempt_conflict, dict):
            if attempt_conflict.get("state") in ATTEMPT_CONFLICT_STATES:
                meta["attempt_conflict"] = attempt_conflict
            else:
                src = attempt_conflict.get("source")
                meta["attempt_conflict"] = {
                    "state": "unknown",
                    "source": src if isinstance(src, str) else None,
                    "validation_errors": [
                        "external_declaration_state_invalid: "
                        f"{attempt_conflict.get('state')!r}"]}
        elif attempt_conflict is not None:
            meta["attempt_conflict"] = {
                "state": "unknown", "source": None,
                "validation_errors": ["external_declaration_not_a_dict"]}
        elif declared_replay:
            meta["attempt_conflict"] = self._attempt_conflict_envelope(
                df, source, symbol=sym, timeframe=tf)
        elif source in ("simulator", "real"):
            meta["attempt_conflict"] = self._attempt_conflict_envelope(
                df, source, symbol=sym, timeframe=tf)
        else:
            # undeclared injection/replay path: no declaration was
            # provided and this source has no documented single-result
            # contract - UNKNOWN, never clear (PMRR spec 4.4 rule 3).
            meta["attempt_conflict"] = {
                "state": "unknown", "source": source,
                "validation_errors": ["missing_declaration_"
                                      "injection_path"]}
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
                                  is_final=ctx.get("meta_is_final", True),
                                  attempt_conflict=ctx.get(
                                      "attempt_conflict"),
                                  declared_replay=(
                                      ctx.get("execution_mode")
                                      == "replay"))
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
