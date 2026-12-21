"""Minimal in-process pub/sub event bus shared by all 21 agents."""
from collections import defaultdict, deque


class EventBus:
    def __init__(self, maxlen: int = 1000):
        self._subs = defaultdict(list)
        self.history = defaultdict(lambda: deque(maxlen=maxlen))

    def subscribe(self, topic: str, handler):
        self._subs[topic].append(handler)

    def publish(self, topic: str, payload):
        self.history[topic].append(payload)
        for handler in self._subs.get(topic, []):
            try:
                handler(payload)
            except Exception as exc:  # one bad subscriber must not kill the bus
                print(f"[bus] handler error on '{topic}': {exc}")
