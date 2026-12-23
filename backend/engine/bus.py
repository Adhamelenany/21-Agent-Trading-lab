"""Minimal in-process pub/sub event bus shared by all 21 agents.

v1.5.2 Final Integrity Closure (spec FIC-04 6.4): the bus participates
in the engine's cycle transaction. The engine snapshots/restores the
FULL history content on abort (a deque(maxlen) that rotates mid-cycle
cannot be repaired from lengths alone), and `subscribe()` is REFUSED
while a transaction is active - a subscriber registered mid-transaction
would observe (an effect no rollback can undo) cycle events that may end
up aborted. There are no production subscribers (pipeline.build_engine);
this guard keeps that invariant explicit instead of incidental.
"""
from collections import defaultdict, deque


class EventBus:
    def __init__(self, maxlen: int = 1000):
        self._subs = defaultdict(list)
        self.history = defaultdict(lambda: deque(maxlen=maxlen))
        # set/cleared by the engine around every cycle transaction
        self.transaction_active = False

    def subscribe(self, topic: str, handler):
        if self.transaction_active:
            raise RuntimeError(
                "subscribe() refused: an engine cycle transaction is "
                "active - a mid-transaction subscriber would observe "
                "events of a cycle that may be aborted (spec FIC-04)")
        self._subs[topic].append(handler)

    def publish(self, topic: str, payload):
        self.history[topic].append(payload)
        for handler in self._subs.get(topic, []):
            try:
                handler(payload)
            except Exception as exc:  # one bad subscriber must not kill the bus
                print(f"[bus] handler error on '{topic}': {exc}")

    def snapshot_contents(self):
        """FIC-04: the FULL content of every topic's history (not the
        lengths) - the rollback-safe capture for the cycle transaction."""
        return {t: list(d) for t, d in self.history.items()}

    def restore_contents(self, snap):
        """Restore the exact pre-transaction content of every topic."""
        for t in list(self.history.keys()):
            self.history[t].clear()
        for t, items in snap.items():
            self.history[t].clear()
            self.history[t].extend(items)
