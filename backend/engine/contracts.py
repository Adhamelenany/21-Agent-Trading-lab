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
import hashlib
import json
import math
import time
from datetime import datetime, timezone

from .validation import (_finite_int, _finite_num, _parse_ts_str,
                         _str_list)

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


# --------------------------------------------------------------------------
# v1.5.2-RC032-PMRR (spec TIL-v1.5.2-RC032-PMRR-04 sec 4): THE CENTRAL
# ATTEMPT-CONFLICT EVIDENCE CONTRACT. One producer (the Data Feed adapter /
# the declaring provider), ONE validator (here), ONE canonical fingerprint
# scheme - no consumer re-interprets the declaration in its own way.
# --------------------------------------------------------------------------

# the CLOSED enum of the attempt-conflict states. Anything outside it is
# UNKNOWN downstream (fail-closed).
ATTEMPT_CONFLICT_STATES = ("clear", "conflicted", "unknown",
                           "resolved", "not_applicable")

# the sources ALLOWED to declare not_applicable (the single-result source
# contract): the internal adapters and the declared replay contract. An
# external injection path can never grant itself not_applicable just by
# sending single_result_contract=true (PMRR spec 4.3).
TRUSTED_CONTRACT_SOURCES = ("simulator", "real",
                            "declared_replay_single_result_contract")

_SHA256_HEX = set("0123456789abcdef")


def is_sha256_hex(value):
    """PMRR spec 4.2: a fingerprint is a 64-char lowercase hex SHA-256."""
    return (isinstance(value, str) and len(value) == 64
            and all(c in _SHA256_HEX for c in value))


def _parse_instant(value):
    """Parse a declaration timestamp (epoch seconds or ISO-8601) into an
    aware UTC datetime; None when unparseable."""
    import pandas as _pd
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(float(value)):
                return None
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            ts = _pd.Timestamp(value)
        except Exception:
            return None
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return ts.to_pydatetime()
    return None


def canonical_payload_fingerprint(df, symbol=None, timeframe=None):
    """PMRR spec 4.2: the SHA-256 fingerprint of the SERVED candle over a
    CANONICAL representation: symbol identity, timeframe, the bar
    timestamp and the OHLC (volume included when the source contract
    carries it). NaN/Infinity are REFUSED (the function returns None ->
    the declaration downstream is unknown, never a fingerprint of
    non-finite data). Returns None on any structural failure."""
    try:
        if df is None or len(df) == 0:
            return None
        row = df.iloc[-1]
        payload = {"symbol": None if symbol is None else str(symbol),
                   "timeframe": None if timeframe is None else str(timeframe),
                   "bar_ts": str(df.index[-1]) if len(df.index) else None}
        for k in ("open", "high", "low", "close", "volume"):
            if k not in df.columns:
                continue
            v = row.get(k)
            if v is None:
                payload[k] = None
                continue
            f = float(v)
            if not math.isfinite(f):
                return None
            payload[k] = f
        canonical = json.dumps(payload, sort_keys=True, allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception:
        return None


def _attempt_pairs(decl):
    """Extract the (attempt_id, payload_fingerprint) pairs from a
    declaration: either the explicit `attempts` list of dicts or the
    legacy parallel lists (paired by index, equal lengths required).
    PMRR spec 4.2: a DUPLICATE attempt_id bound to DIVERGENT payload
    fingerprints is corrupt evidence (the same id saw two different
    payloads) - rejected, never silently collapsed by a dict().
    Returns (pairs, errors)."""
    errors = []
    attempts = decl.get("attempts")
    if isinstance(attempts, list) and attempts:
        pairs = []
        for i, a in enumerate(attempts):
            if not isinstance(a, dict):
                errors.append(f"attempts[{i}] is not a dict")
                continue
            aid, fp = a.get("attempt_id"), a.get("payload_fingerprint")
            if not isinstance(aid, str) or not aid.strip():
                errors.append(f"attempts[{i}] attempt_id invalid")
                continue
            if not is_sha256_hex(fp):
                errors.append(f"attempts[{i}] payload_fingerprint "
                              "is not a 64-hex SHA-256")
                continue
            pairs.append((aid, fp))
        pairs, pair_errors = _dedupe_pairs(pairs)
        errors.extend(pair_errors)
        return pairs, errors
    ids = decl.get("attempt_ids") or []
    fps = decl.get("payload_fingerprints") or []
    if not isinstance(ids, (list, tuple)) or \
            not isinstance(fps, (list, tuple)):
        return [], ["attempt_ids/payload_fingerprints must be lists"]
    ids = [i for i in ids if i is not None]
    fps = [f for f in fps if f is not None]
    if len(ids) != len(fps):
        errors.append("attempt_ids and payload_fingerprints lengths differ")
        return [], errors
    pairs = []
    for aid, fp in zip(ids, fps):
        aid = str(aid)
        if not aid.strip():
            errors.append("an attempt_id is empty")
            continue
        if not is_sha256_hex(fp):
            errors.append("a payload_fingerprint is not a 64-hex SHA-256")
            continue
        pairs.append((aid, str(fp)))
    pairs, pair_errors = _dedupe_pairs(pairs)
    errors.extend(pair_errors)
    return pairs, errors


def _dedupe_pairs(pairs):
    """Collapse (id, fp) duplicates and REJECT a duplicate id that
    carries two different fingerprints (corrupt evidence - PMRR 4.2)."""
    errors, seen, out = [], {}, []
    for aid, fp in pairs:
        if aid in seen:
            if seen[aid] != fp:
                errors.append("attempt_conflict_duplicate_attempt_id_"
                              "divergent_payloads")
                continue
            continue                       # idempotent redelivery
        seen[aid] = fp
        out.append((aid, fp))
    return out, errors


def validate_attempt_conflict_evidence(decl, *, symbol, timeframe, bar_ts,
                                       expected_fingerprint,
                                       declared_replay=False,
                                       external_declaration=None):
    """THE CENTRAL VALIDATOR (PMRR spec 4.2/4.3). Returns
    (state, validation_errors, pairs, audit) where state is one of
    ATTEMPT_CONFLICT_STATES - a deficient or non-matching declaration
    becomes UNKNOWN (fail-closed), never clear, and the refusal reasons
    travel in validation_errors for the audit trail.

    Policy:
    - missing declaration: declared replay -> not_applicable (the
      documented single-result replay contract); otherwise unknown.
    - non-dict declaration / unknown state value -> unknown.
    - a known source + valid checked_at + matching event binding are
      REQUIRED for every state (binding compares only declared fields -
      a declaration that does not bind to THIS candle/symbol/timeframe
      is corrupt evidence).
    - clear: single_result_contract explicitly true, >=1 valid
      (attempt_id, SHA-256 fingerprint) pair, ONE distinct payload
      fingerprint across the pairs (divergent payloads are a CONFLICT,
      never a clear) and the declared fingerprint must match the ACTUAL
      served payload (recomputed).
    - conflicted: the source attempts and fingerprints are RETAINED
      (>=1 valid pair required); never re-classified to clear.
    - resolved: the chosen pair must exist AND the chosen fingerprint
      must be the fingerprint of THAT attempt id AND must match the
      payload actually delivered downstream.
    - not_applicable: single_result_contract true AND a trusted source
      contract AND PROVEN INTERNAL ORIGIN (external_declaration is
      False). The provenance flag is set by the Data Feed ADAPTER on
      its own envelope - a value the injected JSON can never grant
      itself (PMRR spec 4.3: an external injection path can never
      grant itself not_applicable, no matter what source string it
      claims). An unproven provenance (None) is fail-closed: unknown.
    - unknown: the default for absent/corrupt/failed evidence - never
      upgraded automatically.
    """
    errors, audit = [], {}
    if declared_replay and (decl is None or
                            (isinstance(decl, dict) and
                             decl.get("state") in (None, "not_applicable"))):
        # the declared replay contract (execution_mode="replay"): the
        # producer declares final-only, single-result frames - the mode
        # is the declaration, never a guess from a missing field.
        return ("not_applicable", [], [],
                {"source": "declared_replay_single_result_contract"})
    if decl is None:
        return ("unknown", ["attempt_conflict_missing_declaration"], [],
                {"source": None})
    if not isinstance(decl, dict):
        return ("unknown", ["attempt_conflict_not_a_dict"], [], {})
    raw_state = decl.get("state")
    source = decl.get("source")
    audit["source"] = source if isinstance(source, str) else None
    if raw_state not in ATTEMPT_CONFLICT_STATES or raw_state == "unknown":
        if raw_state != "unknown":
            errors.append(f"attempt_conflict_state_invalid: {raw_state!r}")
        return ("unknown", errors, [], audit)
    if not isinstance(source, str) or not source.strip():
        errors.append("attempt_conflict_source_missing")
    checked = decl.get("checked_at")
    if _parse_instant(checked) is None:
        errors.append("attempt_conflict_checked_at_unparseable")
    # event binding: a DECLARED binding that does not match THIS event's
    # symbol/timeframe/bar_ts is corrupt evidence (fail-closed).
    for field, expected in (("symbol", symbol), ("timeframe", timeframe),
                            ("bar_ts", bar_ts)):
        declared = decl.get(field)
        if declared is None or expected is None:
            continue
        if field == "bar_ts":
            d_i, e_i = _parse_instant(declared), _parse_instant(expected)
            if d_i is not None and e_i is not None:
                if d_i != e_i:
                    errors.append(f"attempt_conflict_{field}_mismatch")
                continue
        if str(declared) != str(expected):
            errors.append(f"attempt_conflict_{field}_mismatch")
    pairs, pair_errors = _attempt_pairs(decl)
    errors.extend(pair_errors)
    audit["attempt_ids"] = [p[0] for p in pairs]
    audit["payload_fingerprints"] = [p[1] for p in pairs]
    if raw_state == "clear":
        if decl.get("single_result_contract") is not True:
            errors.append("attempt_conflict_clear_without_"
                          "single_result_contract")
        if not pairs:
            errors.append("attempt_conflict_clear_without_attempts")
        elif len({fp for _, fp in pairs}) > 1:
            # PMRR spec 4.2: the attempt history itself reveals MORE
            # THAN ONE divergent payload - that is a CONFLICT, and a
            # clear verdict can never hide it (the served fingerprint
            # matching one of them does not resolve the divergence).
            errors.append("attempt_conflict_clear_with_divergent_payloads")
        elif expected_fingerprint is None:
            errors.append("attempt_conflict_fingerprint_extraction_failed")
        elif expected_fingerprint not in [p[1] for p in pairs]:
            errors.append("attempt_conflict_fingerprint_mismatch")
        if errors:
            return ("unknown", errors, pairs, audit)
        return ("clear", [], pairs, audit)
    if raw_state == "conflicted":
        # retain the source attempts; a conflicted declaration without
        # any valid attempt pair, with an unknown source, an unparseable
        # checked_at or a mismatched event binding is corrupt evidence
        # -> unknown (fail-closed), never a "valid" conflicted verdict.
        if not pairs:
            errors.append("attempt_conflict_conflicted_without_attempts")
        if errors:
            return ("unknown", errors, pairs, audit)
        return ("conflicted", [], pairs, audit)
    if raw_state == "resolved":
        chosen_id = decl.get("chosen_attempt_id")
        chosen_fp = decl.get("chosen_payload_fingerprint")
        if not isinstance(chosen_id, str) or not chosen_id.strip():
            errors.append("attempt_conflict_resolved_without_chosen_id")
        if not is_sha256_hex(chosen_fp):
            errors.append("attempt_conflict_resolved_fingerprint_invalid")
        pair_map = dict(pairs)
        if isinstance(chosen_id, str) and chosen_id in pair_map:
            if chosen_fp != pair_map[chosen_id]:
                errors.append("attempt_conflict_resolved_pair_mismatch")
        elif isinstance(chosen_id, str):
            errors.append("attempt_conflict_resolved_unknown_attempt_id")
        if expected_fingerprint is None:
            errors.append("attempt_conflict_fingerprint_extraction_failed")
        elif chosen_fp != expected_fingerprint:
            errors.append("attempt_conflict_resolved_payload_mismatch")
        if errors:
            return ("unknown", errors, pairs, audit)
        return ("resolved", [], pairs, audit)
    if raw_state == "not_applicable":
        if decl.get("single_result_contract") is not True:
            errors.append("attempt_conflict_not_applicable_without_"
                          "single_result_contract")
        if source not in TRUSTED_CONTRACT_SOURCES:
            errors.append("attempt_conflict_not_applicable_source_untrusted")
        # PMRR spec 4.3: not_applicable is bound to a PROVEN INTERNAL
        # ORIGIN. The provenance flag is asserted by the Data Feed
        # adapter on its envelope (a sibling field the injected JSON
        # cannot set); a self-declared source string proves nothing.
        if external_declaration is True:
            errors.append("attempt_conflict_not_applicable_"
                          "external_declaration")
        elif external_declaration is not False:
            errors.append("attempt_conflict_not_applicable_"
                          "provenance_unproven")
        if errors:
            return ("unknown", errors, pairs, audit)
        return ("not_applicable", [], pairs, audit)
    errors.append("attempt_conflict_state_unhandled")
    return ("unknown", errors, pairs, audit)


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
        # sets the real value on every LIVE validation pass, and RESETS
        # it to "unknown" at the START of every live assessment (spec
        # FIC-03: a live evaluation never starts from not_applicable and
        # never inherits verified from a previous cycle).
        self.calendar_trust = "not_applicable"
        # FIC-03 5.4.5: session/coverage are SEPARATE facts from trust
        # (verified does not mean open; not_applicable does not exempt
        # freshness). The risk decision carries them for auditability.
        self.session_state = None
        self.calendar_coverage = None
        self.calendar_assessed_at = None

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
                # FIC-03: the separated calendar facts travel with the
                # state (the risk decision cites them; a restart keeps
                # the last assessed session evidence for audit).
                "session_state": self.session_state,
                "calendar_coverage": self.calendar_coverage,
                "calendar_assessed_at": self.calendar_assessed_at,
                # v1.5.1 hardening (item 7): the audit trail persists with
                # the state (bounded to the last 10 entries per record)
                "audit": list(self.audit[-10:])}

    @classmethod
    def from_dict(cls, d):
        """Restore a persisted state (spec P1-01 + FIC-06): EVERY field
        passes the SHARED central validators (engine/validation.py) -
        no scattered float()/int() casts. NaN/Infinity/bool/negative
        values, non-string list items, non-dict audit entries and
        unparseable audit timestamps REFUSE THE WHOLE RECORD (fail-
        closed; the engine then refuses the full restore into SAFE mode
        instead of applying a half-recovered state). Unknown shapes
        reject."""
        if not isinstance(d, dict) or "symbol" not in d:
            raise ValueError("invalid DataQualityState record")
        symbol = d["symbol"]
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("DQ symbol must be a non-empty string")
        st = cls(symbol)
        if d.get("severity") not in ("ok", "warn", "degraded", "blocked", None):
            raise ValueError("invalid DQ severity")
        st.severity = d.get("severity") or "ok"
        if d.get("status") not in ("raw_valid", "cleaned_usable", "degraded", "blocked", None):
            raise ValueError("invalid DQ status")
        st.status = d.get("status") or "raw_valid"
        # FIC-06 8.2.5: list-of-string fields validate their ITEMS - a
        # non-string item is corrupt state, never silently coerced.
        st.reason_codes = _str_list(d.get("reason_codes"), "DQ reason_codes")
        st.affected_features = _str_list(d.get("affected_features"),
                                         "DQ affected_features")
        st.repaired_fields = _str_list(d.get("repaired_fields"),
                                       "DQ repaired_fields")
        # FIC-06 8.2.2/8.2.3: central validators - finite, non-negative;
        # an integer that is not bool and not fractional.
        st.freshness_age = _finite_num(d.get("freshness_age", 0.0),
                                       "DQ freshness_age", allow_negative=False)
        st.consecutive_good_bars = _finite_int(d.get("consecutive_good_bars", 0),
                                               "DQ consecutive_good_bars")
        # v1.5.2 (spec P0-09): calendar_trust restore - unknown values are
        # rejected as corrupt (fail-closed), not silently defaulted.
        trust = d.get("calendar_trust", "not_applicable")
        if trust not in ("verified", "partial", "unknown", "not_applicable"):
            raise ValueError("invalid DQ calendar_trust")
        st.calendar_trust = trust
        # FIC-03: the separated session facts validate against their
        # closed enums (None stays None - an old record legitimately has
        # no assessment yet).
        sess = d.get("session_state")
        if sess is not None and sess not in (
                "open", "closed_weekend", "closed_holiday",
                "closed_overnight", "unknown_class"):
            raise ValueError("invalid DQ session_state")
        st.session_state = sess
        cov = d.get("calendar_coverage")
        if cov is not None and cov not in (
                "full", "partial", "none", "not_applicable"):
            raise ValueError("invalid DQ calendar_coverage")
        st.calendar_coverage = cov
        ass_at = d.get("calendar_assessed_at")
        if ass_at is not None:
            _parse_ts_str(ass_at, "DQ calendar_assessed_at")
        st.calendar_assessed_at = ass_at
        # FIC-06 8.2.6: the audit trail is validated, not filtered - a
        # non-dict entry, a missing/unparseable timestamp or a non-string
        # event REFUSES the record (the caller enters SAFE mode and keeps
        # a diagnostic copy) instead of silently dropping the evidence.
        audit = []
        for i, a in enumerate(d.get("audit") or []):
            if not isinstance(a, dict):
                raise ValueError(f"DQ audit[{i}] is not a dict")
            t = a.get("t")
            if t is None:
                raise ValueError(f"DQ audit[{i}] has no timestamp")
            try:
                float(t)
                if float(t) != float(t):   # NaN check
                    raise ValueError("NaN timestamp")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"DQ audit[{i}] timestamp unparseable") from exc
            if not isinstance(a.get("event"), str):
                raise ValueError(f"DQ audit[{i}] event is not a string")
            audit.append(a)
        st.audit = audit[-20:]
        return st
