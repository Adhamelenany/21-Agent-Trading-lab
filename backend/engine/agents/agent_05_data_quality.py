"""Agent 05/21 - Data Quality (analytical).

v1.3: full OHLCV integrity gate. The old version only dropped NaN/non-
positive closes, so an analyst could vote with high confidence on bars
that were structurally impossible (high < close), duplicated, out of
order, or stale. Checks now cover:
- NaN rows / non-positive prices in open/high/low/close (dropped);
- OHLC structure: high >= max(open, close), low <= min(open, close),
  high >= low (violations dropped - impossible bars);
- volume missing or negative (repaired to 0.0, counted);
- duplicate timestamps (deduplicated, keep last) and a non-monotonic
  index (counted);
- unexpected time gaps (> 5x the median bar interval - REPORTED only:
  sessions genuinely gap, dropping bars would silently misalign);
- staleness of the last bar vs wall clock (live mode only; replay /
  backtest contexts are exempt - their timestamps are historical).
Violating price rows are dropped, duplicates deduplicated; the remaining
findings are REPORTED via ctx["data_quality"] so downstream agents and
the dashboard can see when an input is degraded instead of silently
trusting it.

v1.4: a DatetimeIndex is PRESERVED end to end - the old unconditional
reset_index silently broke every session-aware feature downstream
(vwap_session fell back to a rolling window) and made the new
multi-timeframe context impossible. ctx["data_quality"] is now also
enforced downstream: the risk manager blocks NEW orders on degraded
input (acceptance #2), while risk-reducing orders still pass.

v1.5 (spec 4.6/5.1): findings land in ONE accumulating, monotonic
DataQualityState per symbol (contracts.DataQualityState): corrupt OHLC /
duplicate timestamps / staleness BLOCK new entries; volume problems
degrade confidence only; repairs are never silent (repaired_fields +
rows_in/rows_out); the state reaches the risk manager and health via
ctx["data_quality_state"] and persists across cycles until an explicit
reset.

v1.5.1 (spec P0-09/P1-02/P1-06):
- a MISSING volume column is an explicit degraded finding
  (volume_missing), never a crash and never a silent zero; the NaN
  column stays NaN (absence is not converted), volume-dependent features
  are marked invalid downstream and the flow agent abstains (T49/T50);
- recovery is an explicit process: only after config.dq_recovery_bars
  CONSECUTIVE clean bars does the severity step down one level, and
  every recovery/reset is recorded (P1-02);
- staleness is SESSION-AWARE (P1-06): a correctly closed market whose
  last bar is consistent with the normal session close is reported as
  market_closed, never stale (T54); only an open session can render a
  staleness verdict.

v1.5.2-RC-03.1 (spec RC031-P0-01/P0-03/P1-02):
- the contract seeds are fail-closed: only the DECLARED replay mode
  (execution_mode="replay") may seed event/feed facts, and even there
  the finality comes from the PRODUCER's declaration (bar_final=True),
  never from a missing field; the legacy bare ctx["replay"] flag no
  longer upgrades anything to final.
- stop_evaluation_eligible is an INDEPENDENT verdict with its own
  reason list (stop_evaluation_reason_codes) - no longer a copy of
  price_execution_eligible (spec RC031-P0-03 5.2).
"""
from datetime import datetime, timezone

import pandas as pd

from ..base_agent import BaseAgent
from ..contracts import (DataQualityState, canonical_payload_fingerprint,
                         validate_attempt_conflict_evidence)
from ..sessions import (session_context, session_assessment,
                        last_expected_session_close)

CORE = ["open", "high", "low", "close"]


def _ok_severity(st):
    return st.severity if st.severity != "ok" else "warn"


class DataQualityAgent(BaseAgent):
    id = "data_quality"
    name = "Data Quality"
    role = "analytical"
    description = "Validates OHLCV data (structure, duplicates, gaps, staleness) before analysis."

    def __init__(self, bus, config):
        super().__init__(bus, config)
        self.states = {}   # symbol -> DataQualityState (persists across cycles)
        # v1.5.2-RC-03.2 (spec 18): the LAST eligibility contract per
        # symbol is a first-class health fact (incl.
        # event_acceptance_eligible and the attempt-conflict state).
        self.last_contracts = {}

    def state_for(self, symbol):
        if symbol not in self.states:
            self.states[symbol] = DataQualityState(symbol)
        return self.states[symbol]

    def reset_symbol(self, symbol):
        """Explicit re-validation (never called implicitly)."""
        self.states[symbol] = DataQualityState(symbol)

    def _eligibility_contract(self, ctx, st, issues, status, rows_in, rows_out,
                              served_fingerprint=None):
        """v1.5.2-RC-02 (spec 4 + 5.3 Phase D): the EXPLICIT eligibility
        contract for this cycle's candle - the state dictionary the spec
        section 4 mandates. The DEFAULT for mark_eligible is False: a
        caller that does not provide the identity/finality seeds (the
        engine's classification phases) can never accidentally become
        mark-eligible. All eligibility facts are INDEPENDENT.

        Seeds (set by the engine):
        - ctx["event_status"]:     new | duplicate | late | revision | invalid
        - ctx["feed_finality"]:    final | provisional | unknown
        - ctx["price_integrity"]:  valid | invalid | unknown

        v1.5.2-RC-03 (spec RC03-P0-01 3.3/3.4): the contract now carries
        the EXECUTION facts as separate, independently-named fields -
        mark_eligible is NOT an execution permission:
        - freshness_eligible:       the freshness verdict passed for this
          candle (no stale finding; the calendar could be assessed). In a
          declared replay the historical timeline IS the declared clock.
        - price_execution_eligible: the current OHLC may drive ANY price-
          dependent execution (pending fills AND stop evaluation).
        - stop_evaluation_eligible: High/Low/Open may be checked to
          trigger a protection stop.
        plus the audit metadata the spec 3.4 mandates (checked_at,
        bar_ts, event_id, timeframe, execution_mode, feed_source,
        finality_confidence) and the DISTINCT execution reason codes.
        """
        from datetime import datetime as _dt, timezone as _tz
        event_status = ctx.get("event_status")
        feed_finality = ctx.get("feed_finality")
        price_integrity = ctx.get("price_integrity")
        severe_bad = bool(issues.get("ohlc_violations") or issues.get("bad_prices")
                          or issues.get("nan_rows") or issues.get("duplicate_ts")
                          or issues.get("non_monotonic") or issues.get("stale_bar"))
        if price_integrity == "unknown" and severe_bad:
            price_integrity = "invalid"
        # Replay/backtest contexts: only a DECLARED replay (the closed-enum
        # execution_mode="replay" carried by the context) has no engine-side
        # classification phases. v1.5.2-RC-03.1 (spec RC031-P0-01 rule 4/5 +
        # P1-02): the legacy bare ctx["replay"] flag NEVER upgrades the
        # contract - a context without a declared mode stays "unknown"
        # (fail-closed, mark_eligible=False), never an implicit permission.
        # Even in a declared replay, feed_finality is NOT defaulted: the
        # replay exception exists because the PRODUCER declares the frames
        # final-only (ctx["bar_final"] is True, set by the backtest agent)
        # - a declared replay whose producer does not declare finality
        # stays unknown (T03/T06/T08).
        is_replay = ctx.get("execution_mode") == "replay"
        if event_status is None:
            event_status = "new" if is_replay else "unknown"
        if feed_finality is None:
            if is_replay and ctx.get("bar_final") is True:
                # DECLARED replay contract: the producer declares the
                # historical frames final-only - an explicit, tested
                # contract (spec RC031-P0-01 3.2 rule 5), never a guess
                # from a missing is_final field.
                feed_finality = "final"
            else:
                feed_finality = "unknown"
        if price_integrity is None:
            if is_replay:
                price_integrity = "invalid" if severe_bad else "valid"
            else:
                price_integrity = "invalid" if severe_bad else "unknown"
        reasons = []
        # spec 5.3 Phase D: the price-integrity verdict is the engine's
        # authoritative gate; the DQ frame findings can only REJECT, never
        # upgrade an invalid price to valid.
        if price_integrity == "invalid":
            reasons.append("price_integrity_invalid")
        if event_status != "new":
            reasons.append(f"event_{event_status}")
        if feed_finality != "final":
            reasons.append(f"feed_finality_{feed_finality}")
        if rows_in == 0 or rows_out == 0:
            reasons.append("empty_frame")
        if st.severity == "blocked":
            reasons.append("dq_blocked")
        # ---- v1.5.2-RC-03.2 (spec RC032-P0-03 6.2): THE ATTEMPT-CONFLICT
        # STATE MACHINE. The feed adapter (agent_04) OWNS the declaration;
        # DQ consumes the declared state - it never invents a verdict.
        # Closed enum: clear | conflicted | unknown | resolved |
        # not_applicable. A MISSING, wrong-typed or unrecognized value is
        # UNKNOWN - bool(None) can never turn absent evidence into
        # 'no conflict' (the RC032-P0-03 defect is closed).
        # - 'clear': the producer proves one resolved attempt
        #   (attempt ids + payload fingerprints declared).
        # - 'resolved': a prior conflict was resolved - the DECLARATION
        #   must carry the chosen attempt id AND its payload fingerprint;
        #   an unproven resolution is treated as unknown (fail-closed).
        # - 'not_applicable': allowed ONLY when the producer declares the
        #   single-result source contract (single_result_contract).
        # - 'conflicted' / anything else: unresolved -> the event FAILS
        #   acceptance (truth table: no Mark/Analysis/Entry/Commit).
        # DECLARED REPLAY exception (spec 6.2 rule 5 analog): a declared
        # replay (execution_mode="replay") whose documented contract
        # produces ONE deterministic payload per bar proves the single-
        # result source contract - the replay backtest path declares
        # not_applicable-by-contract instead of failing closed on a
        # missing envelope. It is the DECLARED mode that unlocks it,
        # never a guess from a missing field.
        ac = ctx.get("attempt_conflict")
        # ------------------------------------------------------------------
        # v1.5.2-RC032-PMRR (spec TIL-v1.5.2-RC032-PMRR-04 sec 4): the
        # CENTRAL AttemptConflictEvidence validator - one definition of
        # the acceptance policy, shared by every consumer. DQ recomputes
        # the canonical fingerprint of the SERVED payload (the frame as
        # it arrived, before any repair) and the validator proves the
        # declaration against it: a deficient or non-matching clear/
        # resolved becomes UNKNOWN (fail-closed), a malformed external
        # declaration is never upgraded, and an untrusted source can
        # never grant itself not_applicable.
        # ------------------------------------------------------------------
        ac_timeframe = ctx.get("timeframe") or \
            f"{self.config.bar_minutes:g}m"
        ac_state, ac_validation_errors, ac_pairs, ac_audit = \
            validate_attempt_conflict_evidence(
                ac, symbol=ctx.get("symbol"), timeframe=ac_timeframe,
                bar_ts=ctx.get("bar_ts"),
                expected_fingerprint=served_fingerprint,
                declared_replay=is_replay)
        ac_source = ac_audit.get("source")
        ac_attempt_ids = ac_audit.get("attempt_ids", [])
        ac_fingerprints = ac_audit.get("payload_fingerprints", [])
        conflict_reasons = []
        if ac_state in ("conflicted", "unknown"):
            conflict_reasons.append(f"attempt_conflict_{ac_state}")
        # NOTE: a PROVEN 'resolved' state passes (spec 6.2 rule 8) - it
        # appends no rejection reason; its proof travels in the contract
        # audit fields below.
        # ---- v1.5.2-RC-03.2 (spec P1-04 7.3): the TRUTH TABLE fact.
        # event_acceptance_eligible is THE quarantine-barrier fact -
        # computed BEFORE the entry-only reason codes are appended (the
        # original mark_eligible semantics is preserved: entry_calendar_*/
        # entry_dq_blocked never downgrade the mark/acceptance facts).
        reasons.extend(conflict_reasons)
        event_acceptance_eligible = not reasons
        mark_eligible = not reasons
        # ---- v1.5.2-RC032-PMRR (spec sec 5.2): THE UNIFIED TRUTH TABLE.
        # analysis_eligible and entry_eligible are now DERIVED FROM the
        # acceptance verdict - an event that failed acceptance (incl. an
        # unresolved attempt conflict) is NEVER analysis-eligible and
        # NEVER entry-eligible, no matter how clean the rest of the
        # candle looks. The old contradiction (acceptance NO while
        # analysis YES) is closed.
        analysis_eligible = (event_acceptance_eligible
                             and event_status == "new"
                             and price_integrity == "valid"
                             and feed_finality == "final"
                             and rows_out > 0)
        # entry_eligible is the INDEPENDENT decision gate handed to the
        # risk manager (spec 5.3 Phase G): a new EXPOSURE decision may be
        # born only from a provable calendar AND clean data - and only
        # after the event itself was accepted.
        entry_eligible = (analysis_eligible
                          and st.severity != "blocked"
                          and st.calendar_trust in ("verified",
                                                    "not_applicable"))
        if analysis_eligible and st.severity == "blocked":
            reasons.append("entry_dq_blocked")
        if analysis_eligible and st.calendar_trust not in (
                "verified", "not_applicable"):
            reasons.append(f"entry_calendar_{st.calendar_trust}")
        # ---- v1.5.2-RC-03 (spec RC03-P0-01 3.4): the EXECUTION facts ----
        stale_now = int(issues.get("stale_bar", 0) or 0) > 0
        cal_unknown = int(issues.get("calendar_unknown", 0) or 0) > 0
        cal_unproven = int(issues.get("calendar_unproven", 0) or 0) > 0
        if is_replay:
            # declared replay: the historical timeline is the DECLARED
            # clock - freshness is proven by the replay contract itself
            freshness_eligible = rows_out > 0
        else:
            freshness_eligible = (rows_out > 0 and not stale_now
                                  and not cal_unknown and not cal_unproven)
        conflict_bool = ac_state in ("conflicted", "unknown")
        exec_reasons = []
        if event_status != "new":
            exec_reasons.append(f"event_{event_status}")
        if price_integrity != "valid":
            exec_reasons.append("price_integrity_invalid")
        if feed_finality != "final":
            exec_reasons.append(f"feed_finality_{feed_finality}")
        if not freshness_eligible:
            exec_reasons.append("freshness_gate_failed")
        if rows_out == 0:
            exec_reasons.append("empty_frame")
        if st.severity == "blocked":
            exec_reasons.append("dq_blocked")
        if conflict_bool:
            exec_reasons.append(f"attempt_conflict_{ac_state}")
        elif ac_state == "resolved":
            exec_reasons.append("attempt_conflict_resolved")
        price_execution_eligible = not exec_reasons
        # v1.5.2-RC-03.1 (spec RC031-P0-03 5.2): stop_evaluation_eligible is
        # an INDEPENDENT verdict, no longer copied from
        # price_execution_eligible. Reading OHLC to decide whether a stop
        # level was touched requires the candle to be a NEW, valid, FINAL
        # event with a non-empty, non-blocked frame - but it does NOT
        # require the fill-side freshness gate or the attempt-conflict
        # gate: whether the market touched a protection level is a fact
        # about the candle's range, and the two permissions answer two
        # DIFFERENT questions (5.4: the tests must exercise verdicts that
        # differ - a same-value contract proves nothing).
        stop_reasons = []
        if event_status != "new":
            stop_reasons.append(f"event_{event_status}")
        if price_integrity != "valid":
            stop_reasons.append("price_integrity_invalid")
        if feed_finality != "final":
            stop_reasons.append(f"feed_finality_{feed_finality}")
        if rows_out == 0:
            stop_reasons.append("empty_frame")
        if st.severity == "blocked":
            stop_reasons.append("dq_blocked")
        stop_evaluation_eligible = not stop_reasons
        contract = {"event_status": event_status,
                    "feed_finality": feed_finality,
                    "price_integrity": price_integrity,
                    "mark_eligible": bool(mark_eligible),
                    # RC032-P1-04 7.3: THE quarantine-barrier fact -
                    # acceptance fails on ANY truth-table rejection row
                    # (finality unknown, provisional, OHLC invalid,
                    # stale, DQ blocked, attempt conflict unresolved).
                    "event_acceptance_eligible":
                        bool(event_acceptance_eligible),
                    "analysis_eligible": bool(analysis_eligible),
                    "entry_eligible": bool(entry_eligible),
                    "freshness_eligible": bool(freshness_eligible),
                    "price_execution_eligible": bool(price_execution_eligible),
                    "stop_evaluation_eligible": bool(stop_evaluation_eligible),
                    "calendar_trust": st.calendar_trust,
                    "session_state": st.session_state,
                    "reason_codes": sorted(set(reasons)),
                    # RC032-PMRR spec 5.3: the SEPARATED reason lists -
                    # each permission cites its own refusal reasons and
                    # no list stands in for another.
                    "acceptance_reason_codes": sorted(set(reasons)),
                    "analysis_reason_codes": sorted(set(
                        list(reasons) +
                        ([] if analysis_eligible else
                         (["price_integrity_unknown"]
                          if price_integrity == "unknown" else [])))),
                    "entry_reason_codes": sorted(set(
                        list(reasons) +
                        ([] if entry_eligible else
                         (["entry_dq_blocked"]
                          if analysis_eligible and st.severity == "blocked"
                          else []) +
                         ([f"entry_calendar_{st.calendar_trust}"]
                          if analysis_eligible and st.calendar_trust
                          not in ("verified", "not_applicable")
                          else [])))),
                    # RC03-P0-01 3.4: the execution refusal reasons are a
                    # SEPARATE list - a mark/entry refusal reason must not
                    # be confused with an execution refusal reason.
                    "execution_reason_codes": sorted(set(exec_reasons)),
                    # RC031-P0-03 5.2: the stop-evaluation refusal reasons
                    # are a THIRD list - the independent verdict is
                    # auditable on its own terms (a stop refusal must not
                    # be confused with a fill refusal).
                    "stop_evaluation_reason_codes": sorted(set(stop_reasons)),
                    # RC03-P0-01 3.4: the contract audit metadata
                    "checked_at": _dt.now(_tz.utc).isoformat(),
                    "bar_ts": ctx.get("bar_ts"),
                    "event_id": ctx.get("event_id"),
                    "timeframe": ctx.get("timeframe"),
                    "execution_mode": ctx.get("execution_mode"),
                    "feed_source": ctx.get("meta_source")
                                   or ("replay" if is_replay else None),
                    "finality_confidence": (1.0 if feed_finality == "final"
                                            else 0.0),
                    # RC032-P0-03 6.2: the attempt-conflict audit trail -
                    # the declared state, its producer, the attempt ids
                    # and payload fingerprints it declared.
                    "attempt_conflict_state": ac_state,
                    "attempt_conflict_source": ac_source,
                    "attempt_conflict_attempt_ids": ac_attempt_ids,
                    "attempt_conflict_payload_fingerprints":
                        ac_fingerprints,
                    # RC032-PMRR spec 4.3: the validator's refusal
                    # reasons are first-class audit facts - a deficient
                    # declaration is explainable, never silently downgraded.
                    "attempt_conflict_validation_errors":
                        list(ac_validation_errors),
                    "attempt_conflict_served_fingerprint":
                        served_fingerprint}
        ctx["data_quality_contract"] = contract
        # RC032 spec 18: the per-symbol contract is a health fact.
        self.last_contracts[str(ctx.get("symbol", "?"))] = contract
        # the risk manager consumes the eligibility verdicts directly
        ctx["entry_eligible"] = bool(entry_eligible)
        ctx["mark_eligible"] = bool(mark_eligible)
        # RC032-P1-04: acceptance is a first-class context fact too
        ctx["event_acceptance_eligible"] = bool(
            event_acceptance_eligible)
        ctx["attempt_conflict_state"] = ac_state
        # RC03-P0-01: the execution eligibility verdicts travel as
        # first-class context facts too (defense in depth - Execution
        # re-reads the contract itself, never a possibly-stale flag)
        ctx["price_execution_eligible"] = bool(price_execution_eligible)
        ctx["stop_evaluation_eligible"] = bool(stop_evaluation_eligible)
        ctx["freshness_eligible"] = bool(freshness_eligible)
        return contract

    def process(self, ctx):
        df = ctx["bars"]
        rows_in = len(df)
        # v1.5.2-RC032-PMRR (spec sec 4.3): the canonical fingerprint of
        # the SERVED payload - computed on the frame AS IT ARRIVED,
        # before any repair or drop, over the SHARED scheme the Data
        # Feed used to declare its attempt evidence. The central
        # validator proves the declaration against THIS fingerprint.
        served_fingerprint = canonical_payload_fingerprint(
            df, symbol=ctx.get("symbol"),
            timeframe=ctx.get("timeframe") or
            f"{self.config.bar_minutes:g}m")
        st = self.state_for(ctx.get("symbol", "?"))
        issues = {"nan_rows": 0, "bad_prices": 0, "ohlc_violations": 0,
                  "bad_volume": 0, "duplicate_ts": 0, "non_monotonic": 0,
                  "time_gaps": 0, "stale_bar": 0, "volume_column_missing": 0,
                  "market_closed": 0, "calendar_unknown": 0,
                  "calendar_unproven": 0}
        # v1.5.1 (spec P0-09): volume is an OPTIONAL column - an asset or
        # provider may not offer it. Its ABSENCE is an explicit degraded
        # finding (volume_missing), never an exception and never a silent
        # zero; the price analyses continue, the flow vote abstains.
        volume_column_present = "volume" in df.columns
        if not volume_column_present and rows_in > 0 and \
                all(c in df.columns for c in CORE):
            issues["volume_column_missing"] = 1
            df = df.assign(volume=float("nan"))
        if rows_in == 0 or not all(c in df.columns for c in CORE):
            ctx["bars"] = df
            st.raise_severity("blocked", "empty_frame_or_missing_columns",
                              status="blocked")
            ctx["data_quality"] = {"ok": False, "issues": issues,
                                   "reason": "empty frame or missing columns",
                                   "severity": "blocked"}
            ctx["data_quality_state"] = st.to_dict()
            # v1.5.2-RC-02: an empty frame is NEVER mark/analysis/entry
            # eligible (the contract default is False - spec 5.3 Phase D).
            self._eligibility_contract(ctx, st, issues, "empty", rows_in, 0,
                                       served_fingerprint=served_fingerprint)
            return {"agent": "data_quality", "rows_in": int(rows_in),
                    "rows_out": 0, "issues": issues, "status": "empty"}

        # --- price sanity -------------------------------------------------
        nan_mask = df[CORE].isna().any(axis=1)
        issues["nan_rows"] = int(nan_mask.sum())
        bad_price_mask = (df[CORE] <= 0).any(axis=1)
        issues["bad_prices"] = int(bad_price_mask.sum())
        bad_ohlc = ((df["high"] < df[["open", "close"]].max(axis=1))
                    | (df["low"] > df[["open", "close"]].min(axis=1))
                    | (df["high"] < df["low"]))
        issues["ohlc_violations"] = int(bad_ohlc.sum())

        # --- volume (counted on the ORIGINAL frame: it is diagnostic, and
        #     rows dropped for price violations may also carry bad volume).
        #     v1.5.1 (P0-09): a missing COLUMN stays NaN - absence is never
        #     converted to a silent zero; only bad VALUES are repaired.
        vol_bad = df["volume"].isna() | (df["volume"] < 0)
        issues["bad_volume"] = int(vol_bad.sum())

        df = df[~(nan_mask | bad_price_mask | bad_ohlc)]
        if issues["volume_column_missing"]:
            # keep NaN (absence is explicit); the volume-dependent features
            # are marked invalid and the flow agent abstains
            df = df.assign(volume=df["volume"])
        else:
            df = df.assign(volume=df["volume"].fillna(0.0).clip(lower=0.0))

        # --- timestamp integrity ------------------------------------------
        idx = df.index
        if hasattr(idx, "duplicated"):
            issues["duplicate_ts"] = int(idx.duplicated().sum())
            df = df[~idx.duplicated(keep="last")]
        if isinstance(df.index, pd.DatetimeIndex):
            diffs = df.index.to_series().diff().dropna()
            issues["non_monotonic"] = int((diffs < pd.Timedelta(0)).sum())
            df = df[df.index.to_series().diff().fillna(pd.Timedelta(0)) >= pd.Timedelta(0)]
            diffs = df.index.to_series().diff().dropna()
            if len(diffs) and diffs.median() > pd.Timedelta(0):
                issues["time_gaps"] = int((diffs > 5 * diffs.median()).sum())
            # staleness: only meaningful in live mode - replay/backtest
            # contexts set ctx["replay"] (their timestamps are historical).
            # v1.5.1 (spec P1-06): SESSION-AWARE - a correctly closed market
            # (weekend / overnight) whose last bar is consistent with the
            # normal session close is reported as market_closed, NEVER as
            # stale data (T54); only an open session can render a
            # staleness verdict.
            # v1.5.2 (spec P0-03): the DQ layer consumes the Session
            # Calendar Service and NEVER guesses a close time itself. With
            # an unknown class/calendar there is NO freshness verdict:
            # freshness is UNPROVEN, the decision is fail-closed
            # (spec 5.3c: at-tafattul 'an al-qarar), and the abstention is
            # REPORTED (calendar_unknown), never silently skipped.
            # FIC-03 5.3/5.4 (fail-closed): EVERY live evaluation RESETS
            # the trust to "unknown" FIRST - a live assessment never
            # starts from not_applicable and never inherits verified from
            # a previous cycle. It is set to the assessed value ONLY after
            # a successful assessment; ANY exception (session_assessment,
            # normalisation, asset-class lookup) produces
            # calendar_trust="unknown" + reason code calendar_assessment_error
            # - the old `except ...: pass` left the PREVIOUS cycle's trust
            # standing and turned an unprovable calendar into an implicit
            # entry permission. not_applicable in live mode comes ONLY
            # from a successful assessment of a class the contract exempts
            # (crypto) - it never exempts freshness/provider checks.
            if not (ctx.get("replay")
                    or ctx.get("execution_mode") == "replay"):
                st.calendar_trust = "unknown"
                st.session_state = "unknown_class"
                st.calendar_coverage = None
                st.calendar_assessed_at = datetime.now(timezone.utc).isoformat()
                if "calendar_assessment_error" in st.reason_codes:
                    st.reason_codes.remove("calendar_assessment_error")
                try:
                    last = df.index[-1]
                    if last.tzinfo is None:
                        last = last.tz_localize(timezone.utc)
                    asset_class = self.config.symbol_class.get(ctx.get("symbol", ""), "")
                    # v1.5.2 (spec 5.5): the DECLARED deterministic clock -
                    # a fixed-anchor run judges freshness against ITS OWN
                    # timeline, never against wall clock (which would
                    # misreport every anchored bar as stale). None = live.
                    anchor = getattr(self.config, "dq_time_anchor", None)
                    if anchor:
                        # the declared deterministic clock ADVANCES with the
                        # engine cycle (one bar per cycle) so it tracks the
                        # simulated market timeline - a frozen clock would
                        # judge every later bar against a stale moment
                        dq_now = (pd.Timestamp(anchor, tz="UTC")
                                  + pd.Timedelta(
                                      minutes=float(ctx.get("cycle", 0))
                                      * float(self.config.bar_minutes))
                                  ).to_pydatetime()
                    else:
                        dq_now = datetime.now(timezone.utc)
                    # v1.5.2 (spec P0-09): the SINGLE structured assessment
                    # - session_open vs calendar_coverage vs freshness
                    # provability are three DIFFERENT facts (8.1). The trust
                    # grade lands on the DQ state as an explicit field; the
                    # risk manager turns partial/unknown into an entry gate.
                    ass = session_assessment(asset_class, dq_now)
                    st.calendar_trust = ass["calendar_trust"]
                    st.session_state = ass["state"]
                    st.calendar_coverage = ass["calendar_coverage"]
                    if ass["calendar_trust"] == "unknown":
                        issues["calendar_unknown"] = 1
                    if ass["calendar_trust"] in ("partial", "unknown"):
                        # no freshness verdict is possible: the holiday
                        # table cannot prove this date is a trading day
                        # (or there is no template at all). Reported as
                        # its OWN reason code - NOT folded into severity
                        # (spec 3.3: never mislabel unproven as corrupt).
                        issues["calendar_unproven"] = 1
                        if "calendar_unproven" not in st.reason_codes:
                            st.reason_codes.append("calendar_unproven")
                    elif ass["state"] != "open":
                        expected = last_expected_session_close(asset_class,
                                                               dq_now)
                        if last >= expected - pd.Timedelta(minutes=15):
                            issues["market_closed"] = 1
                        else:
                            issues["stale_bar"] = 1   # closed, but the last bar predates the close
                    else:
                        median = diffs.median() if len(diffs) else pd.Timedelta(minutes=1)
                        grace = max(5 * median, pd.Timedelta(minutes=5))
                        if dq_now - last > grace:
                            issues["stale_bar"] = 1
                except Exception as exc:
                    # FIC-03 5.3: ANY assessment failure is an auditable
                    # ABSTENTION (unknown trust), never a skipped check and
                    # never a stale value from a previous cycle. The
                    # exception is recorded on the state; no fresh entry
                    # decision can be born from an unprovable calendar.
                    st.calendar_trust = "unknown"
                    st.session_state = "unknown_class"
                    st.calendar_coverage = None
                    issues["calendar_unknown"] = 1
                    issues["calendar_unproven"] = 1
                    if "calendar_unproven" not in st.reason_codes:
                        st.reason_codes.append("calendar_unproven")
                    if "calendar_assessment_error" not in st.reason_codes:
                        st.reason_codes.append("calendar_assessment_error")
                    st._audit("calendar_assessment_error",
                              error=f"{type(exc).__name__}: {exc}"[:120])
        elif not (ctx.get("replay")
                  or ctx.get("execution_mode") == "replay") \
                and rows_in > 0 and \
                all(c in df.columns for c in CORE):
            # FIC-03 5.4.2: a LIVE frame whose index is NOT a
            # DatetimeIndex cannot prove freshness - trust is unknown
            # (fail-closed), never not_applicable and never stale-verified.
            st.calendar_trust = "unknown"
            st.session_state = "unknown_class"
            issues["calendar_unknown"] = 1
            issues["calendar_unproven"] = 1
            if "calendar_unproven" not in st.reason_codes:
                st.reason_codes.append("calendar_unproven")

        # v1.4: a DatetimeIndex is PRESERVED end to end. The unconditional
        # reset_index silently broke every session-aware feature downstream
        # (vwap_session fell back to a rolling window) and made the new
        # multi-timeframe context impossible.
        if not isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index(drop=True)
        ctx["bars"] = df

        severe = (issues["ohlc_violations"] + issues["bad_prices"]
                  + issues["duplicate_ts"] + issues["non_monotonic"]
                  + issues["stale_bar"])
        # v1.5.1 (P1-06): a market-closed finding is REPORTED but is not a
        # data-quality fault - it never degrades or blocks (T54).
        status = "ok" if rows_in == len(df) and severe == 0 else (
            "degraded" if severe else "cleaned")

        # v1.5 (spec 4.6/5.1): findings land in ONE accumulating, monotonic
        # DataQualityState per symbol. Corrupt OHLC / duplicate timestamps /
        # staleness BLOCK new entries; volume problems degrade confidence
        # only (volume-dependent features are flagged for eligibility).
        repairs = []
        if rows_in != len(df):
            repairs.append("rows_dropped")
        if issues["bad_volume"] and not issues["volume_column_missing"]:
            repairs.append("volume_repaired_to_zero")
        if issues["ohlc_violations"] or issues["bad_prices"] or issues["duplicate_ts"] \
                or issues["non_monotonic"] or issues["stale_bar"]:
            st.raise_severity("blocked", "corrupt_ohlc",
                              affected_features=["all"], status="blocked")
        if issues["volume_column_missing"]:
            # v1.5.1 (spec P0-09): explicit degraded finding - features that
            # read volume are ineligible this cycle, the flow agent abstains,
            # price analysis is unaffected (T49). No silent zero conversion.
            st.raise_severity("degraded", "volume_missing",
                              affected_features=["volume", "vwap", "obv"],
                              status="degraded")
        elif issues["bad_volume"]:
            st.raise_severity("degraded", "volume_missing",
                              affected_features=["volume", "vwap", "obv"],
                              status="degraded")
        if issues["time_gaps"]:
            st.raise_severity("warn", "time_gap", status="cleaned_usable")
        if repairs:
            st.raise_severity(_ok_severity(st), "repaired_rows", status=st.status)
        st.repaired_fields.extend(r for r in repairs if r not in st.repaired_fields)

        # v1.5.1 (spec P1-02): a fully clean pass counts toward the explicit
        # consecutive-clean-bars recovery; anything severe resets the count.
        if severe == 0 and issues["bad_volume"] == 0 and issues["volume_column_missing"] == 0:
            st.note_clean_bar()
            st.try_recover(int(getattr(self.config, "dq_recovery_bars", 20)))
        else:
            st.consecutive_good_bars = 0

        ctx["data_quality"] = {"ok": status == "ok" and st.severity == "ok",
                               "issues": issues,
                               "status": status,
                               "severity": st.severity,
                               "reason_codes": list(st.reason_codes),
                               "repaired_fields": list(st.repaired_fields),
                               "affected_features": list(st.affected_features),
                               "blocks_new_entries": st.blocks_new_entries(),
                               "confidence_factor": st.confidence_factor()}
        ctx["data_quality_state"] = st.to_dict()
        # v1.5.2-RC-02 (spec 5.3 Phase D): the explicit eligibility
        # contract travels with the cycle (mark/analysis/entry gates).
        self._eligibility_contract(ctx, st, issues, status, rows_in,
                                   len(df),
                                   served_fingerprint=served_fingerprint)
        return {"agent": "data_quality", "rows_in": int(rows_in),
                "rows_out": int(len(df)), "issues": issues,
                "status": status, "severity": st.severity}
