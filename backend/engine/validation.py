"""v1.5.2 Final Integrity Closure (spec FIC-01/02/06): THE shared
validation + identity module.

Every component (engine, contracts, tests) uses THESE validators - no
scattered float()/int() casts, which silently accept NaN, Infinity,
bools and numeric-looking garbage strings.

Contents:
- numeric/type validators (_finite_num, _finite_int, _strict_bool);
- timestamp normalisation (_norm_ts, _iso_utc) - every timestamp is
  normalised to an AWARE UTC value before any comparison or identity
  construction (naive/aware TypeError is impossible; unparseable input
  is a REFUSAL, never a silently skipped check);
- the versioned CANONICAL EVENT ID (FIC-02): evt:v2|SYMBOL|TIMEFRAME|TS
  - the timeframe is MANDATORY (the old default "1m" could stamp a 5m
  event with a 1m identity), the timestamp is normalised UTC, and the
  format version is part of the id itself so old-format records can be
  recognised (and explicitly migrated, never silently reinterpreted);
- canonical JSON (_canonical_json) for fingerprints (FIC-08).
"""
import math
import re

import pandas as pd

_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")

# The ONLY event-id format this engine accepts/produces (FIC-02 4.2).
EVENT_ID_VERSION = "evt:v2"
# Canonical set of timeframe labels (config.bar_minutes :g formatting).
_TIMEFRAME_RE = re.compile(r"^\d+(\.\d+)?[mhdw]$")


def _finite_num(value, field, allow_negative=True, allow_zero=True):
    """Validate ONE numeric state field and return it as a finite float.

    Rejects (with a field-specific message, no state is touched):
    - NaN / +Infinity / -Infinity (in JSON literals OR numeric strings);
    - bools (bool is a subclass of int in Python - 1 == True would pass
      a plain float() cast);
    - empty or non-numeric strings;
    - non-number types (dict/list/None)."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: bool is not a valid number")
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{field}: empty string is not a number")
        if not _NUM_RE.match(value.strip()):
            raise ValueError(f"{field}: {value[:40]!r} is not a plain number")
        value = float(value)
    if not isinstance(value, (int, float)):
        raise ValueError(f"{field}: {type(value).__name__} is not a number")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{field}: non-finite value (NaN/Infinity)")
    if not allow_negative and v < 0:
        raise ValueError(f"{field}: negative value violates the field contract")
    if not allow_zero and v == 0:
        raise ValueError(f"{field}: zero value violates the field contract")
    return v


def _finite_int(value, field, allow_negative=False):
    """Validate an integer state field (rejects bools and float debris)."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: bool is not a valid integer")
    if isinstance(value, str):
        if not re.match(r"^[+-]?\d+$", value.strip()):
            raise ValueError(f"{field}: {value[:40]!r} is not an integer")
        value = int(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise ValueError(f"{field}: {value!r} is not an integer")
        value = int(value)
    if not isinstance(value, int):
        raise ValueError(f"{field}: {type(value).__name__} is not an integer")
    if not allow_negative and value < 0:
        raise ValueError(f"{field}: negative value violates the field contract")
    return value


def _reject_json_constant(name):
    """Strict JSON decode hook: Python's json module ACCEPTS the
    non-standard literals NaN / Infinity / -Infinity by default, so a
    corrupt file could smuggle non-finite floats past the parser. With
    parse_constant wired to this hook they abort the load instead."""
    raise ValueError(f"non-standard JSON constant {name} in state file")


def _strict_bool(value, field):
    """A persisted BOOLEAN is true/false ONLY - bool("false") is True in
    Python and bool() coerces 0/1; both silently flip engine state."""
    if not isinstance(value, bool):
        raise ValueError(f"{field}: {value!r} is not a JSON boolean "
                         "(true/false only - no 0/1, no \"false\" strings)")
    return value


def _parse_ts_str(value, field):
    """A persisted timestamp must be a non-empty string that pandas can
    parse - unparseable garbage is refused, never trusted. Returns the
    ORIGINAL string (the persisted value is kept as written)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: timestamp must be a non-empty string")
    try:
        pd.Timestamp(value)
    except Exception as exc:
        raise ValueError(f"{field}: unparseable timestamp {value[:40]!r}") from exc
    return value


def _norm_ts(value, field):
    """Normalise a timestamp to an aware UTC pandas Timestamp. A NAIVE
    stamp is interpreted as UTC (the documented convention). An
    unparseable value is a REFUSAL, never a silently skipped check."""
    try:
        ts = pd.Timestamp(value)
    except Exception as exc:
        raise ValueError(f"{field}: unparseable timestamp {str(value)[:40]!r}") \
            from exc
    if pd.isna(ts):
        raise ValueError(f"{field}: unparseable timestamp {str(value)[:40]!r}")
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _iso_utc(value, field="timestamp"):
    """Canonical UTC ISO-8601 string for ANY parseable timestamp input.
    Naive input is interpreted as UTC - the same moment always produces
    the SAME string, so naive/aware equivalents share one identity."""
    return _norm_ts(value, field).isoformat()


def make_event_id(symbol, bar_ts, timeframe):
    """FIC-02: the STABLE, versioned identity of one market event.

    evt:v2|SYMBOL|TIMEFRAME|TIMESTAMP  (timestamp normalised UTC).

    The timeframe is MANDATORY - the old default "1m" silently stamped a
    5m/15m/60m event with a 1m identity when a caller forgot to pass it.
    The timestamp is normalised to UTC so a naive and an aware stamp of
    the same moment produce ONE identity, never two."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("event id: symbol must be a non-empty string")
    tf = str(timeframe)
    if not _TIMEFRAME_RE.match(tf):
        raise ValueError(f"event id: invalid timeframe {tf!r}")
    return f"{EVENT_ID_VERSION}|{symbol}|{tf}|{_iso_utc(bar_ts)}"


def parse_event_id(eid):
    """Parse an event id of the CURRENT format. Returns
    (version, symbol, timeframe, iso_ts). Raises ValueError for anything
    else - the caller refuses (or explicitly migrates) malformed ids,
    never silently reinterprets them."""
    if not isinstance(eid, str):
        raise ValueError("event id must be a string")
    parts = eid.split("|")
    if len(parts) != 4 or parts[0] != EVENT_ID_VERSION:
        raise ValueError(f"event id {eid[:60]!r} is not in the "
                         f"{EVENT_ID_VERSION}|symbol|timeframe|ts format")
    version, sym, tf, ts = parts
    if not sym or not _TIMEFRAME_RE.match(tf):
        raise ValueError(f"event id {eid[:60]!r} has an invalid "
                         "symbol/timeframe field")
    _norm_ts(ts, f"event id {eid[:40]!r} timestamp")   # refuses garbage
    return version, sym, tf, ts


def migrate_legacy_event_id(eid):
    """FIC-02 4.3.6 / FIC-12: EXPLICIT migration of the pre-v1.5.2-closure
    event id format "SYMBOL|TIMEFRAME|TS" (no version prefix) into the
    versioned evt:v2 format. Lossless - the old format carried the same
    three fields; the timestamp is re-normalised to UTC. Returns the new
    id, or raises ValueError for anything that is not the exact legacy
    shape (unknown shapes are refused by the caller, never guessed)."""
    if not isinstance(eid, str):
        raise ValueError("event id must be a string")
    if eid.startswith(EVENT_ID_VERSION + "|"):
        return eid                      # already current
    parts = eid.split("|")
    if len(parts) != 3:
        raise ValueError(f"event id {eid[:60]!r} matches neither the "
                         f"{EVENT_ID_VERSION} nor the legacy 3-field format")
    sym, tf, ts = parts
    return make_event_id(sym, ts, tf)


def _str_list(value, field):
    """A persisted LIST-OF-STRINGS field: every item must be a string.
    Non-string items are corrupt state - REFUSED, never coerced."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field}: expected a list")
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(f"{field}[{i}]: {item!r} is not a string")
    return list(value)


def _canonical_json(obj):
    """FIC-08: recursive canonical form for fingerprinting - dicts sorted
    BY KEY at every depth, lists in order, floats as exact repr (no
    rounding), bools/int/str/None as-is, everything else stringified.
    json.dumps(_canonical_json(x), sort_keys=True) is then a stable,
    unambiguous representation (str(value) collides 1 vs "1" and is
    nested-dict insertion-order dependent)."""
    if isinstance(obj, dict):
        return {str(k): _canonical_json(obj[k]) for k in sorted(obj,
                                                                key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonical_json(x) for x in obj]
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return {"__nonfinite__": ("nan" if math.isnan(obj)
                                      else "inf" if obj > 0 else "-inf")}
        return repr(float(obj))
    if isinstance(obj, (int, str)) or obj is None:
        return obj
    return str(obj)
