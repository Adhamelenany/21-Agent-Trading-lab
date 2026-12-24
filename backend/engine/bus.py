"""Minimal in-process pub/sub event bus shared by all 21 agents.

v1.5.2 Final Integrity Closure (spec FIC-04 6.4): the bus participates
in the engine's cycle transaction. The engine snapshots/restores the
FULL history content on abort (a deque(maxlen) that rotates mid-cycle
cannot be repaired from lengths alone), and `subscribe()` is REFUSED
while a transaction is active - a subscriber registered mid-transaction
would observe (an effect no rollback can undo) cycle events that may end
up aborted. There are no production subscribers (pipeline.build_engine);
this guard keeps that invariant explicit instead of incidental.

v1.5.2-RC-02 (spec P1-05 10.2): the no-unauthorized-subscriber rule is
an ENFORCED invariant, not a documented assumption:
- the ENGINE checks at cycle start that every non-empty subscription
  list is in `allowed_internal_subscribers` - an unauthorized external
  subscriber REFUSES THE CYCLE before any mutation;
- during an active transaction `publish()` does NOT invoke external
  handlers (a subscriber registered BEFORE the transaction would still
  be invoked by the old code - refusing only NEW subscriptions was not
  enough); every skipped invocation is counted and surfaced in health.
"""
from collections import defaultdict, deque


class EventBus:
    def __init__(self, maxlen: int = 1000):
        self._subs = defaultdict(list)
        self.history = defaultdict(lambda: deque(maxlen=maxlen))
        # set/cleared by the engine around every cycle transaction
        self.transaction_active = False
        # v1.5.2-RC-02 (spec P1-05 10.2): topics whose subscribers may be
        # invoked inside a cycle transaction. EMPTY by default - until a
        # specific internal consumer is explicitly declared here, NO
        # subscriber may observe a transaction (the full Outbox becomes
        # mandatory before any external integration).
        self.allowed_internal_subscribers = set()
        # count of publish() handler invocations SKIPPED because they were
        # unauthorized during an active transaction (a health fact, never
        # a silent drop).
        self.unauthorized_subscriber_refusals = 0

    def has_unauthorized_subscribers(self):
        """v1.5.2-RC-02 (spec P1-05): True when any subscription exists
        outside the explicitly-allowed internal set. The engine calls
        this BEFORE any cycle mutation and refuses the cycle on True."""
        return any(handlers and topic not in self.allowed_internal_subscribers
                   for topic, handlers in self._subs.items())

    def subscribe(self, topic: str, handler):
        if self.transaction_active:
            raise RuntimeError(
                "subscribe() refused: an engine cycle transaction is "
                "active - a mid-transaction subscriber would observe "
                "events of a cycle that may be aborted (spec FIC-04)")
        self._subs[topic].append(handler)

    def publish(self, topic: str, payload):
        self.history[topic].append(payload)
        handlers = self._subs.get(topic, [])
        if handlers and self.transaction_active and \
                topic not in self.allowed_internal_subscribers:
            # v1.5.2-RC-02 (spec P1-05 10.2): an external subscriber
            # invoked mid-transaction is an unrollback-able effect. It is
            # SKIPPED (not executed) and counted - never silently treated
            # as delivered.
            self.unauthorized_subscriber_refusals += len(handlers)
            print(f"[bus] {len(handlers)} unauthorized subscriber call(s) "
                  f"on '{topic}' skipped during the cycle transaction "
                  "(spec P1-05)")
            return
        for handler in handlers:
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
