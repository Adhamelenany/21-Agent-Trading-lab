"""The Strategy Builder DSL contract (v1.9, priority 3).

A user-authored strategy is a small DECLARATIVE document - no code, no
eval, no callbacks. Everything the engine is allowed to execute must be
expressible in this grammar, because the whole point of the builder is
that a strategy can be VALIDATED (loudly, before any capital moves) and
COMPILED (deterministically, with a content-bound identity) instead of
being run and hoped for.

Design rules inherited from the lab's review culture:

- UNKNOWN KEYS ARE ERRORS, never silently ignored defaults - a typo must
  never run as a different (unvalidated) strategy.
- Every bound that exists to protect the account (the stop contract,
  the R4-04 stop_ratio_max ceiling, sizing ranges) is REFUSED when out
  of range, never clamped.
- The expression language is a hand-written recursive-descent parser
  over comparison tokens - there is no eval(), no code execution, and a
  bounded token/nesting budget so a pathological document can neither
  hang validation nor recurse the stack.
- NaN is the SAFE direction: during warmup every condition evaluates
  false (no entry on unknown data), and the evaluation carries an
  explicit abstain reason when indicators are still warming up - the
  analyst contract's "abstain with a reason" applied to user strategies.

DSL_VERSION "sb/1" travels inside every document; a document that does
not declare a known version is refused with the supported list.
"""
import math

# The version this build speaks; a document must declare exactly this.
DSL_VERSION = "sb/1"

# ---------------------------------------------------------------- limits
# Loud, fixed budgets - validation must terminate in bounded time on
# any input, and a strategy that needs more than this was misdesigned
# (or is being used to probe the builder).
MAX_INDICATORS = 16
MAX_EXPR_CHARS = 400
MAX_EXPR_TOKENS = 200
MAX_EXPR_DEPTH = 32
MAX_NAME_CHARS = 64
MAX_DESCRIPTION_CHARS = 400

# ---------------------------------------------------------------- ranges
PERIOD_MIN, PERIOD_MAX = 2, 1000
STOCH_K_MIN, STOCH_K_MAX = 1, 50
BB_K_MIN, BB_K_MAX = 0.1, 5.0
RISK_PCT_MIN, RISK_PCT_MAX = 0.05, 5.0          # % of equity lost at the stop
NOTIONAL_PCT_MIN, NOTIONAL_PCT_MAX = 0.5, 100.0  # % of equity as notional

# Price fields usable directly inside expressions (raw OHLCV).
PRICE_FIELDS = ("open", "high", "low", "close", "volume")

# Sizing modes: "risk_pct" sizes the position so the stop distance loses
# exactly risk_pct of equity; "notional_pct" buys a fixed fraction of
# equity as notional. Both are ALWAYS capped by the account's own
# max_position_pct - the strategy cannot raise the account's cap.
SIZING_MODES = ("risk_pct", "notional_pct")

# The default engine bound when no engine config is at hand (the same
# value EngineConfig.stop_ratio_max carries - v1.7 R4-04: an out-of-range
# stop distance is a REFUSED decision, never a silently clamped one).
DEFAULT_STOP_RATIO_MAX = 0.5


class DSLError(Exception):
    """One expression-level parse error, with its position so the
    validator can collect ALL of them (not fail on the first)."""

    def __init__(self, message, pos=None, expr=None):
        self.message = message
        self.pos = pos
        self.expr = expr
        where = ""
        if pos is not None:
            where = f" at char {pos}"
        if expr:
            where += f" in {expr!r}"
        super().__init__(f"{message}{where}")


# ======================================================================
# The tokenizer
# ======================================================================
def tokenize(text, expr=None):
    """Split an expression into tokens. Raises DSLError on characters
    the grammar does not contain - an early, precise failure."""
    if not isinstance(text, str):
        raise DSLError("expression must be a string", expr=expr)
    if len(text) > MAX_EXPR_CHARS:
        raise DSLError(
            f"expression longer than {MAX_EXPR_CHARS} chars", expr=expr)
    tokens = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "<>=!":
            two = text[i:i + 2]
            if two in (">=", "<=", "==", "!="):
                tokens.append(("op", two, i))
                i += 2
                continue
            if ch == "=":
                raise DSLError("single '=' is not an operator "
                               "(did you mean '=='?)", pos=i, expr=expr)
            if ch == "!":
                raise DSLError("'!' alone is not an operator "
                               "(did you mean '!='?)", pos=i, expr=expr)
            tokens.append(("op", ch, i))
            i += 1
            continue
        if ch == "(":
            tokens.append(("lparen", ch, i))
            i += 1
            continue
        if ch == ")":
            tokens.append(("rparen", ch, i))
            i += 1
            continue
        if ch.isdigit() or (ch == "-" and i + 1 < n
                            and text[i + 1].isdigit()):
            j = i + 1
            while j < n and (text[j].isdigit() or text[j] == "."):
                j += 1
            raw = text[i:j]
            try:
                value = float(raw)
            except ValueError:
                raise DSLError(f"malformed number {raw!r}", pos=i,
                               expr=expr) from None
            if not math.isfinite(value):
                raise DSLError(f"number {raw!r} is not finite", pos=i,
                                expr=expr)
            tokens.append(("num", value, i))
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "_."):
                j += 1
            raw = text[i:j]
            if raw in ("AND", "OR", "NOT"):
                tokens.append(("kw", raw, i))
            else:
                tokens.append(("ident", raw, i))
            i = j
            continue
        raise DSLError(f"unexpected character {ch!r}", pos=i, expr=expr)
    if len(tokens) > MAX_EXPR_TOKENS:
        raise DSLError(f"expression has more than {MAX_EXPR_TOKENS} "
                       "tokens", expr=expr)
    return tokens


# ======================================================================
# The parser (recursive descent, depth-bounded)
# ======================================================================
class _Parser:
    """Grammar (precedence low -> high):

        or   := and (OR and)*
        and  := not (AND not)*
        not  := NOT not | cmp
        cmp  := primary (op primary)?
        primary := '(' or ')' | operand
        operand := NUMBER | IDENT

    A comparison is REQUIRED between two operands - a bare operand is
    never a condition (there are no boolean-typed identifiers), so
    `fast > slow AND rsi` is a parse error, not a silent truthiness test.
    """

    def __init__(self, tokens, expr):
        self.tokens = tokens
        self.pos = 0
        self.expr = expr
        self.depth = 0

    def _peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) \
            else (None, None, None)

    def _next(self):
        tok = self._peek()
        self.pos += 1
        return tok

    def parse(self):
        node = self._or()
        if self.pos != len(self.tokens):
            kind, val, pos = self._peek()
            if kind == "ident" and val in ("and", "or", "not"):
                raise DSLError(f"keyword must be UPPERCASE: {val!r} -> "
                              f"{val.upper()!r}", pos=pos, expr=self.expr)
            raise DSLError(f"unexpected trailing {val!r}", pos=pos,
                           expr=self.expr)
        return node

    def _or(self):
        node = self._and()
        while self._peek()[0] == "kw" and self._peek()[1] == "OR":
            self._next()
            right = self._and()
            node = {"op": "or", "left": node, "right": right}
        return node

    def _and(self):
        node = self._not()
        while self._peek()[0] == "kw" and self._peek()[1] == "AND":
            self._next()
            right = self._not()
            node = {"op": "and", "left": node, "right": right}
        return node

    def _not(self):
        if self._peek()[0] == "kw" and self._peek()[1] == "NOT":
            self._next()
            return {"op": "not", "child": self._not()}
        return self._cmp()

    def _cmp(self):
        left = self._primary()
        kind, val, pos = self._peek()
        if kind == "op":
            self._next()
            right = self._primary()
            return {"op": "cmp", "cmp": val, "left": left, "right": right}
        # a bare operand is never a condition (there are no boolean
        # identifiers) - only a parenthesised GROUP is complete here
        if left["op"] in ("ref", "const"):
            raise DSLError(
                f"a bare operand {ast_to_str(left)!r} is not a condition "
                "- compare two operands (e.g. 'fast > slow')",
                pos=pos, expr=self.expr)
        # a lowercase and/or/not here is the classic silent-keyword bug
        if kind == "ident" and val in ("and", "or", "not"):
            raise DSLError(f"keyword must be UPPERCASE: {val!r} -> "
                          f"{val.upper()!r}", pos=pos, expr=self.expr)
        if kind == "ident":
            raise DSLError(
                f"expected a comparison operator before {val!r} "
                "(a condition compares two operands)", pos=pos,
                expr=self.expr)
        return left

    def _primary(self):
        self.depth += 1
        if self.depth > MAX_EXPR_DEPTH:
            raise DSLError(f"expression nested deeper than "
                           f"{MAX_EXPR_DEPTH}", expr=self.expr)
        try:
            kind, val, pos = self._peek()
            if kind == "lparen":
                self._next()
                node = self._or()
                kind2, val2, pos2 = self._peek()
                if kind2 != "rparen":
                    raise DSLError("expected ')'", pos=pos2 or pos,
                                   expr=self.expr)
                self._next()
                return node
            if kind == "num":
                self._next()
                return {"op": "const", "value": val}
            if kind == "ident":
                self._next()
                return {"op": "ref", "name": val}
            if kind == "kw":
                raise DSLError(f"operator {val!r} where an operand was "
                               "expected", pos=pos, expr=self.expr)
            raise DSLError("expected an operand (identifier or number)",
                           pos=pos, expr=self.expr)
        finally:
            self.depth -= 1


def parse_expression(text, expr=None):
    """Parse one DSL expression into an AST (nested dicts - directly
    JSON-serialisable so the compile response can show the EXACT rules
    the engine will evaluate)."""
    tokens = tokenize(text, expr=expr or text)
    if not tokens:
        raise DSLError("empty expression", expr=expr)
    return _Parser(tokens, expr or text).parse()


def ast_to_str(node):
    """Re-print an AST back to canonical text - the compile response
    shows the round-tripped rule, proving what was parsed is what the
    author sees (drift between the two would be a silent lie)."""
    op = node["op"]
    if op == "const":
        v = node["value"]
        if isinstance(v, float):
            return f"{v:g}"
        return str(v)
    if op == "ref":
        return node["name"]
    if op == "not":
        return f"NOT ({ast_to_str(node['child'])})"
    if op in ("and", "or"):
        joiner = f" {op.upper()} "
        return joiner.join(ast_to_str(n) for n in (node["left"],
                                                   node["right"]))
    if op == "cmp":
        return f"{ast_to_str(node['left'])} {node['cmp']} " \
               f"{ast_to_str(node['right'])}"
    raise ValueError(f"unknown AST node {op!r}")


def ast_identifiers(node, out=None):
    """Every identifier referenced by an AST (validation input)."""
    if out is None:
        out = set()
    op = node["op"]
    if op == "ref":
        out.add(node["name"])
    elif op in ("and", "or"):
        ast_identifiers(node["left"], out)
        ast_identifiers(node["right"], out)
    elif op == "cmp":
        ast_identifiers(node["left"], out)
        ast_identifiers(node["right"], out)
    elif op == "not":
        ast_identifiers(node["child"], out)
    return out


def ast_is_constant_cmp(node):
    """True when a comparison has literal operands on BOTH sides - it
    always evaluates the same value, so the rule is dead weight (and a
    smell that an identifier was misspelled into a bare number)."""
    return node["op"] == "cmp" and node["left"]["op"] == "const" \
        and node["right"]["op"] == "const"


# ======================================================================
# The indicator registry (declarative - validation lives here,
# computation lives in compiler.py against engine indicators.py)
# ======================================================================
# kind -> {
#   "params":  {name: ("int"|"float", min, max)}   required params
#   "outputs": output suffixes ("" = the bare id)
#   "input":   True when an "input" price field is accepted
#   "warmup":  callable(params) -> bars before the value is meaningful
# }
INDICATOR_SPECS = {
    "sma": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": True,
        "warmup": lambda p: int(p["period"]),
    },
    "ema": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": True,
        "warmup": lambda p: int(p["period"]),
    },
    "rsi": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": True,
        "warmup": lambda p: int(p["period"]),
    },
    "zscore": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": True,
        "warmup": lambda p: int(p["period"]),
    },
    "atr": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": False,
        "warmup": lambda p: int(p["period"]),
    },
    "adx": {
        "params": {"period": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": False,
        "warmup": lambda p: int(p["period"]),
    },
    "stochastic": {
        "params": {"n": ("int", PERIOD_MIN, PERIOD_MAX),
                   "k": ("int", STOCH_K_MIN, STOCH_K_MAX)},
        "outputs": (""), "input": False,
        "warmup": lambda p: int(p["n"]) + int(p["k"]),
    },
    "vwap": {
        "params": {"n": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": (""), "input": False,
        "warmup": lambda p: int(p["n"]),
    },
    "vwap_session": {
        "params": {}, "outputs": (""), "input": False,
        "warmup": lambda p: 1,
    },
    "macd": {
        "params": {"fast": ("int", PERIOD_MIN, PERIOD_MAX),
                   "slow": ("int", PERIOD_MIN, PERIOD_MAX),
                   "sig": ("int", PERIOD_MIN, PERIOD_MAX)},
        "outputs": ("line", "signal", "hist"), "input": True,
        "warmup": lambda p: max(int(p["slow"]), int(p["sig"])),
    },
    "bollinger": {
        "params": {"n": ("int", PERIOD_MIN, PERIOD_MAX),
                   "k": ("float", BB_K_MIN, BB_K_MAX)},
        "outputs": ("upper", "mid", "lower"), "input": True,
        "warmup": lambda p: int(p["n"]),
    },
}


def output_names(ind_id, kind):
    """Every expression-visible name one indicator definition exports
    (multi-output kinds expose `<id>.<suffix>`)."""
    suffixes = INDICATOR_SPECS[kind]["outputs"]
    if not suffixes:
        return [ind_id]
    return [f"{ind_id}.{sfx}" for sfx in suffixes]
