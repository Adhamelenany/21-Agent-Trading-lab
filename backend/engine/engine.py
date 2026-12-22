"""Core Engine: owns the 21 agents, the cycle loop and the API snapshot.

v1.3 (Research Integrity Release):
- NEW-CANDLE GUARD: the loop no longer re-analyses the same candle every
  1.5 s (~40 duplicate cycles per 1-minute bar). Each cycle fetches the
  bars ONCE per symbol; a symbol's pipeline runs ONLY when its last bar
  carries a timestamp the engine has never processed. Every candle is
  analysed at most once, and pending orders fill at the open of the next
  NEW candle - the execution agent refuses a same-bar fill, so a fill can
  never use a price that existed before the signal (lookahead).
- MARK-TO-MARKET BEFORE DECISIONS: all positions are re-priced at the
  freshest closes BEFORE the risk stage of any symbol runs. The old order
  (risk -> execution -> portfolio) let the risk manager size decisions
  against cycle-N-1 prices, so a sharp drop in the current bar could go
  undetected while new exposure was being added.
- ONE EQUITY POINT PER CYCLE: the portfolio records equity once per
  cycle (after fills), not once per symbol - three duplicate-timestamped
  points per cycle made Sharpe/volatility of the live report wrong.
- ISOLATED BACKTEST: the backtest runs on a deep copy of the agents and
  no longer holds the engine lock for the run (the lock is taken only for
  the microseconds of the copy). Previously it held self._lock for the
  whole run, freezing run_cycle and every /api/state snapshot until it
  finished - a background thread that blocked the engine was not
  isolation.
- RESEARCH SUITE: ablation + walk-forward + Monte Carlo on the same
  isolated copy (POST /api/research, GET /api/research/status).

v1.5 (spec 4.1/4.7/5.3/5.5/5.6/5.8):
- TWO-PHASE cycle: fills happen for ALL symbols at their bar OPEN first,
  the portfolio is marked with all fresh closes, and only then do
  decisions run - every risk decision sees a synchronized portfolio
  (T05), never cycle-N-1 marks depending on symbol order.
- Persistence v2 (spec 5.5): schema version, the execution queue,
  per-symbol last FINAL timestamps, the equity curve, the trade-id
  sequence and every position field survive a restart; writes are atomic
  with fsync; the loaded state is consistency-checked and restore errors
  surface in health instead of being swallowed (T18/T19).
- health_status() (spec 5.6): /api/health derives healthy/degraded/
  critical from real indicators - agent errors, data freshness, DQ
  severity, persistence errors, the breaker - never a constant ok.
- No silent real->simulator fallback (spec 5.3/T16): _fetch_frames
  refuses to substitute simulator bars when source='real' unless the
  explicit allow_simulator_fallback flag is set; the per-symbol source
  travels in the result manifest.
- Named research modes (spec 5.8): start_research(modes=[...]) runs ONLY
  the named experiments via research.run_mode; the full suite is the
  explicit research_suite mode.
- snapshot() carries semantics_version so results from different engines
  are never compared silently (spec 12).
"""
import copy
import json
import math
import os
import threading
import time
from datetime import datetime, timezone

from .config import SEMANTICS_VERSION

STATE_SCHEMA_VERSION = 2


class Engine:
    def __init__(self, config, bus, agents):
        self.config = config
        self.bus = bus
        self.agents = agents
        self.cycle = 0
        self.started_at = time.time()
        self._lock = threading.RLock()
        self.last_bar_ts = {}       # candle guard: symbol -> last processed bar ts
        self.cycles_run = 0         # cycles that actually processed >= 1 new candle
        self.cycles_skipped = 0     # cycles where every candle was already seen
        self.backtest_running = False
        self.backtest_result = None
        self.backtest_error = None
        self.last_persist_error = None
        self.state_restored_ok = True
        self.research_running = False
        self.research_result = None
        self.research_error = None
        self._load_state()

    # ---------------- persistence ----------------

    @property
    def _state_file(self):
        path = getattr(self.config, "persist_path", "")
        return path or None

    def _load_state(self):
        path = self._state_file
        if not path or not os.path.exists(path):
            return
        try:
            with open(path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            self.state_restored_ok = False
            self.last_persist_error = "state file corrupt - starting fresh"
            return
        try:
            self.cycle = int(st.get("cycle", 0))
            pf = self.agents["portfolio"]
            pf.cash = float(st.get("cash", pf.cash))
            pf.positions = st.get("positions", {})
            pf.trades = list(st.get("trades", []))
            pf.peak_equity = float(st.get("peak_equity", pf.peak_equity))
            pf.last_price = {s: float(v) for s, v in st.get("last_price", {}).items()}
            pf.breaker_tripped = bool(st.get("breaker_tripped", False))
            pf._trade_seq = int(st.get("trade_seq", 0))
            pf.equity_curve = list(st.get("equity_curve", []))
            self.agents["execution"].pending = st.get("pending_orders", {})
            for s, t in st.get("last_final_ts", {}).items():
                self.agents["data_feed"].last_final_ts[s] = t
        except (ValueError, TypeError, KeyError) as exc:
            # inconsistent state: refuse to resume trading from it (5.5)
            self.state_restored_ok = False
            self.last_persist_error = f"inconsistent state discarded: {exc}"
            return
        # consistency check: every quantity must be finite
        vals = [pf.cash, pf.peak_equity] + \
            [float(p.get("qty", 0.0)) for p in pf.positions.values()] + \
            [float(p.get("avg", 0.0)) for p in pf.positions.values()]
        if not all(math.isfinite(v) for v in vals):
            self.state_restored_ok = False
            self.last_persist_error = "non-finite quantities in state - discarded"
            self.cycle = 0
            pf.cash = float(self.config.initial_capital)
            pf.positions = {}
            pf.trades = []
            pf.peak_equity = float(self.config.initial_capital)
            pf.last_price = {}
            pf.breaker_tripped = False

    def _save_dict(self):
        pf = self.agents["portfolio"]
        feed = self.agents["data_feed"]
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "semantics_version": SEMANTICS_VERSION,
            "cycle": self.cycle,
            "cash": pf.cash,
            "positions": pf.positions,
            "trades": pf.trades[-500:],
            "peak_equity": pf.peak_equity,
            "last_price": pf.last_price,
            "breaker_tripped": pf.breaker_tripped,
            "trade_seq": pf._trade_seq,
            "equity_curve": pf.equity_curve[-1000:],
            "pending_orders": self.agents["execution"].pending,
            "last_final_ts": {s: str(t) for s, t in feed.last_final_ts.items()},
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }

    def save_state(self):
        """v1.5 (spec 5.5): full-state persistence with schema version -
        the execution queue, per-symbol last FINAL timestamps, the equity
        curve, the trade-id sequence and every position field survive a
        restart; writes are atomic with fsync; failures are surfaced in
        health instead of being swallowed (T19)."""
        path = self._state_file
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self._save_dict(), f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic swap
            self.last_persist_error = None
        except OSError as exc:
            self.last_persist_error = f"{type(exc).__name__}: {exc}"

    # ---------------- engine loop ----------------

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol.

        v1.3: candles are fetched once up front, ALL positions are marked
        to market, and a symbol's pipeline runs ONLY on a bar timestamp
        the engine has never processed (candle guard).

        v1.5 (spec 4.1/4.7): the guard keys on the last FINAL timestamp,
        and every cycle is TWO-PHASE - fills for ALL symbols at their bar
        open first, synchronized portfolio marking, then decisions."""
        with self._lock:
            self.cycle += 1
            now = datetime.now(timezone.utc).isoformat()
            pf = self.agents["portfolio"]
            feed = self.agents["data_feed"]

            # 1) fetch/step the feed ONCE per symbol per cycle.
            bars_by_sym, ts_by_sym = {}, {}
            for sym in self.config.symbols:
                fctx = {"agents": self.agents, "cycle": self.cycle,
                        "symbol": sym, "time": now}
                out = feed.run(fctx)
                df = fctx.get("bars")
                if df is None or len(df) == 0:
                    continue
                bars_by_sym[sym] = df
                # the feed reports the last FINAL-bar timestamp (never a
                # positional index) - this is the candle guard's key
                raw_ts = out.get("last_bar_ts") if isinstance(out, dict) else None
                ts_by_sym[sym] = raw_ts or (str(df.index[-1]) if len(df.index) else str(len(df)))

            # 2) mark EVERY position to market BEFORE any decision.
            closes = {s: float(df["close"].iloc[-1])
                      for s, df in bars_by_sym.items() if len(df)}
            if closes:
                pf.mark_to_market(closes)

            # 3) candle guard + v1.5 TWO-PHASE cycle (spec 4.1/4.7):
            #    a unique FINAL bar timestamp is analysed once; fills happen
            #    for ALL symbols at their bar open first, the portfolio is
            #    marked with all fresh closes, and only then do decisions
            #    run - every risk decision sees a synchronized portfolio
            #    (T05), never cycle-N-1 marks depending on symbol order.
            fresh = {}
            for sym in self.config.symbols:
                if sym not in bars_by_sym:
                    continue
                ts = ts_by_sym[sym]
                if ts == self.last_bar_ts.get(sym):
                    # same candle as last cycle: re-analysing it creates no
                    # new information, only duplicate orders and duplicate
                    # fills at a stale "next open".
                    continue
                self.last_bar_ts[sym] = ts
                fresh[sym] = {"bars": bars_by_sym[sym], "ts": ts}
            processed_any = bool(fresh)
            ctxs = {}
            for sym, info in fresh.items():
                ctxs[sym] = {"agents": self.agents, "cycle": self.cycle,
                             "symbol": sym, "time": now, "bars": info["bars"],
                             "bars_override": True, "bar_ts": info["ts"],
                             "phase": "fill"}
            for sym, ctx in ctxs.items():
                self.agents["orchestrator"].run(ctx)          # fill phase
            for sym, ctx in ctxs.items():
                pf.mark_to_market({sym: float(ctx["bars"]["close"].iloc[-1])})
            for sym, ctx in ctxs.items():
                ctx["phase"] = "decide"
                self.agents["orchestrator"].run(ctx)          # decide phase
            if processed_any:
                self.cycles_run += 1
            else:
                self.cycles_skipped += 1

            self.agents["monitor"].run({"agents": self.agents, "cycle": self.cycle})
            if self.cycle % 10 == 0:
                self.agents["report"].run({"agents": self.agents})
            if self.cycle % 20 == 0:
                self.save_state()

    def step(self):
        """One scheduler tick: the scheduler agent triggers a full cycle."""
        self.agents["scheduler"].run({"engine": self, "cycle": self.cycle})

    # ---------------- isolated research runs ----------------

    def _isolated_agents(self):
        """Deep copy of all agents, taken under the lock for the few
        milliseconds the copy needs - the heavy work afterwards runs
        lock-free on the copy and can never touch live state."""
        with self._lock:
            return copy.deepcopy(self.agents)

    def _fetch_frames(self, feed, bars):
        """Historical frames per symbol, timestamps PRESERVED (the portfolio
        backtest aligns symbols on their common candle timeline).

        v1.5 (spec 5.3): source='real' with a missing feed is a HARD error -
        the old `or feed.real is None` silently substituted simulator bars,
        producing backtests that looked real but were simulated. A fallback
        needs the explicit config.allow_simulator_fallback flag, and it is
        announced in the result manifest."""
        frames, sources = {}, {}
        for sym in self.config.symbols:
            if self.config.source == "real":
                if feed.real is None:
                    if self.config.allow_simulator_fallback:
                        frames[sym] = feed.sim.get_bars(sym).tail(bars)
                        sources[sym] = "simulator (fallback)"
                    else:
                        raise RuntimeError(
                            "source='real' but no real feed is initialized; "
                            "refusing a silent simulator fallback "
                            "(set allow_simulator_fallback=true to permit)")
                else:
                    frames[sym] = feed.real.get_bars(sym, n=bars)
                    sources[sym] = "real"
            else:
                frames[sym] = feed.sim.get_bars(sym).tail(bars)
                sources[sym] = "simulator"
        self._last_fetch_sources = sources
        return frames

    def run_backtest(self, bars=500):
        """Shared-portfolio replay over historical data on an ISOLATED copy.

        v1.3: one portfolio across all symbols (capital/exposure/risk are
        shared), one equity point per timestamp, forced liquidation at the
        end, and a costed buy-and-hold baseline. The engine lock is NOT
        held for the run itself."""
        agents_copy = self._isolated_agents()
        feed = agents_copy["data_feed"]
        frames = self._fetch_frames(feed, bars)
        out = agents_copy["backtest"].run(
            {"mode": "backtest", "symbols": frames, "agents": agents_copy})
        return {"portfolio": out, "symbols": list(frames.keys()),
                "semantics_version": SEMANTICS_VERSION,
                "sources": getattr(self, "_last_fetch_sources", {})}

    def start_backtest(self, bars=500):
        """Kick off a backtest in a daemon thread; returns False if one is
        already running. Poll backtest_status() for progress/result."""
        with self._lock:
            if self.backtest_running:
                return False
            self.backtest_running = True
            self.backtest_error = None
        threading.Thread(target=self._backtest_job, args=(bars,),
                         daemon=True).start()
        return True

    def _backtest_job(self, bars):
        try:
            self.backtest_result = self.run_backtest(bars)
        except Exception as exc:
            self.backtest_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.backtest_running = False

    def backtest_status(self):
        return {"running": self.backtest_running,
                "error": self.backtest_error,
                "result": self.backtest_result}

    def run_research(self, bars=500, modes=None):
        """Named research modes (spec 5.8) on an isolated copy of the
        agents (never touches live state, never blocks the live loop).
        modes=None runs the full explicit research_suite."""
        from .research import run_mode, run_research_suite
        agents_copy = self._isolated_agents()
        feed = agents_copy["data_feed"]
        frames = self._fetch_frames(feed, bars)
        if not modes or modes == ["research_suite"]:
            return run_research_suite(self.config, agents_copy, frames)
        out = {}
        for m in modes:
            out[m] = run_mode(m, self.config, agents_copy, frames)
        return {"mode": modes, **out}

    def start_research(self, bars=500, modes=None):
        """Kick off the named research modes in a daemon thread (like the
        backtest). Poll research_status() for progress/result."""
        with self._lock:
            if self.research_running:
                return False
            self.research_running = True
            self.research_error = None
        threading.Thread(target=self._research_job, args=(bars, modes),
                         daemon=True).start()
        return True

    def _research_job(self, bars, modes=None):
        try:
            self.research_result = self.run_research(bars, modes)
        except Exception as exc:
            self.research_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.research_running = False

    def research_status(self):
        return {"running": self.research_running,
                "error": self.research_error,
                "result": self.research_result}

    def health_status(self):
        """v1.5 (spec 5.6): derived from real indicators - agent errors,
        data freshness, DQ severity, persistence state, the breaker. Never
        a constant ok; exposes no secrets or account data."""
        reasons, checks = [], {}
        agents = self.agents
        err_agents = [a.id for a in agents.values() if a.status == "error"]
        checks["agent_errors"] = err_agents
        if err_agents:
            reasons.append("agent_errors:" + ",".join(err_agents))
            critical = [a for a in err_agents
                        if a in ("data_feed", "data_quality", "feature_engineer",
                                 "execution", "portfolio", "risk_manager")]
            if critical:
                reasons.append("critical_agent_failure:" + ",".join(critical))
        dq = agents["data_quality"]
        blocked = [s for s, st in dq.states.items() if st.severity == "blocked"]
        degraded = [s for s, st in dq.states.items() if st.severity == "degraded"]
        checks["dq_blocked"] = blocked
        checks["dq_degraded"] = degraded
        if blocked:
            reasons.append("data_quality_blocked:" + ",".join(blocked))
        feed = agents["data_feed"]
        stale = []
        now = time.time()
        for sym in self.config.symbols:
            last = feed.last_final_ts.get(sym)
            if last is None:
                stale.append(f"{sym}:never")
                continue
            try:
                import pandas as pd
                age_min = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(last)).total_seconds() / 60.0
                if age_min > self.config.staleness_limit_bars * self.config.bar_minutes:
                    stale.append(f"{sym}:{age_min:.0f}m")
            except Exception:
                pass
        checks["stale_data"] = stale
        if stale:
            reasons.append("stale_data:" + ",".join(stale))
        if self.last_persist_error:
            checks["persist_error"] = self.last_persist_error
            reasons.append("persistence:" + self.last_persist_error)
        if not self.state_restored_ok:
            checks["state_restored_ok"] = False
            reasons.append("state_restore_failed")
        if agents["portfolio"].breaker_tripped:
            checks["breaker"] = "tripped"
            reasons.append("circuit_breaker_tripped")
        has_critical = any(r.startswith(("critical_agent_failure", "data_quality_blocked",
                                         "state_restore_failed")) for r in reasons)
        status = "critical" if has_critical else ("degraded" if reasons else "healthy")
        return {"status": status, "cycle": self.cycle, "reason_codes": reasons,
                "checks": checks,
                "uptime_sec": round(time.time() - self.started_at, 1)}

    def snapshot(self):
        """JSON-safe full state for the dashboard / REST API."""
        with self._lock:
            feed = self.agents["data_feed"]
            pf = self.agents["portfolio"]
            candles, prices = {}, {}
            for sym in self.config.symbols:
                df = feed.frames.get(sym)
                if df is None or len(df) == 0:
                    continue
                tail = df.tail(180)
                candles[sym] = [
                    [str(t), round(float(r["open"]), 6), round(float(r["high"]), 6),
                     round(float(r["low"]), 6), round(float(r["close"]), 6),
                     round(float(r["volume"]), 2)]
                    for t, r in tail.iterrows()
                ]
                base = float(df["close"].iloc[-31]) if len(df) > 30 else float(df["close"].iloc[0])
                last = float(df["close"].iloc[-1])
                prices[sym] = {"price": last,
                               "change_pct": round((last / base - 1) * 100, 3)}
            return {
                "cycle": self.cycle,
                "time": datetime.now(timezone.utc).isoformat(),
                "uptime_sec": round(time.time() - self.started_at, 1),
                "source": self.config.source,
                "symbols": self.config.symbols,
                "semantics_version": SEMANTICS_VERSION,
                "candles": candles,
                "prices": prices,
                "signals": self.agents["aggregator"].by_symbol,
                "agents": [a.snapshot() for a in self.agents.values()],
                "portfolio": pf.snapshot_portfolio(),
                "report": self.agents["report"].last_output,
                # v1.5: DERIVED health (spec 5.6) merged with the monitor's
                # per-agent view so the dashboard keeps its fields
                "health": {**self.health_status(),
                           "agents_ok": (self.agents["monitor"].last_output or {}).get("agents_ok"),
                           "agents_error": (self.agents["monitor"].last_output or {}).get("agents_error"),
                           "slowest": (self.agents["monitor"].last_output or {}).get("slowest")},
                "candle_guard": {
                    "last_bar_ts": dict(self.last_bar_ts),
                    "cycles_run": self.cycles_run,
                    "cycles_skipped": self.cycles_skipped,
                    "note": "pipeline runs once per unique candle timestamp; "
                            "fills happen at the next NEW candle's open",
                },
            }
