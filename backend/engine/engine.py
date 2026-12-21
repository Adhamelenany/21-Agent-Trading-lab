"""Core Engine: owns the 21 agents, the cycle loop and the API snapshot.

v1.1: a threading.Lock guards every state-mutating entry point (API
endpoints run in a thread pool and used to race on portfolio/positions),
and the portfolio state persists to JSON (config.persist_path) so a
restart no longer wipes cash, positions and the trade ledger.

v1.2: persisted state includes position stop prices and the circuit
breaker latch (a restart no longer re-arms a tripped breaker), and the
backtest runs as a background thread with a status endpoint instead of
freezing the whole API for minutes.

v1.3:
- R3: new-bar guard state (_last_bar_ts per symbol) - the orchestrator
  suppresses duplicate analysis of an unchanged candle; the engine feeds
  the last-seen map into every cycle and stores it back after processing.
- R2: backtests no longer touch the ENGINE lock at all. run_backtest
  holds only its own _backtest_lock (one backtest at a time) and replays
  with a fully isolated 21-agent set, so live cycles continue while a
  backtest runs.
- R5: fault bell - note_fault() latches a fault (set by run.py when the
  scheduler loop catches an exception), the next successful cycle clears
  it, and the monitor re-reports it in every snapshot while active. The
  bell re-arms instead of dying silently.
- P2 #8: the research ledger (accepted/rejected experiments) is owned by
  the engine and exposed in snapshots.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

from .research import ResearchLedger


class Engine:
    def __init__(self, config, bus, agents):
        self.config = config
        self.bus = bus
        self.agents = agents
        self.cycle = 0
        self.started_at = time.time()
        self._lock = threading.RLock()
        self._backtest_lock = threading.Lock()   # v1.3: backtest-only lock (R2)
        self.backtest_running = False
        self.backtest_result = None
        self.backtest_error = None
        # v1.3 (R3): newest processed bar timestamp per symbol
        self._last_bar_ts = {}
        # v1.3 (R5): fault bell state
        self.fault_active = False
        self.fault_count = 0
        self.last_fault = None
        self.last_cycle_ts = None
        self.research = ResearchLedger(getattr(config, "research_path", ""))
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
            return  # corrupt state file -> start fresh, never crash the engine
        self.cycle = int(st.get("cycle", 0))
        pf = self.agents["portfolio"]
        pf.cash = float(st.get("cash", pf.cash))
        pf.positions = {s: {"qty": float(p["qty"]), "avg": float(p["avg"]),
                            "stop_price": p.get("stop_price"),
                            "entry_cycle": p.get("entry_cycle"),
                            "realized_acc": float(p.get("realized_acc", 0.0)),
                            "commissions_acc": float(p.get("commissions_acc", 0.0))}
                        for s, p in st.get("positions", {}).items()}
        pf.trades = list(st.get("trades", []))
        pf.round_trips = list(st.get("round_trips", []))
        pf.peak_equity = float(st.get("peak_equity", pf.peak_equity))
        pf.last_price = {s: float(v) for s, v in st.get("last_price", {}).items()}
        pf.breaker_tripped = bool(st.get("breaker_tripped", False))

    def save_state(self):
        path = self._state_file
        if not path:
            return
        pf = self.agents["portfolio"]
        st = {
            "cycle": self.cycle,
            "cash": pf.cash,
            "positions": pf.positions,
            "trades": pf.trades[-200:],
            "round_trips": pf.round_trips[-200:],
            "peak_equity": pf.peak_equity,
            "last_price": pf.last_price,
            "breaker_tripped": pf.breaker_tripped,
        }
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, path)  # atomic swap
        except OSError:
            pass  # persistence is best-effort; trading continues in memory

    # ---------------- fault bell (R5) ----------------

    def note_fault(self, exc):
        """Ring the fault bell. Called by the scheduler loop when a cycle
        raises; the loop keeps running, so the bell RE-ARMS after every
        fault instead of dying silently. Cleared by the next good cycle."""
        self.fault_active = True
        self.fault_count += 1
        self.last_fault = f"{type(exc).__name__}: {exc}"
        print(f"[engine] FAULT (#{self.fault_count}): {self.last_fault}")

    # ---------------- engine loop ----------------

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol.

        R3: each symbol's pipeline runs ONLY when its newest bar timestamp
        changed (the orchestrator enforces this; the engine stores the
        last-seen timestamps back). Duplicate cycles on the same candle -
        and with them duplicate signals and duplicate order intents - are
        suppressed at the source.
        """
        with self._lock:
            self.cycle += 1
            now = datetime.now(timezone.utc).isoformat()
            for sym in self.config.symbols:
                ctx = {"agents": self.agents, "cycle": self.cycle,
                       "symbol": sym, "time": now,
                       "last_bar_ts": self._last_bar_ts}
                out = self.agents["orchestrator"].run(ctx)
                if isinstance(out, dict) and out.get("processed") and out.get("bar_ts"):
                    self._last_bar_ts[sym] = out["bar_ts"]
            self.agents["monitor"].run({"agents": self.agents, "cycle": self.cycle,
                                        "engine": self})
            if self.cycle % 10 == 0:
                self.agents["report"].run({"agents": self.agents})
            if self.cycle % 20 == 0:
                self.save_state()
            # R5: a completed cycle clears the fault latch (bell re-arms)
            self.fault_active = False
            self.last_cycle_ts = time.time()

    def step(self):
        """One scheduler tick: the scheduler agent triggers a full cycle."""
        self.agents["scheduler"].run({"engine": self, "cycle": self.cycle})

    # ---------------- backtest (R2: fully decoupled) ----------------

    def run_backtest(self, bars=500, modes=None):
        """Replay the live pipeline over each symbol's history.

        v1.3 (R2): does NOT take the engine lock. The replay uses a fully
        isolated agent set (built inside the backtest agent), so live
        cycles keep running while this executes. A separate lock only
        serializes concurrent backtests.
        """
        with self._backtest_lock:
            results = {}
            for sym in self.config.symbols:
                feed = self.agents["data_feed"]
                if self.config.source == "simulator" or feed.real is None:
                    df = feed.sim.get_bars(sym).tail(bars).reset_index(drop=True)
                else:
                    df = feed.real.get_bars(sym, n=bars).reset_index(drop=True)
                out = self.agents["backtest"].run(
                    {"mode": "backtest", "symbol": sym, "bars": df,
                     "modes": modes, "agents": self.agents})
                results[sym] = {"backtest": out}
            results["_portfolio"] = self._multi_asset_summary(results)
            return results

    def _multi_asset_summary(self, results):
        """P2 #6: portfolio-level view across all backtested symbols."""
        finals, trades, rts, wins = [], 0, 0, 0
        for sym, res in results.items():
            if sym.startswith("_"):
                continue
            bt = res.get("backtest") or {}
            comp = bt.get("comparison") or {}
            if comp.get("strategy_final_equity") is not None:
                finals.append(comp["strategy_final_equity"])
            trades += int(bt.get("n_trades") or 0)
            rts += int(bt.get("n_round_trips") or 0)
            strat = bt.get("strategy") or {}
            if strat.get("win_rate_pct") is not None:
                wins += strat["win_rate_pct"]
        n_sym = max(len(finals), 1)
        beats = all((results[s]["backtest"]["comparison"]["beats_buy_hold"])
                    for s in results if not s.startswith("_")) if results else False
        return {"symbols": len(finals),
                "combined_final_equity": round(sum(finals), 2) if finals else None,
                "total_trades": trades,
                "total_round_trips": rts,
                "avg_win_rate_pct": round(wins / n_sym, 2),
                "all_beat_buy_hold": bool(beats and finals)}

    def start_backtest(self, bars=500, modes=None):
        """Kick off a backtest in a daemon thread; returns False if one is
        already running. Poll backtest_status() for progress/result."""
        with self._backtest_lock:
            if self.backtest_running:
                return False
            self.backtest_running = True
            self.backtest_error = None
        threading.Thread(target=self._backtest_job, args=(bars, modes),
                         daemon=True).start()
        return True

    def _backtest_job(self, bars, modes):
        try:
            self.backtest_result = self.run_backtest(bars, modes)
        except Exception as exc:
            self.backtest_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.backtest_running = False

    def backtest_status(self):
        return {"running": self.backtest_running,
                "error": self.backtest_error,
                "result": self.backtest_result}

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
            monitor = self.agents["monitor"]
            return {
                "cycle": self.cycle,
                "time": datetime.now(timezone.utc).isoformat(),
                "uptime_sec": round(time.time() - self.started_at, 1),
                "source": self.config.source,
                "symbols": self.config.symbols,
                "candles": candles,
                "prices": prices,
                "signals": self.agents["aggregator"].by_symbol,
                "agents": [a.snapshot() for a in self.agents.values()],
                "portfolio": pf.snapshot_portfolio(),
                "report": self.agents["report"].last_output,
                "health": monitor.last_output,
                "alarms": monitor.alarms(self),           # v1.3 (R5)
                "last_bar_ts": dict(self._last_bar_ts),   # v1.3 (R3)
                "research": {"entries": self.research.list(20),
                             "accepted": self.research.count("accepted"),
                             "rejected": self.research.count("rejected")},
            }
