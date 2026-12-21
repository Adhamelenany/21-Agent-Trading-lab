"""Core Engine: owns the 21 agents, the cycle loop and the API snapshot."""
import time
from datetime import datetime, timezone


class Engine:
    def __init__(self, config, bus, agents):
        self.config = config
        self.bus = bus
        self.agents = agents
        self.cycle = 0
        self.started_at = time.time()

    def run_cycle(self):
        """One full analysis/execution cycle for every configured symbol."""
        self.cycle += 1
        now = datetime.now(timezone.utc).isoformat()
        for sym in self.config.symbols:
            ctx = {"agents": self.agents, "cycle": self.cycle, "symbol": sym, "time": now}
            self.agents["orchestrator"].run(ctx)
        self.agents["monitor"].run({"agents": self.agents, "cycle": self.cycle})
        if self.cycle % 10 == 0:
            self.agents["report"].run({"agents": self.agents})

    def step(self):
        """One scheduler tick: the scheduler agent triggers a full cycle."""
        self.agents["scheduler"].run({"engine": self, "cycle": self.cycle})

    def run_backtest(self, bars=500):
        """Run the vectorized backtest agent over each symbol's history."""
        results = {}
        for sym in self.config.symbols:
            feed = self.agents["data_feed"]
            if self.config.source == "simulator" or feed.real is None:
                df = feed.sim.get_bars(sym).tail(bars).reset_index(drop=True)
            else:
                df = feed.real.get_bars(sym, n=bars).reset_index(drop=True)
            out = self.agents["backtest"].run(
                {"mode": "backtest", "symbol": sym, "bars": df})
            self.agents["report"].run(
                {"equity": out.get("equity", []), "trades": out.get("trades", [])})
            results[sym] = {"backtest": out,
                            "report": self.agents["report"].last_output}
        return results

    def snapshot(self):
        """JSON-safe full state for the dashboard / REST API."""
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
