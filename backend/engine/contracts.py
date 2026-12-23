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
# v1.5.1 (spec P0-01): execution JOINS the critical list - a fill_phase
# exception must block new exposure exactly like a feed failure. The
# orchestrator records the failure; the risk manager still allows
# reduce/close (P0-02).
CRITICAL_AGENTS = ("data_feed", "data_quality", "feature_engineer", "execution")

# v1.5.1 (spec P0-03): conflict levels are ORDINAL, never compared by
# string equality. A configured block level blocks that level AND any
# stronger one (block=medium blocks medium and high).
CONFLICT_ORDER = {"low": 0, "medium": 1, "high": 2}


class DataQualityState:
    """Accumulating, monotonic data-quality state for one symbol (4.6/5.1).

    Dimensions (spec 5.1): price_integrity, time_integrity,
    volume_integrity, freshness - all findings land here as reason codes
    with a monotonic severity. Repairs are never silent: repaired_fields
    records what was changed and rows_out vs rows_in shows sample impact.

    v1.5.1 (spec P0-09/P1-02): missing volume is an explicit feature-
    eligibility finding (volume_missing reason code), never a crash and
    never a silent zero. Severity is monotonic for RAISES; recovery is an
    explicit, documented process - only after config.dq_recovery_bars
    CONSECUTIVE clean bars does the state step down one level, and every
    recovery/reset is recorded (who/when/why).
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
        # v1.5.1 (P1-02) recovery bookkeeping
        self.consecutive_good_bars = 0
        self.reset_reason = None
        self.reset_by = None
        self.reset_at = None
        # v1.5.1 hardening (item 7): bounded AUDIT TRAIL - every severity
        # raise, recovery step-down and explicit reset is recorded with a
        # timestamp so any blocked/degraded symbol is always explainable.
        # The trail travels inside to_dict/from_dict and therefore PERSISTS
        # across restarts (max 20 entries, oldest dropped).
        self.audit = []
        # v1.5.2 (spec P0-09): SEPARATE calendar/session evidence track -
        # never folded into severity (a missing calendar proof is not
        # corrupt-OHLC), but a REAL entry gate (the risk manager blocks
        # OPEN/INCREASE/REVERSE on partial/unknown). Values:
        # verified | partial | unknown | not_applicable. The default is
        # "not_applicable" so replay/backtest pipelines that never run
        # the live staleness branch are NOT calendar-gated; the DQ agent
        # sets the real value on every LIVE validation pass.
        self.calendar_trust = "not_applicable"

    def _audit(self, event, **detail):
        self.audit.append({"t": time.time(), "event": event, **detail})
        if len(self.audit) > 20:
            self.audit = self.audit[-20:]

    def raise_severity(self, severity, reason_code, affected_features=None,
                       repaired=None, status=None):
        raised = SEVERITY_ORDER.get(severity, 0) > SEVERITY_ORDER[self.severity]
        if raised:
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
        if raised:
            self._audit("severity_raised", severity=severity,
                        reason_code=reason_code)

    def note_clean_bar(self):
        """A clean validation pass: count consecutive good bars (P1-02)."""
        self.consecutive_good_bars += 1

    def try_recover(self, required_good_bars, by="auto_recovery"):
        """Explicit severity recovery (P1-02): only after enough
        consecutive clean bars, one level at a time, never silently -
        the recovery is recorded on the state itself. Returns True when
        the severity stepped down."""
        if self.severity == "ok" or self.consecutive_good_bars < required_good_bars:
            return False
        order = ["ok", "warn", "degraded", "blocked"]
        idx = order.index(self.severity)
        old_severity = self.severity
        self.severity = order[idx - 1]
        status_order = ["raw_valid", "cleaned_usable", "degraded", "blocked"]
        sidx = status_order.index(self.status)
        self.status = status_order[max(0, sidx - 1)]
        self.reset_reason = "consecutive_clean_bars"
        self.reset_by = by
        self.reset_at = time.time()
        self.consecutive_good_bars = 0
        # a recovered state keeps its reason_codes as an audit trail but
        # volume-only findings clear with the recovery
        if "volume_missing" in self.reason_codes and self.severity != "degraded":
            self.reason_codes.remove("volume_missing")
            for f in ("volume", "vwap", "obv"):
                if f in self.affected_features:
                    self.affected_features.remove(f)
        self.updated_at = time.time()
        self._audit("recovered", from_severity=old_severity,
                    to_severity=self.severity,
                    clean_bars=required_good_bars, by=by)
        return True

    def explicit_reset(self, by="manual", reason="operator reset"):
        """Documented manual reset (P1-02): who/when/why recorded."""
        old_severity = self.severity
        self.severity = "ok"
        self.status = "raw_valid"
        self.reason_codes = []
        self.affected_features = []
        self.repaired_fields = []
        self.consecutive_good_bars = 0
        self.reset_reason = reason
        self.reset_by = by
        self.reset_at = time.time()
        self.updated_at = time.time()
        self._audit("explicit_reset", from_severity=old_severity,
                    by=by, reason=reason)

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
                "freshness_age": round(self.freshness_age, 3),
                "consecutive_good_bars": int(self.consecutive_good_bars),
                "reset_reason": self.reset_reason,
                # v1.5.2 (spec P0-09): the calendar trust travels with the
                # state so the risk gate survives a restart (T125)
                "calendar_trust": self.calendar_trust,
                # v1.5.1 hardening (item 7): the audit trail persists with
                # the state (bounded to the last 10 entries per record)
                "audit": list(self.audit[-10:])}

    @classmethod
    def from_dict(cls, d):
        """Restore a persisted state (spec P1-01); unknown shapes reject."""
        if not isinstance(d, dict) or "symbol" not in d:
            raise ValueError("invalid DataQualityState record")
        st = cls(d["symbol"])
        if d.get("severity") not in ("ok", "warn", "degraded", "blocked", None):
            raise ValueError("invalid DQ severity")
        st.severity = d.get("severity") or "ok"
        if d.get("status") not in ("raw_valid", "cleaned_usable", "degraded", "blocked", None):
            raise ValueError("invalid DQ status")
        st.status = d.get("status") or "raw_valid"
        st.reason_codes = list(d.get("reason_codes") or [])
        st.affected_features = list(d.get("affected_features") or [])
        st.repaired_fields = list(d.get("repaired_fields") or [])
        st.freshness_age = float(d.get("freshness_age") or 0.0)
        st.consecutive_good_bars = int(d.get("consecutive_good_bars") or 0)
        # v1.5.2 (spec P0-09): calendar_trust restore - unknown values are
        # rejected as corrupt (fail-closed), not silently defaulted.
        trust = d.get("calendar_trust", "not_applicable")
        if trust not in ("verified", "partial", "unknown", "not_applicable"):
            raise ValueError("invalid DQ calendar_trust")
        st.calendar_trust = trust
        # v1.5.1 hardening (item 7): restore the audit trail (only dict
        # entries are accepted; anything else is dropped, not trusted)
        st.audit = [a for a in (d.get("audit") or []) if isinstance(a, dict)][-20:]
        return st
