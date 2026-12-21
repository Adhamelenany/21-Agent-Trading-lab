"""BaseAgent: shared lifecycle for all 21 agents (status, timing, snapshot).

v1.3 (P2 #3 - agent independence): every agent now carries
- `hypothesis`: the falsifiable claim its signals rest on (one line, set
  by each agent class; shown in the dashboard and in the research ledger);
- `memory`: an independent research journal - the agent's own votes per
  symbol and, whenever a position fully closes, the realized net PnL of
  the trade so each analyst can later be graded against its own calls.
Agents do NOT share this memory: two analysts that read the same bars can
still diverge in what they believed and when.
"""
import time
import traceback
from collections import deque


class BaseAgent:
    # Subclasses override these
    id = "base"
    name = "Base Agent"
    role = "analytical"        # analytical | executive | orchestration
    description = ""
    hypothesis = ""            # v1.3: falsifiable claim behind this agent's signals

    def __init__(self, bus, config):
        self.bus = bus
        self.config = config
        self.status = "idle"          # idle | ok | error
        self.last_error = None
        self.last_output = None       # JSON-safe dict, shown in the dashboard
        self.last_run_ts = None
        self.last_ms = 0.0
        self.runs = 0
        # v1.3: independent research journal (vote history + graded outcomes)
        self.memory = deque(maxlen=300)
        if bus is not None:
            bus.subscribe("trade.closed", self._on_trade_closed)

    def _on_trade_closed(self, trade):
        """Grade this agent's most recent vote for the closed trade's symbol.

        The outcome travels on the bus (portfolio publishes trade.closed);
        each agent records it against ITS OWN last vote - the journal is
        private research memory, not shared state.
        """
        sym = trade.get("symbol")
        for entry in reversed(self.memory):
            if entry.get("kind") == "vote" and entry.get("symbol") == sym:
                self.memory.append({"kind": "outcome", "symbol": sym,
                                    "cycle": trade.get("closed_cycle"),
                                    "vote_direction": entry.get("direction"),
                                    "net_pnl": trade.get("net_pnl"),
                                    "bars_held": trade.get("bars_held")})
                break

    def remember_vote(self, ctx, direction, strength):
        """Agents with a vote call this each run to keep their own history."""
        self.memory.append({"kind": "vote", "symbol": ctx.get("symbol"),
                            "cycle": ctx.get("cycle"),
                            "direction": direction, "strength": strength,
                            "ts": time.time()})

    def run(self, ctx):
        """Execute one processing step; returns the agent output dict."""
        t0 = time.perf_counter()
        try:
            out = self.process(ctx)
            self.last_output = out
            self.status = "ok"
            if isinstance(out, dict):
                self.bus.publish(f"agent.{self.id}", out)
        except Exception as exc:
            self.status = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            out = {"agent": self.id, "error": self.last_error}
            traceback.print_exc()
        finally:
            self.last_run_ts = time.time()
            self.last_ms = (time.perf_counter() - t0) * 1000
            self.runs += 1
        return out

    def process(self, ctx):  # pragma: no cover - overridden by every agent
        raise NotImplementedError

    def snapshot(self):
        outcomes = [m for m in self.memory if m.get("kind") == "outcome"]
        graded = len(outcomes)
        wins = sum(1 for o in outcomes if (o.get("net_pnl") or 0) > 0)
        return {
            "id": self.id, "name": self.name, "role": self.role,
            "description": self.description, "hypothesis": self.hypothesis,
            "status": self.status,
            "runs": self.runs, "last_ms": round(self.last_ms, 2),
            "last_output": self.last_output, "last_error": self.last_error,
            "memory": {"votes": sum(1 for m in self.memory if m.get("kind") == "vote"),
                       "graded_trades": graded,
                       "own_win_rate": round(wins / graded, 3) if graded else None},
        }
