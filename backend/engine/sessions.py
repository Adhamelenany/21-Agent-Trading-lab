"""Session-aware market calendar (v1.5.1, spec P1-06).

health_status used to measure the age of the last bar against a flat
`bar_minutes * limit` bound, so a CORRECTLY CLOSED market (weekend,
after-hours) looked like stale data and could raise the derived health
to degraded/critical - indistinguishable from a provider outage.

This module gives every asset class a minimal session template:

- crypto: 24/7 - always open;
- equity: US cash session (weekdays, 13:30-20:00 UTC; a documented
  approximation that ignores DST and half-days - it errs toward
  "open", so staleness is still reported during real outages);
- fx: 24/5 (opens Sunday 22:00 UTC, closes Friday 22:00 UTC).

`session_context` returns (state, note) where state is
"open" | "closed_weekend" | "closed_overnight" | "unknown_class".
Only "open" allows a staleness verdict; a closed context means the
engine reports market_closed instead of provider_stale and never
raises health critical for it (T54)."""
from datetime import datetime, timedelta, timezone


def is_weekend(dt):
    return dt.weekday() >= 5          # Saturday=5, Sunday=6


def session_context(asset_class, now=None):
    """(state, note) for the symbol's class at `now` (UTC)."""
    now = now or datetime.now(timezone.utc)
    cls = (asset_class or "").lower()
    if cls == "crypto":
        return "open", "crypto trades 24/7"
    if cls == "equity":
        if is_weekend(now):
            return "closed_weekend", "US cash session: weekend"
        minutes = now.hour * 60 + now.minute
        if 13 * 60 + 30 <= minutes <= 20 * 60:
            return "open", "US cash session 13:30-20:00 UTC"
        return "closed_overnight", "US cash session: outside 13:30-20:00 UTC"
    if cls == "fx":
        # 24/5: closed from Friday 22:00 UTC to Sunday 22:00 UTC
        if is_weekend(now):
            if now.weekday() == 6 and now.hour >= 22:
                return "open", "fx reopens Sunday 22:00 UTC"
            return "closed_weekend", "fx market weekend (Fri 22:00 - Sun 22:00 UTC)"
        if now.weekday() == 4 and (now.hour, now.minute) >= (22, 0):
            return "closed_weekend", "fx market weekend (Fri 22:00 - Sun 22:00 UTC)"
        return "open", "fx trades 24/5"
    return "unknown_class", "no session template for this asset class"


def last_expected_session_close(asset_class, now=None):
    """The most recent moment the session for this class was expected to
    have produced a fresh bar (approximate; used only to decide whether
    a closed market's last bar is consistent with a normal close)."""
    now = now or datetime.now(timezone.utc)
    state, _ = session_context(asset_class, now)
    if state == "open":
        return now
    if state == "closed_overnight":
        # same day 20:00 UTC if past it, otherwise the previous weekday
        close_today = now.replace(hour=20, minute=0, second=0, microsecond=0)
        if now >= close_today:
            return close_today
        day = now - timedelta(days=1)
        while day.weekday() >= 5:
            day = day - timedelta(days=1)
        return day.replace(hour=20, minute=0, second=0, microsecond=0)
    if state == "closed_weekend":
        day = now - timedelta(days=1)
        while day.weekday() >= 5:
            day = day - timedelta(days=1)
        return day.replace(hour=22, minute=0, second=0, microsecond=0)
    return now
