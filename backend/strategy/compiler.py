"""The Strategy Builder compiler (v1.9, priority 3).

`compile_strategy(doc)` turns a VALIDATED document into a
`CompiledStrategy` - a pure, deterministic evaluator with a
content-bound fingerprint. Compilation is the security boundary of the
builder: nothing outside this module evaluates user input, and the
evaluation path contains no eval, no code generation, no engine
mutation - it reads bars and returns decisions.

Evaluation contract (mirrors the engine's own discipline):

- DECISION PRICE is the CLOSE of the latest FINAL bar; EXECUTION is the
  NEXT bar's open (the engine's next-open semantics). The compiler
  itself never pretends to fill - fills belong to the PaperBroker's
  event clock (C2) or the research replay.
- WARMUP is honest: while any referenced indicator is still NaN at the
  decision row the decision is "abstain" with reason
  warmup_incomplete - never a silently-masked value voted on (the
  analyst contract's abstain discipline applied to user strategies).
- CONFLICTING entries (long AND short on the same bar) abstain - the
  machine refuses what the author left contradictory.
- NO IMPLICIT REVERSALS: a long position exits via exit_long (or the
  stop); it never silently flips because entry_short fired. Flipping
  is two explicit decisions (exit, then the next cycle's entry).
- SIZING is deterministic: risk_pct sizes the position so the stop
  loses exactly that fraction of equity; notional_pct buys a fraction
  of equity. BOTH are capped by the account's max_position_pct - the
  strategy cannot raise the account's exposure cap.
"""
import math

import pandas as pd

from .dsl import (DSL_VERSION, INDICATOR_SPECS, output_names,
                  parse_expression)
from .validator import StrategyValidationError, validate_strategy

try:
    from ..engine import indicators as ind
except ImportError:  # 'backend' as the sys.path root
    from engine import indicators as ind  # type: ignore

# The decision engine of a compiled strategy is a closure over
# indicator columns; NaN at the decision row is the abstain signal.
_QTY_EPS = 1e-12
_FP_SHORT = 16


def compile_strategy(doc, engine_config=None):
    """Validate + compile. Raises StrategyValidationError (carrying
    the FULL report) when the document is invalid - a partial
    compilation of a broken document must never exist."""
    report = validate_strategy(doc, engine_config=engine_config)
    if not report["valid"]:
        raise StrategyValidationError(report)
    return CompiledStrategy(report["normalized"],
                             report["strategy_fingerprint"],
                             report["warmup_bars"], engine_config)


class CompiledStrategy:
    """A validated strategy in executable form. Holds ONLY normalized
    data; `evaluate_series` is pure (same input -> same output), and
    `decide` reads the latest row of that pure computation."""

    def __init__(self, normalized, fingerprint, warmup_bars,
                 engine_config=None):
        self.symbol = normalized["symbol"]
        self.indicators = normalized["indicators"]
        self.rules = normalized["rules"]
        self.sizing = normalized["sizing"]
        self.execution = normalized["execution"]
        self.fingerprint = fingerprint
        self.warmup_bars = int(warmup_bars)
        self._config = engine_config

    # ---------------------------------------------------------- identity
    @property
    def short_id(self):
        return self.fingerprint[:_FP_SHORT]

    def event_id(self, bar_ts, decision):
        """The deterministic event identity of one decision - the
        content-bound idempotency key of the paper path. One (strategy,
        symbol, decision bar, decision) triple is ONE order, forever -
        a replay of the same decision must hit the broker's
        idempotency ledger, never a second fill."""
        return f"sb:{self.short_id}:{self.symbol}:{bar_ts}:{decision}"

    def describe(self):
        """The API-facing summary - the round-tripped rules prove what
        will be evaluated is what the author wrote."""
        from .dsl import ast_to_str
        return {
            "schema": DSL_VERSION,
            "symbol": self.symbol,
            "strategy_fingerprint": self.fingerprint,
            "short_id": self.short_id,
            "indicators": [dict(i) for i in self.indicators],
            "rules": {k: ast_to_str(a) for k, a in self.rules.items()},
            "sizing": dict(self.sizing),
            "stop_contract": {
                "stop_dist": self.execution["stop_dist"],
                "stop_basis": self.execution["stop_basis"],
                "ratio_max_source": "engine stop_ratio_max",
            },
            "warmup_bars": self.warmup_bars,
            "decision_price": "close of the latest final bar",
            "execution_semantics": "next bar open (the engine's "
                                   "next-open discipline; no same-bar "
                                   "decision fills)",
        }

    # ------------------------------------------------------ computation
    def _indicator_columns(self, df):
        """Compute every indicator column on the frame. All of them
        are backward-looking (rolling / ewm over the PAST) - computing
        them once over the whole frame is therefore leak-free: the
        value at row i depends only on rows <= i."""
        cols = {}
        for spec in self.indicators:
            iid, kind = spec["id"], spec["kind"]
            src = df[spec["input"]] if "input" in spec else None
            if kind == "sma":
                cols[iid] = ind.sma(src, spec["period"])
            elif kind == "ema":
                cols[iid] = ind.ema(src, spec["period"])
            elif kind == "rsi":
                cols[iid] = ind.rsi(src, spec["period"])
            elif kind == "zscore":
                cols[iid] = ind.zscore(src, spec["period"])
            elif kind == "atr":
                cols[iid] = ind.atr(df, spec["period"])
            elif kind == "adx":
                adx_value, _, _ = ind.adx(df, spec["period"])
                cols[iid] = adx_value
            elif kind == "stochastic":
                cols[iid] = ind.stochastic(df, spec["n"], spec["k"])
            elif kind == "vwap":
                cols[iid] = ind.vwap(df, spec["n"])
            elif kind == "vwap_session":
                cols[iid] = ind.vwap_session(df)
            elif kind == "macd":
                line, signal, hist = ind.macd(
                    src, spec["fast"], spec["slow"], spec["sig"])
                cols[f"{iid}.line"] = line
                cols[f"{iid}.signal"] = signal
                cols[f"{iid}.hist"] = hist
            elif kind == "bollinger":
                up, mid, low = ind.bollinger(src, spec["n"], spec["k"])
                cols[f"{iid}.upper"] = up
                cols[f"{iid}.mid"] = mid
                cols[f"{iid}.lower"] = low
            else:  # pragma: no cover - the registry is closed
                raise ValueError(f"unknown indicator kind {kind!r}")
        return cols

    def evaluate_series(self, df):
        """Vectorised evaluation over the whole frame. Returns
        (values, conditions):
        - values: {name -> pd.Series} for every indicator output;
        - conditions: {rule key -> bool Series}, where NaN comparisons
          are FALSE (the safe direction - no entry on unknown data).
        """
        values = self._indicator_columns(df)
        conditions = {}
        for key, ast in self.rules.items():
            conditions[key] = _eval_ast(ast, values, df)
        return values, conditions

    def decide(self, df, equity, position_qty, price=None):
        """The decision on the LATEST row of `df`, given the account's
        equity and the strategy symbol's current position. PURE with
        respect to the frame: no fills, no orders, no engine state.
        Returns the decision record the workflow carries (and the
        paper path turns into an order)."""
        if df is None or len(df) == 0:
            return _abstain("no_data", self.symbol)
        values, conditions = self.evaluate_series(df)
        n = int(len(df))
        # the DECLARED warmup gate: ewm-based indicators are finite
        # from bar 1 but statistically meaningless before their period
        # - the declared warmup (max period + 1) is the honest bound,
        # enforced explicitly rather than hoped for
        if n < self.warmup_bars:
            limiting = sorted(
                s["id"] for s in self.indicators
                if INDICATOR_SPECS[s["kind"]]["warmup"](s) + 1 > n)
            return _abstain("warmup_incomplete", self.symbol,
                            missing=limiting or
                            ["declared_warmup"],
                            warmup_bars=self.warmup_bars,
                            available_bars=n)
        # the NaN gate: rolling indicators (sma / bollinger / zscore /
        # vwap) are NaN until their window fills - no decision on
        # unknown data, and the offending series are named
        missing = sorted(
            name for name, s in values.items()
            if not _series_finite_at(s, len(df) - 1))
        if missing:
            return _abstain("warmup_incomplete", self.symbol,
                            missing=missing, warmup_bars=self.warmup_bars,
                            available_bars=n)
        row = {k: bool(s.iloc[-1]) for k, s in conditions.items()}
        bar_ts = str(df.index[-1])
        last_price = float(df["close"].iloc[-1])
        if price is None:
            price = last_price

        pos = float(position_qty or 0.0)
        decision = "hold"
        reason = None
        if pos > 0.0:
            # long open: only exit_long (or the stop, which the broker
            # owns) closes it - never an implicit reversal
            if row.get("exit_long"):
                decision = "exit_long"
            else:
                reason = "long_position_open_no_exit_signal"
        elif pos < 0.0:
            if row.get("exit_short"):
                decision = "exit_short"
            else:
                reason = "short_position_open_no_exit_signal"
        else:
            long_fired = bool(row.get("entry_long"))
            short_fired = bool(row.get("entry_short"))
            if long_fired and short_fired:
                return _abstain(
                    "conflicting_entries", self.symbol, bar_ts=bar_ts,
                    detail="entry_long AND entry_short fired on the same "
                           "bar - the contradiction is refused, not "
                           "arbitrated",
                    warmup_bars=self.warmup_bars)
            if long_fired:
                decision = "enter_long"
            elif short_fired:
                decision = "enter_short"
            else:
                reason = "no_entry_signal"

        out = {
            "decision": decision,
            "reason": reason,
            "symbol": self.symbol,
            "bar_ts": bar_ts,
            "price": price,
            "strategy_fingerprint": self.fingerprint,
            "short_id": self.short_id,
            "warmup_bars": self.warmup_bars,
        }
        if decision in ("enter_long", "enter_short"):
            qty = self._size(equity, price)
            if qty is None:
                return _abstain(
                    "size_too_small", self.symbol, bar_ts=bar_ts,
                    detail=f"sized qty under {_QTY_EPS:g} at equity "
                           f"{equity!r} and price {price!r}",
                    warmup_bars=self.warmup_bars)
            out["target_qty"] = qty if decision == "enter_long" else -qty
            out["stop_dist"] = self.execution["stop_dist"]
            out["stop_basis"] = self.execution["stop_basis"]
            out["event_id"] = self.event_id(bar_ts, decision)
        elif decision in ("exit_long", "exit_short"):
            out["target_qty"] = 0.0
            out["event_id"] = self.event_id(bar_ts, decision)
        else:
            out["target_qty"] = 0.0 if pos == 0.0 else pos
        return out

    # ---------------------------------------------------------- sizing
    def _size(self, equity, price):
        """Deterministic position size (see module docstring). The
        account's max_position_pct cap ALWAYS applies on top of the
        strategy's own number - a strategy may be more conservative
        than the account, never more exposed."""
        equity = float(equity or 0.0)
        if not math.isfinite(equity) or equity <= 0.0 or price <= 0.0:
            return None
        mode = self.sizing["mode"]
        if mode == "risk_pct":
            # qty such that qty * stop_dist * price = risk_pct% of
            # equity (the stop hits => exactly the declared loss)
            risk = equity * self.sizing["risk_pct"] / 100.0
            raw = risk / (self.execution["stop_dist"] * price)
        else:
            raw = equity * self.sizing["notional_pct"] / 100.0 / price
        cap_pct = 0.25
        if self._config is not None:
            cap_pct = float(getattr(self._config, "max_position_pct",
                                    0.25))
        capped = min(raw, equity * cap_pct / price)
        if not math.isfinite(capped) or capped <= _QTY_EPS:
            return None
        return float(capped)


# ----------------------------------------------------------------- AST eval
def _operand_value(node, values, df):
    op = node["op"]
    if op == "const":
        return float(node["value"])
    if op == "ref":
        name = node["name"]
        s = values.get(name)
        if s is not None:
            return s
        return df[name]
    raise ValueError(f"unknown operand {op!r}")


def _eval_ast(node, values, df):
    """Evaluate an AST over pandas Series (vectorised). Comparison with
    NaN yields False in pandas - exactly the safe semantics we want:
    during warmup no condition may fire."""
    op = node["op"]
    if op == "and":
        return _eval_ast(node["left"], values, df) & \
            _eval_ast(node["right"], values, df)
    if op == "or":
        return _eval_ast(node["left"], values, df) | \
            _eval_ast(node["right"], values, df)
    if op == "not":
        return ~_eval_ast(node["child"], values, df)
    if op == "cmp":
        left = _operand_value(node["left"], values, df)
        right = _operand_value(node["right"], values, df)
        c = node["cmp"]
        if c == ">":
            return left > right
        if c == "<":
            return left < right
        if c == ">=":
            return left >= right
        if c == "<=":
            return left <= right
        if c == "==":
            return left == right
        if c == "!=":
            return left != right
    raise ValueError(f"unknown AST node {op!r}")


def _series_finite_at(series, iloc):
    """True when the series has a finite value at row `iloc` (row
    exists, not NaN, not +-Inf)."""
    if len(series) <= iloc or iloc < 0:
        return False
    v = series.iloc[iloc]
    return pd.notna(v) and math.isfinite(float(v))


def _abstain(reason, symbol, **extra):
    out = {"decision": "abstain", "reason": reason, "symbol": symbol,
           "target_qty": None, "event_id": None}
    out.update(extra)
    return out
