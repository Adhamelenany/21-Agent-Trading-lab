"""The Strategy Builder validator (v1.9, priority 3).

`validate_strategy(doc, engine_config=None)` returns the FULL report -
every error the document has, every warning worth knowing - because a
fail-fast validator hides the second error behind the first and wastes
the author's time. The report is the contract:

    {
      "valid": bool,            # no ERRORS (warnings never block)
      "errors":   [{code, path, message}, ...],
      "warnings": [{code, path, message}, ...],
      "strategy_fingerprint": "<64-hex>" | None,   # behaviour identity
      "normalized": {...} | None,                   # canonical form
      "warmup_bars": int | None,
    }

Identity policy (deliberate, documented): the fingerprint hashes ONLY
the BEHAVIOUR fields (schema, symbol, indicators, rules, sizing,
execution). `name` and `description` are metadata - re-describing an
identical strategy must keep its identity, because identity feeds the
DETERMINISTIC client_order_id of the paper path: a rename that changed
the fingerprint would re-submit an already-executed decision as a "new"
strategy and DOUBLE the position. Behaviour changes it; prose does
not.
"""
import hashlib
import json
import math

from .dsl import (BB_K_MAX, BB_K_MIN, DSL_VERSION, DSLError,
                  INDICATOR_SPECS, MAX_DESCRIPTION_CHARS, MAX_INDICATORS,
                  MAX_NAME_CHARS, NOTIONAL_PCT_MAX, NOTIONAL_PCT_MIN,
                  PRICE_FIELDS, RISK_PCT_MAX, RISK_PCT_MIN, SIZING_MODES,
                  DEFAULT_STOP_RATIO_MAX, ast_identifiers,
                  ast_is_constant_cmp, ast_to_str, output_names,
                  parse_expression)

# The exact key set a document may carry - everything else is refused
# (an unknown key is a typo of a real one, and silent typo-tolerance is
# how a strategy runs as something it never claimed to be).
TOP_LEVEL_KEYS = frozenset({
    "schema", "name", "description", "symbol", "indicators",
    "entry_long", "exit_long", "entry_short", "exit_short",
    "sizing", "execution"})
RULE_KEYS = ("entry_long", "exit_long", "entry_short", "exit_short")
ENTRY_KEYS = ("entry_long", "entry_short")

SIZING_KEYS = {"risk_pct": ("risk_pct",),
               "notional_pct": ("notional_pct",)}
EXECUTION_KEYS = frozenset({"stop_dist", "stop_basis"})
STOP_BASIS_MAX_CHARS = 64


class StrategyValidationError(Exception):
    """Raised by compile_strategy when the document is invalid; carries
    the full validation report so the API can return EVERY error, not
    just the first."""

    def __init__(self, report):
        self.report = report
        msgs = "; ".join(f"{e['path']}: {e['message']}"
                         for e in report.get("errors", [])[:5])
        super().__init__(f"strategy invalid ({len(report.get('errors', []))} "
                         f"error(s)): {msgs}")


def _err(errors, code, path, message):
    errors.append({"code": code, "path": path, "message": message})


def _warn(warnings, code, path, message):
    warnings.append({"code": code, "path": path, "message": message})


def _is_number(x):
    # bool IS an int in Python - an explicit exclusion keeps
    # {"period": true} from passing as period=1 (adversarial input).
    return isinstance(x, (int, float)) and not isinstance(x, bool) \
        and math.isfinite(float(x))


def _is_int(x):
    return _is_number(x) and float(x).is_integer()


# ----------------------------------------------------------------- helpers
def _check_indicators(doc, errors, warnings):
    """Validate the indicator list; returns the normalized list and the
    set of expression-visible names."""
    normalized = []
    names = set(PRICE_FIELDS)
    seen_ids = set()
    raw = doc.get("indicators")
    if raw is None:
        _err(errors, "missing_key", "indicators",
             "indicators is required (an empty list is valid - a pure "
             "price-condition strategy)")
        return normalized, names
    if not isinstance(raw, list):
        _err(errors, "wrong_type", "indicators",
             f"indicators must be a list, got {type(raw).__name__}")
        return normalized, names
    if len(raw) > MAX_INDICATORS:
        _err(errors, "too_many", "indicators",
             f"at most {MAX_INDICATORS} indicators, got {len(raw)}")
        return normalized, names
    for idx, item in enumerate(raw):
        path = f"indicators[{idx}]"
        if not isinstance(item, dict):
            _err(errors, "wrong_type", path,
                 "each indicator must be an object")
            continue
        ind_id = item.get("id")
        kind = item.get("kind")
        if not isinstance(ind_id, str) or not ind_id or "." in ind_id:
            _err(errors, "invalid_id", f"{path}.id",
                 "indicator id must be a non-empty string without '.' "
                 "(the dot namespace belongs to multi-output indicators)")
            continue
        if not ind_id[0].isalpha() and ind_id[0] != "_":
            _err(errors, "invalid_id", f"{path}.id",
                 f"indicator id {ind_id!r} must start with a letter or "
                 "underscore")
            continue
        if len(ind_id) > 32:
            _err(errors, "invalid_id", f"{path}.id",
                 f"indicator id {ind_id!r} longer than 32 chars")
            continue
        if ind_id in seen_ids:
            _err(errors, "duplicate_id", f"{path}.id",
                 f"indicator id {ind_id!r} is defined twice")
            continue
        if ind_id in PRICE_FIELDS:
            _err(errors, "reserved_id", f"{path}.id",
                 f"indicator id {ind_id!r} collides with a price field")
            continue
        if kind not in INDICATOR_SPECS:
            _err(errors, "unknown_indicator", f"{path}.kind",
                 f"unknown indicator kind {kind!r}; known: "
                 f"{', '.join(sorted(INDICATOR_SPECS))}")
            continue
        spec = INDICATOR_SPECS[kind]
        allowed = {"id", "kind"} | set(spec["params"]) | \
            ({"input"} if spec["input"] else set())
        unknown = set(item) - allowed
        if unknown:
            _err(errors, "unknown_key", path,
                 f"unknown indicator key(s) {sorted(unknown)}; allowed: "
                 f"{sorted(allowed)}")
            continue
        params = {}
        for pname, (ptype, pmin, pmax) in spec["params"].items():
            pv = item.get(pname, None)
            if pv is None:
                _err(errors, "missing_key", f"{path}.{pname}",
                     f"indicator {kind!r} requires parameter {pname!r}")
                params = None
                break
            if ptype == "int":
                if not _is_int(pv):
                    _err(errors, "invalid_value", f"{path}.{pname}",
                         f"{pname} must be an integer, got {pv!r}")
                    params = None
                    break
                pv = int(pv)
            else:
                if not _is_number(pv):
                    _err(errors, "invalid_value", f"{path}.{pname}",
                         f"{pname} must be a number, got {pv!r}")
                    params = None
                    break
                pv = float(pv)
            if not pmin <= pv <= pmax:
                _err(errors, "out_of_range", f"{path}.{pname}",
                     f"{pname} must be between {pmin} and {pmax} "
                     "(refused, never clamped)")
                params = None
                break
            params[pname] = pv
        if params is None:
            continue
        if kind == "macd" and params["fast"] >= params["slow"]:
            _err(errors, "out_of_range", f"{path}.fast",
                 f"macd fast ({params['fast']}) must be smaller than "
                 f"slow ({params['slow']}) - a crossed MACD is an "
                 "inverted signal, not a strategy")
            continue
        norm_item = {"id": ind_id, "kind": kind, **params}
        if spec["input"]:
            inp = item.get("input", "close")
            if inp not in PRICE_FIELDS:
                _err(errors, "invalid_value", f"{path}.input",
                     f"input must be one of {list(PRICE_FIELDS)}, got "
                     f"{inp!r}")
                continue
            norm_item["input"] = inp
        normalized.append(norm_item)
        seen_ids.add(ind_id)
        names.update(output_names(ind_id, kind))
    return normalized, names


def _parse_rules(doc, names, errors, warnings):
    """Parse the four rule expressions; returns {key: AST} for the ones
    that parse cleanly."""
    asts = {}
    for key in RULE_KEYS:
        expr = doc.get(key)
        if expr is None:
            continue
        if not isinstance(expr, str) or not expr.strip():
            _err(errors, "invalid_value", key,
                 f"{key} must be a non-empty string expression")
            continue
        try:
            ast = parse_expression(expr, expr=key)
        except DSLError as exc:
            _err(errors, "expression_parse", key, str(exc))
            continue
        unknown = sorted(ast_identifiers(ast) - names)
        if unknown:
            _err(errors, "unknown_identifier", key,
                 f"unknown identifier(s) {unknown}; available: "
                 f"{sorted(names)}")
            continue
        if ast_is_constant_cmp(ast):
            _warn(warnings, "constant_condition", key,
                  "the condition compares two literals - it is always "
                  "true or always false (an indicator id may be "
                  "misspelled)")
        asts[key] = ast
    return asts


def _check_sizing(doc, errors, warnings):
    raw = doc.get("sizing")
    if raw is None:
        _err(errors, "missing_key", "sizing",
             "sizing is required - position size is an explicit decision, "
             "never an implicit default")
        return None
    if not isinstance(raw, dict):
        _err(errors, "wrong_type", "sizing", "sizing must be an object")
        return None
    mode = raw.get("mode")
    if mode not in SIZING_MODES:
        _err(errors, "invalid_value", "sizing.mode",
             f"sizing.mode must be one of {list(SIZING_MODES)}, got "
             f"{mode!r}")
        return None
    allowed = {"mode"} | set(SIZING_KEYS[mode])
    unknown = set(raw) - allowed
    if unknown:
        _err(errors, "unknown_key", "sizing",
             f"unknown sizing key(s) {sorted(unknown)} for mode "
             f"{mode!r}; allowed: {sorted(allowed)}")
        return None
    value_key = SIZING_KEYS[mode][0]
    value = raw.get(value_key)
    if not _is_number(value):
        _err(errors, "invalid_value", f"sizing.{value_key}",
             f"sizing.{value_key} must be a number, got {value!r}")
        return None
    value = float(value)
    lo, hi = ((RISK_PCT_MIN, RISK_PCT_MAX) if mode == "risk_pct"
              else (NOTIONAL_PCT_MIN, NOTIONAL_PCT_MAX))
    if not lo <= value <= hi:
        _err(errors, "out_of_range", f"sizing.{value_key}",
             f"sizing.{value_key} must be between {lo} and {hi} "
             "(refused, never clamped)")
        return None
    return {"mode": mode, value_key: value}


def _check_execution(doc, errors, warnings, stop_ratio_max):
    raw = doc.get("execution")
    if raw is None:
        _err(errors, "missing_key", "execution",
             "execution is required and MUST declare stop_dist - a "
             "strategy without a stop is a naked position and is "
             "refused")
        return None
    if not isinstance(raw, dict):
        _err(errors, "wrong_type", "execution",
             "execution must be an object")
        return None
    unknown = set(raw) - EXECUTION_KEYS
    if unknown:
        _err(errors, "unknown_key", "execution",
             f"unknown execution key(s) {sorted(unknown)}; allowed: "
             f"{sorted(EXECUTION_KEYS)}")
        return None
    stop_dist = raw.get("stop_dist")
    if not _is_number(stop_dist):
        _err(errors, "invalid_value", "execution.stop_dist",
             f"stop_dist must be a positive price ratio, got "
             f"{stop_dist!r}")
        return None
    stop_dist = float(stop_dist)
    if not 0.0 < stop_dist <= stop_ratio_max:
        # v1.7 R4-04: the validated ceiling - out of range is REFUSED
        # (a stop at half the entry price means the volatility inputs
        # are broken), never silently clamped.
        _err(errors, "out_of_range", "execution.stop_dist",
             f"stop_dist must be in (0, {stop_ratio_max}] - the engine's "
             "stop_ratio_max ceiling; out-of-range stops are refused, "
             "never clamped")
        return None
    stop_basis = raw.get("stop_basis", "dsl_stop_ratio")
    if not isinstance(stop_basis, str) or not stop_basis \
            or len(stop_basis) > STOP_BASIS_MAX_CHARS:
        _err(errors, "invalid_value", "execution.stop_basis",
             f"stop_basis must be a string of at most "
             f"{STOP_BASIS_MAX_CHARS} chars")
        return None
    return {"stop_dist": stop_dist, "stop_basis": stop_basis}


# ------------------------------------------------------------------- main
def validate_strategy(doc, engine_config=None):
    """Validate one strategy document. PURE function - no engine state
    is touched, nothing is executed. Collects every error and warning,
    normalizes the document and derives its behaviour fingerprint."""
    errors, warnings = [], []

    if not isinstance(doc, dict):
        _err(errors, "wrong_type", "$",
             f"the strategy document must be an object, got "
             f"{type(doc).__name__}")
        return {"valid": False, "errors": errors, "warnings": warnings,
                "strategy_fingerprint": None, "normalized": None,
                "warmup_bars": None}

    unknown = set(doc) - TOP_LEVEL_KEYS
    if unknown:
        _err(errors, "unknown_key", "$",
             f"unknown document key(s) {sorted(unknown)}; allowed: "
             f"{sorted(TOP_LEVEL_KEYS)}")

    schema = doc.get("schema")
    if schema is None:
        _err(errors, "missing_key", "schema",
             f"schema is required and must be {DSL_VERSION!r}")
    elif schema != DSL_VERSION:
        _err(errors, "invalid_value", "schema",
             f"unsupported schema {schema!r}; this build speaks "
             f"{DSL_VERSION!r}")

    name = doc.get("name")
    if not isinstance(name, str) or not name.strip():
        _err(errors, "invalid_value", "name",
             "name must be a non-empty string")
    elif len(name) > MAX_NAME_CHARS:
        _err(errors, "out_of_range", "name",
             f"name longer than {MAX_NAME_CHARS} chars")
    description = doc.get("description")
    if description is not None and (not isinstance(description, str)
                                    or len(description)
                                    > MAX_DESCRIPTION_CHARS):
        _err(errors, "invalid_value", "description",
             f"description must be a string of at most "
             f"{MAX_DESCRIPTION_CHARS} chars")

    stop_ratio_max = DEFAULT_STOP_RATIO_MAX
    known_symbols = None
    if engine_config is not None:
        stop_ratio_max = float(getattr(engine_config, "stop_ratio_max",
                                       DEFAULT_STOP_RATIO_MAX))
        known_symbols = list(getattr(engine_config, "symbols", []) or [])
    symbol = doc.get("symbol")
    if not isinstance(symbol, str) or not symbol:
        _err(errors, "invalid_value", "symbol",
             "symbol must be a non-empty string")
    elif known_symbols is not None and symbol not in known_symbols:
        _err(errors, "unknown_symbol", "symbol",
             f"symbol {symbol!r} is not configured on this engine; "
             f"known: {known_symbols}")

    indicators, names = _check_indicators(doc, errors, warnings)
    asts = _parse_rules(doc, names, errors, warnings)
    sizing = _check_sizing(doc, errors, warnings)
    execution = _check_execution(doc, errors, warnings, stop_ratio_max)

    # at least one entry rule must exist - a strategy that can never
    # enter is a document, not a strategy (but it still VALIDATES as one
    # for research purposes; the verdict labels it honestly there).
    if not any(k in doc and doc.get(k) is not None for k in ENTRY_KEYS):
        _err(errors, "missing_key", "entry_long/entry_short",
             "at least one of entry_long / entry_short is required")

    # warnings that never block but the author must see
    if "entry_long" in asts and "exit_long" not in asts:
        _warn(warnings, "stop_only_exit", "exit_long",
              "long entries have no signal exit - the ONLY exit is the "
              "stop contract (deliberate stop-only strategies are "
              "allowed; this warning exists so it is a choice, not an "
              "oversight)")
    if "entry_short" in asts and "exit_short" not in asts:
        _warn(warnings, "stop_only_exit", "exit_short",
              "short entries have no signal exit - the ONLY exit is the "
              "stop contract")

    warmup = None
    if indicators:
        warmup = max(INDICATOR_SPECS[i["kind"]]["warmup"](i) + 1
                     for i in indicators)
    else:
        warmup = 2

    valid = not errors
    normalized = fingerprint = None
    if valid:
        normalized = {
            "schema": DSL_VERSION,
            "symbol": symbol,
            "indicators": indicators,
            "rules": {k: v for k, v in asts.items()},
            "sizing": sizing,
            "execution": execution,
        }
        fingerprint = _fingerprint(normalized)
    return {"valid": valid, "errors": errors, "warnings": warnings,
            "strategy_fingerprint": fingerprint, "normalized": normalized,
            "warmup_bars": int(warmup) if valid else None}


def canonical_doc(normalized):
    """The canonical JSON form of a normalized document - deterministic
    key order, no whitespace, ASTs re-printed via ast_to_str so the
    fingerprint is stable across semantically identical spellings of
    the same expression ("a>b" == "a > b")."""
    return json.dumps({
        "schema": normalized["schema"],
        "symbol": normalized["symbol"],
        "indicators": sorted(
            normalized["indicators"],
            key=lambda i: (i["id"], i["kind"])),
        "rules": {k: ast_to_str(a) for k, a in
                  sorted(normalized["rules"].items())},
        "sizing": normalized["sizing"],
        "execution": normalized["execution"],
    }, sort_keys=True, separators=(",", ":"))


def _fingerprint(normalized):
    return hashlib.sha256(
        canonical_doc(normalized).encode("utf-8")).hexdigest()
