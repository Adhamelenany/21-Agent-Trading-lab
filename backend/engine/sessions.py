"""Session Calendar Service (v1.5.2, spec P0-03) - the SINGLE source of
truth for market time. The Data Quality layer CONSUMES these answers and
never re-implements calendar logic (spec 5.2: "لا تجعل DataQualityAgent
يخمّن موعد الإغلاق").

What changed vs v1.5.1 (spec P0-03):
- EQUITY sessions are now defined in the MARKET's own timezone
  (America/New_York) with a DST-correct conversion to UTC - the old
  fixed 13:30-20:00 UTC window was wrong for half the year (DST) and
  wrong on holidays and early-close days (the code itself documented
  the gap).
- HOLIDAYS and EARLY CLOSES are explicit, from static NYSE tables with
  a DECLARED coverage window (spec 5.3c: a calendar must announce its
  limits, never claim a precision it does not have). Outside the
  coverage window the timezone/DST hours still apply, but the note
  reports that holiday coverage is unavailable - the DQ layer then
  treats freshness as UNPROVEN instead of asserting it.
- Distinct states: open / closed_weekend / closed_holiday /
  closed_overnight / unknown_class - a holiday is no longer reported
  as a generic "weekend" (spec 5.3e: staleness and closed-market are
  different facts).
- last_expected_session_close() walks the REAL calendar of the asset
  class: on a Saturday it returns the last ACTUAL session close (e.g.
  Friday 16:00 New York time converted to UTC), not a generic hour.
- FX stays a 24/5 UTC market (the interbank convention is UTC-based;
  there is no DST in the quoted convention) and CRYPTO is 24/7 - no
  equity calendar leaks into either (spec 5.3a).

Boundary convention (unchanged, errs toward "open"): the CLOSE minute
itself is still "open" (the final bar forms there); one minute later
the market is closed. Tests pin winter AND summer dates (spec 5.4).
"""
from datetime import date, datetime, timedelta, time as dtime, timezone
from zoneinfo import ZoneInfo

EQUITY_TZ = ZoneInfo("America/New_York")

# Declared coverage window of the NYSE holiday/early-close tables below
# (spec P0-03: "حدود التقويم معلنة"). Outside this window the session
# HOURS logic (timezone + DST + weekends) still applies, but holiday
# days are UNKNOWN - notes carry calendar_coverage="partial".
CALENDAR_COVERAGE = (date(2024, 1, 1), date(2027, 12, 31))

# NYSE regular holidays 2024-2027 (static table; the coverage window is
# declared above - this is deliberately NOT a claim of universal truth).
NYSE_HOLIDAYS = {
    # 2024
    date(2024, 1, 1), date(2024, 1, 15), date(2024, 2, 19),
    date(2024, 3, 29), date(2024, 5, 27), date(2024, 6, 19),
    date(2024, 7, 4), date(2024, 9, 2), date(2024, 11, 28),
    date(2024, 12, 25),
    # 2025 (incl. the Jan 9 2025 national day of mourning closure)
    date(2025, 1, 1), date(2025, 1, 9), date(2025, 1, 20),
    date(2025, 2, 17), date(2025, 4, 18), date(2025, 5, 26),
    date(2025, 6, 19), date(2025, 7, 4), date(2025, 9, 1),
    date(2025, 11, 27), date(2025, 12, 25),
    # 2026 (July 4 falls on Saturday -> observed Friday July 3)
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027 (June 19 Saturday -> observed Friday June 18; July 4 Sunday
    # -> observed Monday July 5; Christmas Dec 25 Saturday -> Dec 24)
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
}

# NYSE early-close days (13:00 New York time) inside the coverage window.
NYSE_EARLY_CLOSES = {
    date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24),
    date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
}

EQUITY_OPEN = dtime(9, 30)
EQUITY_CLOSE = dtime(16, 0)
EQUITY_EARLY_CLOSE = dtime(13, 0)


def is_weekend(dt):
    return dt.weekday() >= 5          # Saturday=5, Sunday=6


def _to_utc(dt):
    """Normalise any aware/naive input to an aware UTC datetime (naive
    input is interpreted as UTC - the historical convention)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _equity_close_utc(day):
    """The UTC close moment of an equity session on `day` (holiday and
    weekend checks are the caller's responsibility). DST-CORRECT: the
    session hours are defined in New York time and converted with the
    zone rule of THAT date (spec P0-03 5.3b)."""
    close_local = EQUITY_EARLY_CLOSE if day in NYSE_EARLY_CLOSES \
        else EQUITY_CLOSE
    close_ny = datetime.combine(day, close_local, tzinfo=EQUITY_TZ)
    return close_ny.astimezone(timezone.utc)


def _calendar_note(day, partial):
    return ("holiday_calendar=partial (coverage "
            f"{CALENDAR_COVERAGE[0]}..{CALENDAR_COVERAGE[1]})"
            if partial else f"holiday_calendar=full ({day})")


def _in_coverage(day):
    return CALENDAR_COVERAGE[0] <= day <= CALENDAR_COVERAGE[1]


def session_assessment(asset_class, now=None):
    """v1.5.2 (spec P0-09/8.1): ONE structured session assessment with the
    three facts SEPARATED - session_open vs calendar_coverage vs
    freshness_provable. The old single `state` string hid that a market
    could be in-session while the holiday table could not prove it is a
    trading day. Consumers (DQ, engine health, backtest) read THIS dict
    and never re-implement calendar logic.

    calendar_trust (the entry-gate key):
    - "verified":      timing AND calendar are inside declared coverage;
    - "partial":       session hours are known but holiday/early-close
                       coverage does not reach the day in question
                       (outside CALENDAR_COVERAGE) - a NEW entry cannot
                       be proven to be a trading-day decision;
    - "unknown":       no trusted template for the asset class;
    - "not_applicable": the class does not need a traditional session
                       calendar per the project contract (crypto 24/7),
                       outage/staleness stays a separate DQ finding.
    """
    now = _to_utc(now or datetime.now(timezone.utc))
    cls = (asset_class or "").lower()
    state, note = session_context(cls, now)
    if cls == "crypto":
        return {"session_open": True, "state": state,
                "calendar_coverage": "not_applicable",
                "calendar_trust": "not_applicable",
                "freshness_provable": True,
                "note": note}
    if cls == "fx":
        # declared 24/5 UTC convention - no equity DST leak (T123)
        return {"session_open": state == "open", "state": state,
                "calendar_coverage": "full",
                "calendar_trust": "verified",
                "freshness_provable": True,
                "note": note}
    if cls == "equity":
        day = now.astimezone(EQUITY_TZ).date()
        covered = _in_coverage(day)
        return {"session_open": state == "open", "state": state,
                "calendar_coverage": "full" if covered else "partial",
                "calendar_trust": "verified" if covered else "partial",
                "freshness_provable": covered,
                "note": note}
    return {"session_open": False, "state": state,
            "calendar_coverage": "none",
            "calendar_trust": "unknown",
            "freshness_provable": False,
            "note": note}


def session_context(asset_class, now=None):
    """(state, note) for the symbol's class at `now` (UTC-aware or
    naive-UTC). States: open | closed_weekend | closed_holiday |
    closed_overnight | unknown_class."""
    now = _to_utc(now or datetime.now(timezone.utc))
    cls = (asset_class or "").lower()
    if cls == "crypto":
        return "open", "crypto trades 24/7 (provider outages are a DQ matter, not a session)"
    if cls == "fx":
        # 24/5: closed from Friday 22:00 UTC to Sunday 22:00 UTC
        if is_weekend(now):
            if now.weekday() == 6 and now.hour >= 22:
                return "open", "fx reopens Sunday 22:00 UTC"
            return "closed_weekend", "fx market weekend (Fri 22:00 - Sun 22:00 UTC)"
        if now.weekday() == 4 and (now.hour, now.minute) >= (22, 0):
            return "closed_weekend", "fx market weekend (Fri 22:00 - Sun 22:00 UTC)"
        return "open", "fx trades 24/5"
    if cls == "equity":
        day = now.astimezone(EQUITY_TZ).date()
        partial = not _in_coverage(day)
        if is_weekend(now.astimezone(EQUITY_TZ)):
            return "closed_weekend", "US cash session: weekend"
        if day in NYSE_HOLIDAYS:
            return "closed_holiday", f"US cash session: market holiday {day}"
        local_minutes = (now.astimezone(EQUITY_TZ).hour * 60
                         + now.astimezone(EQUITY_TZ).minute)
        open_min = EQUITY_OPEN.hour * 60 + EQUITY_OPEN.minute
        close_t = EQUITY_EARLY_CLOSE if day in NYSE_EARLY_CLOSES else EQUITY_CLOSE
        close_min = close_t.hour * 60 + close_t.minute
        if open_min <= local_minutes <= close_min:
            note = (f"US cash session 09:30-{close_t.strftime('%H:%M')} "
                    f"America/New_York (early close)" if close_t is EQUITY_EARLY_CLOSE
                    else "US cash session 09:30-16:00 America/New_York (DST-correct)")
            return "open", f"{note}; {_calendar_note(day, partial)}"
        return "closed_overnight", (
            f"US cash session: outside 09:30-{close_t.strftime('%H:%M')} "
            f"America/New_York; {_calendar_note(day, partial)}")
    return "unknown_class", "no session template for this asset class"


def last_expected_session_close(asset_class, now=None):
    """The most recent moment the session for this class was expected to
    have produced a fresh bar - according to the REAL calendar of the
    class (spec P0-03 5.3d: no generic fixed hour, no weekend jump to a
    generic 22:00). On a Saturday, equities return the last ACTUAL
    session close (Friday 16:00 New York time in UTC); fx returns its
    own Friday 22:00 UTC close."""
    now = _to_utc(now or datetime.now(timezone.utc))
    state, _ = session_context(asset_class, now)
    cls = (asset_class or "").lower()
    if state == "open" or cls == "crypto":
        return now
    if cls == "fx":
        # walk back to the last Friday 22:00 UTC close
        day = now.date()
        while day.weekday() != 4:            # Friday
            day = day - timedelta(days=1)
        close = datetime.combine(day, dtime(22, 0), tzinfo=timezone.utc)
        return close if close <= now else \
            datetime.combine(day - timedelta(days=7), dtime(22, 0),
                             tzinfo=timezone.utc)
    if cls == "equity":
        # walk back (max 10 days) over weekends AND holidays to the last
        # actual session close in the market's timezone (DST-correct)
        day = now.astimezone(EQUITY_TZ).date()
        for _ in range(10):
            if not is_weekend(day) and day not in NYSE_HOLIDAYS:
                close = _equity_close_utc(day)
                if close <= now:
                    return close
            day = day - timedelta(days=1)
        return now                            # exhausted: no provable close
    return now
