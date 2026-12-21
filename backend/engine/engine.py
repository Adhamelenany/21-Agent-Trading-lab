"""Core Engine: owns the 21 agents, the cycle loop and the API snapshot.

v1.1: a threading.Lock guards every state-mutating entry point (API
endpoints run in a thread pool and used to race on portfolio/positions),
and the portfolio state persists to JSON (config.persist_path) so a
restart no longer wipes cash, positions and the trade ledger.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone


class Engine:
    def __init__(self, config, bus, agents):
        self.config = config
        self.bus = bus
        self.agents = agents
        self.cycle = 0
        self.started_at = time.time()
        self._lock = threading.RLock()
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
        pf.positions = {s: {"qty": float(p["qty"]), "avg": float(p["avg"])}
                        for s, p in st.get("positions", {}).items()}
        pf.trades = list(st.get("trades", []))
        pf.peak_equity = float(st.get("peak_equity", pf.peak_equity))
        pf.last_price = {s: float(v) for s, v in st.get("last_price", {}).items()}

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
            "peak_equity": pf.peak_equity,
            "last_price": pf.last_price,
        }
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, path)  # atomic swap
        except OSError:
            pass  # persistence is best-effort; trading continues in memory

    # ---------------- engine loop ----------------

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol."""
        with self._lock:
            self.cycle += 1
            now = datetime.now(timezone.utc).isoformat()
            for sym in self.config.symbols:
                ctx = {"agents": self.agents, "cycle": self.cycle,
                       "symbol": sym, "time": now}
                self.agents["orchestrator"].run(ctx)
            self.agents["monitor"].run({"agents": self.agents, "cycle": self.cycle})
            if self.cycle % 10 == 0:
                self.agents["report"].run({"agents": self.agents})
            if self.cycle % 20 == 0:
                self.save_state()

    def step(self):
        """One scheduler tick: the scheduler agent triggers a full cycle."""
        self.agents["scheduler"].run({"engine": self, "cycle": self.cycle})

    def run_backtest(self, bars=500):
        """Replay the live pipeline over each symbol's history."""
        with self._lock:
            results = {}
            for sym in self.config.symbols:
                feed = self.agents["data_feed"]
                if self.config.source == "simulator" or feed.real is None:
                    df = feed.sim.get_bars(sym).tail(bars).reset_index(drop=True)
                else:
                    df = feed.real.get_bars(sym, n=bars).reset_index(drop=True)
                out = self.agents["backtest"].run(
                    {"mode": "backtest", "symbol": sym, "bars": df,
                     "agents": self.agents})
                results[sym] = {"backtest": out}
            return results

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
                "candles": candles,
                "prices": prices,
                "signals": self.agents["aggregator"].by_symbol,
                "agents": [a.snapshot() for a in self.agents.values()],
                "portfolio": pf.snapshot_portfolio(),
                "report": self.agents["report"].last_output,
                "health": self.agents["monitor"].last_output,
            }
