"""v1.5 decision/data contracts (spec section 7).

These are the minimum structured contracts every cycle passes between
components, so no agent re-interprets implicit fields in its own way and
failures can never be mistaken for votes.

- AGENT_STATUSES: every agent result carries one via the "status" key.
  BaseAgent.run() tags successful outputs automatically; failures are
  tagged "error". Only "success" may enter a vote denominator. The
  v1.4 abstention convention (direction="abstain") stays first-class
  alongside it.
- DataQualityState: ONE accumulating quality state per symbol with
  monotonic severity - a later observation may upgrade it, never
  silently downgrade it. The Risk Manager consumes the same object the
  Data Quality agent wrote (and the anomaly agent raises when it
  detects a DATA anomaly - spec 4.6's missing link).
- MarketDataEnvelope: the metadata dict data_feed attaches as
  ctx["bar_meta"]; analytical agents may read it but never relabel it
  (the v1.4 replay path used to rewrite source to "replay").
"""
import time

SEVERITY_ORDER = {"ok": 0, "warn": 1, "degraded": 2, "blocked": 3}

AGENT_STATUSES = ("success", "abstain", "error", "skipped")

ENVELOPE_KEYS = ("symbol", "timeframe", "timestamp", "received_at", "source",
                 "venue", "is_final", "provider_event_id", "volume_type")

# Critical agents: a failure in any of these blocks NEW entries for the
# whole cycle (spec 4.5: failure is not neutrality). Risk reduction and
# position closing stay allowed.
CRITICAL_AGENTS = ("data_feed", "data_quality", "feature_engineer")


class DataQualityState:
    """Accumulating, monotonic data-quality state for one symbol (4.6/5.1).

    Dimensions (spec 5.1): price_integrity, time_integrity,
    volume_integrity, freshness - all findings land here as reason codes
    with a monotonic severity. Repairs are never silent: repaired_fields
    records what was changed and rows_out vs rows_in shows sample impact.
    """

    def __init__(self, symbol):
        self.symbol = symbol
        self.severity = "ok"
        self.status = "raw_valid"       # raw_valid | cleaned_usable | degraded | blocked
        self.reason_codes = []
        self.affected_features = []
        self.repaired_fields = []
        self.freshness_age = 0.0
        self.updated_at = None

    def raise_severity(self, severity, reason_code, affected_features=None,
                       repaired=None, status=None):
        if SEVERITY_ORDER.get(severity, 0) > SEVERITY_ORDER[self.severity]:
            self.severity = severity
        if status is not None:
            order = {"raw_valid": 0, "cleaned_usable": 1, "degraded": 2, "blocked": 3}
            if order.get(status, 0) > order.get(self.status, 0):
                self.status = status
        if reason_code and reason_code not in self.reason_codes:
            self.reason_codes.append(reason_code)
        for f in affected_features or []:
            if f not in self.affected_features:
                self.affected_features.append(f)
        for f in repaired or []:
            if f not in self.repaired_fields:
                self.repaired_fields.append(f)
        self.updated_at = time.time()

    def blocks_new_entries(self):
        """Spec 4.6: corrupt OHLC / non-finite prices / duplicate
        timestamps / stale feed -> no NEW entries. Volume-only problems
        degrade confidence instead (the risk manager applies the factor)."""
        return self.severity == "blocked"

    def confidence_factor(self):
        if self.severity == "blocked":
            return 0.0
        if self.severity == "degraded":
            return 0.7
        return 1.0

    def to_dict(self):
        return {"symbol": self.symbol, "severity": self.severity,
                "status": self.status, "reason_codes": list(self.reason_codes),
                "affected_features": list(self.affected_features),
                "repaired_fields": list(self.repaired_fields),
                "freshness_age": round(self.freshness_age, 3)}
