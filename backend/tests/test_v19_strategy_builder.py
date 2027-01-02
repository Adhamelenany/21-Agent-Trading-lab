"""The Strategy Builder acceptance suite (v1.9, priority 3).

Covers the four deliverables of the builder - DSL, Validator, Compiler,
Research/Paper workflow - with the lab's adversarial discipline:

- SB-V*  the validator: unknown keys/types/ranges are LOUD refusals
         (never silent defaults or clamps), the stop contract is
         mandatory, the R4-04 stop_ratio_max ceiling is refused not
         clamped, and the fingerprint binds BEHAVIOUR only (prose is
         metadata - a rename must never double a live position);
- SB-P*  the expression parser: strict grammar, precise errors, bounded
         budget - no eval, no truthiness, no silent lowercase keywords;
- SB-C*  the compiler: warmup abstains with reasons, conflicting
         entries abstain, no implicit reversals, exact sizing math
         under the account cap, and the no-look-ahead property of the
         vectorised evaluation (a FUTURE bar can never change a PAST
         decision);
- SB-R*  the research replay: decisions fill at the NEXT bar's open
         (anti-look-ahead), every fill pays the broker's cost channels,
         stops fill intra-bar and gap-through at the open, forced
         liquidation is declared (open risk is never reclassified as a
         closed round trip), zero-trade runs are labelled no_trades,
         and identical inputs produce identical results;
- SB-W*  the paper deployment: deterministic content-bound
         client_order_id (replays hit idempotency, never double the
         position), stop contract carried, origin honestly 'strategy',
         non-final bars abstain, the broker's kill switch still gates
         builder orders. v1.9.1 unification: the decision target runs
         the SAME gate chain every other path runs (data quality ->
         session -> risk decision -> targets) - a missing/refusing DQ
         contract, an unassessable session, a failed state restore or
         an unproven calendar refuse NEW exposure, reduce/close always
         pass (P0-02), a tripped breaker FLATTENS (agent_17), a REVERSE
         under a block is clamped to flat, and the account-of-record
         caps bound the approved target (per-symbol cap + gross room).
         v1.9.2 closure (the PR #20 review's P1s): the DQ proof must be
         BOUND to the decision bar (a contract from an older candle
         refuses), the freshness/execution facts are consumed as
         INDEPENDENT verdicts, and the gross room is the ADDABLE
         headroom (cap - gross) - the approved target lands exactly at
         the paper broker's own bound, never above the account's cap;
- SB-A*  the API contract: the unified error envelope, strict bounds,
         the 404 when the paper layer is disabled, validation refusal
         as a RESULT (200 valid:false) vs compilation refusal (400).

Run (from repo root):
    python -m pytest backend/tests/test_v19_strategy_builder.py -v
"""
import json
import math
import os
import sys

import pandas as pd
import pytest

pytest.importorskip("httpx")

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from fastapi.testclient import TestClient  # noqa: E402

from api.server import create_app  # noqa: E402
from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402
from paper import settings as paper_settings  # noqa: E402
from paper.broker import PaperBroker  # noqa: E402
from strategy import (CompiledStrategy, DSLError, StrategyValidationError,  # noqa: E402
                      compile_strategy, run_strategy_research,
                      strategy_paper_cycle, strategy_risk_gate,
                      validate_strategy)
from strategy.compiler import _eval_ast  # noqa: E402
from strategy.dsl import parse_expression  # noqa: E402
from strategy.validator import canonical_doc  # noqa: E402

SYM = "BTC/USD"


def _doc(**over):
    """A minimal VALID document; tests override the field under test."""
    base = {
        "schema": "sb/1",
        "name": "ema-cross",
        "symbol": SYM,
        "indicators": [
            {"id": "fast", "kind": "ema", "period": 8, "input": "close"},
            {"id": "slow", "kind": "ema", "period": 40, "input": "close"},
        ],
        "entry_long": "fast > slow",
        "exit_long": "fast < slow",
        "sizing": {"mode": "risk_pct", "risk_pct": 1.0},
        "execution": {"stop_dist": 0.02, "stop_basis": "dsl_stop_ratio"},
    }
    base.update(over)
    return base


def _zero_cost_engine(symbols=(SYM,), bar_minutes=1.0):
    """An engine whose costs are ALL ZERO - precision tests assert
    exact prices and exact cash math with no rounding in the way."""
    cfg = EngineConfig(persist_path="", symbols=list(symbols),
                       bar_minutes=bar_minutes,
                       class_costs={"crypto": {"commission_bps": 0.0,
                                               "slippage_bps": 0.0,
                                               "spread_bps": 0.0},
                                    "equity": {"commission_bps": 0.0,
                                               "slippage_bps": 0.0,
                                               "spread_bps": 0.0},
                                    "fx": {"commission_bps": 0.0,
                                           "slippage_bps": 0.0,
                                           "spread_bps": 0.0}})
    return build_engine(cfg)


def _crafted_frame(levels, crash=None, gap=None):
    """A deterministic OHLCV frame: `levels` is a list of close prices
    (open = previous close, flat wicks). `crash` appends one bar with a
    deep LOW (an intra-candle stop hit); `gap` appends one bar whose
    OPEN is already below the stop (a gap-through)."""
    rows = []
    ts = pd.Timestamp("2027-01-01 00:00:00")
    prev = levels[0]
    for i, c in enumerate(levels):
        rows.append({"open": prev, "high": max(prev, c) * 1.0005,
                     "low": min(prev, c) * 0.9995, "close": c,
                     "volume": 10.0}, )
        prev = c
        ts += pd.Timedelta(minutes=1)
    # build with explicit index (one row per level)
    idx = [pd.Timestamp("2027-01-01 00:00:00") + pd.Timedelta(minutes=i)
           for i in range(len(levels))]
    df = pd.DataFrame(rows, index=idx)
    if crash is not None:
        o, h, lo, c = crash
        df.loc[ts] = {"open": o, "high": h, "low": lo, "close": c,
                      "volume": 10.0}
    if gap is not None:
        o, h, lo, c = gap
        t2 = ts + pd.Timedelta(minutes=1)
        df.loc[t2] = {"open": o, "high": h, "low": lo, "close": c,
                      "volume": 10.0}
    return df


def _flat_then_rise(flat=70, rise=30, base=100.0, step=1.0):
    """Flat prices (no signal) then a linear rise (fast EMA crosses up)
    - the deterministic entry generator for the replay tests."""
    levels = [base] * flat + [base + step * (i + 1) for i in range(rise)]
    return _crafted_frame(levels)


def _sync_dq(eng, symbol, bar_ts, **over):
    """Serve a CLEAN DQ contract for the symbol, BOUND to the given
    bar: every eligibility verdict True, the calendar verified, the
    execution facts proven. v1.9.2 binds the DQ proof to the decision
    bar - the honest fixture proves quality FOR the bar the strategy
    decides on; tests flip individual facts on top of this base."""
    base = {
        "event_status": "new", "feed_finality": "final",
        "price_integrity": "valid",
        "mark_eligible": True, "event_acceptance_eligible": True,
        "analysis_eligible": True, "entry_eligible": True,
        "freshness_eligible": True, "price_execution_eligible": True,
        "stop_evaluation_eligible": True,
        "calendar_trust": "verified", "session_state": "open",
        "reason_codes": [], "acceptance_reason_codes": [],
        "analysis_reason_codes": [], "entry_reason_codes": [],
        "execution_reason_codes": [],
        "stop_evaluation_reason_codes": [],
        "bar_ts": str(bar_ts), "event_id": f"dq|{symbol}|{bar_ts}",
        "timeframe": "1m", "execution_mode": "paper",
        "feed_source": "simulator", "finality_confidence": 1.0,
    }
    base.update(over)
    eng.agents["data_quality"].last_contracts[symbol] = base
    return base


def _mount_final_frame(eng, frame, symbol=SYM):
    """Serve a crafted frame as a symbol's committed feed (the latest
    bar is FINAL) WITH its matching DQ proof: v1.9.2 binds the DQ
    contract to the mounted bar - a proof for another candle is a
    refusal, so the fixture proves quality FOR the decision bar."""
    feed = eng.agents["data_feed"]
    feed.frames[symbol] = frame
    feed.last_final_ts[symbol] = frame.index[-1]
    _sync_dq(eng, symbol, str(frame.index[-1]))


# ======================================================================
# SB-V: the validator
# ======================================================================
def test_sb_v01_valid_document_report_shape():
    rep = validate_strategy(_doc(), EngineConfig(persist_path=""))
    assert rep["valid"] is True
    assert rep["errors"] == []
    assert len(rep["strategy_fingerprint"]) == 64
    int(rep["strategy_fingerprint"][:16], 16)  # it is hex
    assert rep["warmup_bars"] == 41  # ema40 -> period + 1
    assert rep["normalized"]["symbol"] == SYM


def test_sb_v02_unknown_top_level_key_is_a_loud_error():
    rep = validate_strategy(_doc(typo_key=1), EngineConfig(persist_path=""))
    assert rep["valid"] is False
    codes = [e["code"] for e in rep["errors"]]
    assert "unknown_key" in codes
    msg = [e for e in rep["errors"] if e["code"] == "unknown_key"][0]
    assert "typo_key" in msg["message"]


def test_sb_v03_wrong_schema_version_refused_with_supported_list():
    rep = validate_strategy(_doc(schema="sb/2"), None)
    assert rep["valid"] is False
    err = [e for e in rep["errors"] if e["path"] == "schema"][0]
    assert "sb/1" in err["message"]


def test_sb_v04_unknown_symbol_refused_with_known_list():
    rep = validate_strategy(_doc(symbol="NOPE/XYZ"),
                            EngineConfig(persist_path=""))
    assert rep["valid"] is False
    err = [e for e in rep["errors"] if e["code"] == "unknown_symbol"][0]
    assert "NOPE/XYZ" in err["message"] and SYM in err["message"]


def test_sb_v05_unknown_indicator_kind_refused_with_registry():
    rep = validate_strategy(
        _doc(indicators=[{"id": "x", "kind": "moonshot", "period": 5}]),
        None)
    assert rep["valid"] is False
    err = [e for e in rep["errors"] if e["code"] == "unknown_indicator"][0]
    assert "ema" in err["message"] and "bollinger" in err["message"]


def test_sb_v06_indicator_param_ranges_refused_not_clamped():
    for bad in (1, 1001, -3):
        rep = validate_strategy(
            _doc(indicators=[{"id": "x", "kind": "ema", "period": bad}]),
            None)
        assert rep["valid"] is False
        assert any(e["code"] == "out_of_range" for e in rep["errors"]), bad


def test_sb_v07_boolean_period_trap_refused():
    # bool IS an int in Python - an explicit exclusion (adversarial)
    rep = validate_strategy(
        _doc(indicators=[{"id": "x", "kind": "ema", "period": True}]),
        None)
    assert rep["valid"] is False
    assert any(e["code"] == "invalid_value"
               and "period" in e["path"] for e in rep["errors"])


def test_sb_v08_string_number_refused():
    rep = validate_strategy(
        _doc(indicators=[{"id": "x", "kind": "ema", "period": "8"}]), None)
    assert rep["valid"] is False
    assert any(e["code"] == "invalid_value" for e in rep["errors"])


def test_sb_v09_duplicate_ids_and_dot_namespace_refused():
    rep = validate_strategy(_doc(indicators=[
        {"id": "a", "kind": "ema", "period": 5},
        {"id": "a", "kind": "sma", "period": 5}]), None)
    assert any(e["code"] == "duplicate_id" for e in rep["errors"])
    rep2 = validate_strategy(_doc(indicators=[
        {"id": "a.b", "kind": "ema", "period": 5}]), None)
    assert any(e["code"] == "invalid_id" for e in rep2["errors"])


def test_sb_v10_macd_crossed_params_refused():
    rep = validate_strategy(_doc(indicators=[
        {"id": "m", "kind": "macd", "fast": 26, "slow": 12, "sig": 9},
        {"id": "s", "kind": "ema", "period": 40}]), None)
    assert rep["valid"] is False


def test_sb_v11_missing_stop_is_a_refusal_naked_positions_do_not_exist():
    d = _doc()
    del d["execution"]["stop_dist"]
    rep = validate_strategy(d, None)
    assert rep["valid"] is False
    assert any("stop" in e["message"].lower()
               for e in rep["errors"])


def test_sb_v12_stop_above_the_engine_ceiling_refused_not_clamped():
    # R4-04: stop_ratio_max is a REFUSAL bound, never a silent clamp
    cfg = EngineConfig(persist_path="", stop_ratio_max=0.1)
    rep = validate_strategy(_doc(execution={"stop_dist": 0.2}), cfg)
    assert rep["valid"] is False
    err = [e for e in rep["errors"] if e["code"] == "out_of_range"][0]
    assert "0.1" in err["message"]
    # exactly at the ceiling is allowed
    rep2 = validate_strategy(_doc(execution={"stop_dist": 0.1}), cfg)
    assert rep2["valid"] is True


def test_sb_v13_sizing_ranges_and_modes():
    for bad in ({"mode": "risk_pct", "risk_pct": 6.0},
                {"mode": "risk_pct", "risk_pct": 0.01},
                {"mode": "notional_pct", "notional_pct": 200.0},
                {"mode": "gut_feel", "risk_pct": 1.0}):
        rep = validate_strategy(_doc(sizing=bad), None)
        assert rep["valid"] is False, bad
    rep = validate_strategy(_doc(
        sizing={"mode": "notional_pct", "notional_pct": 10.0}), None)
    assert rep["valid"] is True


def test_sb_v14_no_entry_rule_is_a_refusal():
    d = _doc()
    del d["entry_long"]
    rep = validate_strategy(d, None)
    assert rep["valid"] is False
    assert any(e["path"] == "entry_long/entry_short"
               for e in rep["errors"])


def test_sb_v15_stop_only_strategy_validates_with_a_warning():
    d = _doc()
    del d["exit_long"]
    rep = validate_strategy(d, None)
    assert rep["valid"] is True  # deliberate stop-only is a choice
    assert any(w["code"] == "stop_only_exit"
               for w in rep["warnings"])


def test_sb_v16_constant_condition_is_a_warning_not_an_error():
    # both operands are LITERALS: the rule is dead weight (and usually
    # a misspelled indicator id) - warn, never silently accept
    rep = validate_strategy(_doc(entry_long="0 > 1"), None)
    assert rep["valid"] is True
    assert any(w["code"] == "constant_condition"
               for w in rep["warnings"])


def test_sb_v17_fingerprint_binds_behaviour_not_prose():
    a = validate_strategy(_doc(), None)
    b = validate_strategy(
        _doc(name="renamed", description="re-described"), None)
    c = validate_strategy(_doc(entry_long="fast >= slow"), None)
    assert a["strategy_fingerprint"] == b["strategy_fingerprint"]
    assert a["strategy_fingerprint"] != c["strategy_fingerprint"]


def test_sb_v18_fingerprint_stable_across_expression_whitespace():
    a = validate_strategy(_doc(entry_long="fast > slow"), None)
    b = validate_strategy(_doc(entry_long="fast  >   slow"), None)
    assert a["strategy_fingerprint"] == b["strategy_fingerprint"]


def test_sb_v19_all_errors_collected_not_fail_fast():
    d = _doc(symbol="NOPE", sizing={"mode": "bad"},
             indicators=[{"id": "x", "kind": "nope"}])
    del d["execution"]
    rep = validate_strategy(d, None)
    assert rep["valid"] is False
    assert len(rep["errors"]) >= 4


def test_sb_v20_canonical_doc_is_deterministic_json():
    rep = validate_strategy(_doc(), None)
    c1 = canonical_doc(rep["normalized"])
    c2 = canonical_doc(validate_strategy(_doc(), None)["normalized"])
    assert c1 == c2
    json.loads(c1)  # it IS json
    # no formatting noise between tokens (the only spaces live inside
    # the canonical re-printed rule strings, e.g. "fast > slow")
    assert ": " not in c1 and ", " not in c1


# ======================================================================
# SB-P: the expression parser
# ======================================================================
def test_sb_p01_parse_and_roundtrip():
    ast = parse_expression("fast > slow AND mo < 70")
    from strategy.dsl import ast_to_str
    assert ast_to_str(ast) == "fast > slow AND mo < 70"


def test_sb_p02_precedence_or_of_ands():
    ast = parse_expression("a > 1 AND b > 2 OR c > 3 AND d > 4")
    assert ast["op"] == "or"
    assert ast["left"]["op"] == "and"
    assert ast["right"]["op"] == "and"


def test_sb_p03_not_binds_above_comparison_like_python():
    ast = parse_expression("NOT a > 1 AND b > 2")
    assert ast["op"] == "and"
    assert ast["left"]["op"] == "not"


def test_sb_p04_lowercase_keyword_gets_the_uppercase_hint():
    with pytest.raises(DSLError) as ei:
        parse_expression("a > 1 and b > 2")
    assert "UPPERCASE" in str(ei.value)


def test_sb_p05_bare_operand_is_not_a_condition():
    with pytest.raises(DSLError) as ei:
        parse_expression("a > 1 AND b")
    assert "not a condition" in str(ei.value)
    # a parenthesised GROUP is a complete condition - not an error
    ast = parse_expression("(a > 1) AND (b < 2 OR c > 3)")
    assert ast["op"] == "and"


def test_sb_p06_single_equals_hint():
    with pytest.raises(DSLError) as ei:
        parse_expression("a = 1")
    assert "==" in str(ei.value)


def test_sb_p07_unbalanced_parens_and_trailing_garbage():
    with pytest.raises(DSLError):
        parse_expression("(a > 1")
    with pytest.raises(DSLError):
        parse_expression("a > 1 b > 2")
    with pytest.raises(DSLError):
        parse_expression("a > 1 @")


def test_sb_p08_empty_and_too_long_expressions():
    with pytest.raises(DSLError):
        parse_expression("   ")
    with pytest.raises(DSLError):
        parse_expression("a > 1 AND " * 60 + "a > 1")


def test_sb_p09_eval_ast_nan_is_false_not_true():
    df = pd.DataFrame({"close": [1.0, float("nan")]})
    from strategy.dsl import parse_expression
    ast = parse_expression("close > 0")
    got = _eval_ast(ast, {}, df)
    assert bool(got.iloc[0]) is True
    assert bool(got.iloc[1]) is False  # NaN -> False (the safe way)


# ======================================================================
# SB-C: the compiler
# ======================================================================
def test_sb_c01_compile_invalid_raises_with_the_full_report():
    with pytest.raises(StrategyValidationError) as ei:
        compile_strategy(_doc(symbol="NOPE"), EngineConfig(persist_path=""))
    assert len(ei.value.report["errors"]) >= 1


def test_sb_c02_decide_enter_long_on_a_rising_frame():
    c = compile_strategy(_doc(), None)
    d = c.decide(_flat_then_rise(), equity=100000.0, position_qty=0.0)
    assert d["decision"] == "enter_long"
    assert d["target_qty"] > 0
    assert d["stop_dist"] == 0.02
    assert d["event_id"].startswith(f"sb:{c.short_id}:{SYM}:")
    assert d["event_id"].endswith(":enter_long")


def test_sb_c03_warmup_abstains_with_missing_indicator_names():
    c = compile_strategy(_doc(), None)
    d = c.decide(_flat_then_rise().head(30), equity=100000.0,
                 position_qty=0.0)
    assert d["decision"] == "abstain"
    assert d["reason"] == "warmup_incomplete"
    assert "slow" in d["missing"]


def test_sb_c04_conflicting_entries_abstain():
    d = _doc(entry_long="close > 0", entry_short="close > 0",
             exit_long="close < 0", exit_short="close < 0")
    c = compile_strategy(d, None)
    out = c.decide(_flat_then_rise(), equity=100000.0, position_qty=0.0)
    assert out["decision"] == "abstain"
    assert out["reason"] == "conflicting_entries"


def test_sb_c05_no_implicit_reversal():
    c = compile_strategy(_doc(), None)
    frame = _flat_then_rise()
    # long open, entry_short fires, exit_long does NOT: hold, not flip
    out = c.decide(frame, equity=100000.0, position_qty=1.0)
    assert out["decision"] == "hold"
    assert out["reason"] == "long_position_open_no_exit_signal"


def test_sb_c06_exit_long_from_an_open_long():
    # flat then FALLING: fast ema below slow ema
    levels = [100.0] * 60 + [100.0 - (i + 1) for i in range(30)]
    c = compile_strategy(_doc(), None)
    out = c.decide(_crafted_frame(levels), equity=100000.0,
                   position_qty=1.0)
    assert out["decision"] == "exit_long"
    assert out["target_qty"] == 0.0


def test_sb_c07_sizing_math_exact_and_capped():
    # UNCAPPED: risk 0.4% of 100k = 400; stop 2% at price 50 ->
    # qty = 400 / (0.02 * 50) = 400 - exactly the declared stop loss
    c = compile_strategy(
        _doc(sizing={"mode": "risk_pct", "risk_pct": 0.4}), None)
    assert abs(c._size(100000.0, 50.0) - 400.0) < 1e-9
    # CAPPED: risk 1% wants 1000 units (50% of equity as notional) -
    # the account's 25% cap truncates it to 500 units, the strategy
    # may be MORE conservative than the account, never more exposed
    c1 = compile_strategy(
        _doc(sizing={"mode": "risk_pct", "risk_pct": 1.0}), None)
    assert abs(c1._size(100000.0, 50.0) - 500.0) < 1e-9
    # notional 100% of equity is capped to the same 25%
    c2 = compile_strategy(
        _doc(sizing={"mode": "notional_pct", "notional_pct": 100.0}),
        EngineConfig(persist_path="", max_position_pct=0.25))
    assert abs(c2._size(100000.0, 50.0) - 500.0) < 1e-9


def test_sb_c08_size_zero_or_negative_equity_is_an_abstain():
    c = compile_strategy(_doc(), None)
    d = c.decide(_flat_then_rise(), equity=0.0, position_qty=0.0)
    assert d["decision"] == "abstain"
    assert d["reason"] == "size_too_small"


def test_sb_c09_no_lookahead_future_bars_never_change_past_decisions():
    c = compile_strategy(_doc(), None)
    frame = _flat_then_rise()
    _, cond_a = c.evaluate_series(frame)
    wild = frame.copy()
    wild.loc[wild.index[-1] + pd.Timedelta(minutes=1)] = {
        "open": 9e9, "high": 9e9, "low": 1e-9, "close": 9e9,
        "volume": 1e9}
    _, cond_b = c.evaluate_series(wild)
    for key in cond_a:
        assert list(cond_a[key]) == list(cond_b[key].iloc[:len(frame)])


def test_sb_c10_decide_is_pure_deterministic():
    c = compile_strategy(_doc(), None)
    frame = _flat_then_rise()
    a = c.decide(frame, equity=100000.0, position_qty=0.0)
    b = c.decide(frame, equity=100000.0, position_qty=0.0)
    assert a == b


def test_sb_c11_describe_roundtrips_the_rules_the_engine_will_run():
    c = compile_strategy(_doc(), None)
    desc = c.describe()
    assert desc["rules"]["entry_long"] == "fast > slow"
    assert desc["stop_contract"]["stop_dist"] == 0.02
    assert desc["decision_price"].startswith("close")


# ======================================================================
# SB-R: the research replay
# ======================================================================
def _engine_with_frame(frame, symbol=SYM):
    eng = _zero_cost_engine(symbols=(symbol,))
    eng.agents["data_feed"].sim.state[symbol]["bars"] = frame
    return eng


def _first_true_row(compiled, frame, key="entry_long"):
    _, cond = compiled.evaluate_series(frame)
    s = cond[key]
    for i in range(compiled.warmup_bars, len(frame)):
        if bool(s.iloc[i]):
            return i
    return None


def test_sb_r01_entry_fills_at_the_next_bar_open_never_the_decision_close():
    frame = _flat_then_rise()
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    entry = [t for t in res["trades"]
             if t["fill_id"].endswith("-open")][0]
    decision_i = _first_true_row(c, frame)
    assert decision_i is not None
    fill_ts = pd.Timestamp(entry["bar_ts"])
    # the fill is the bar AFTER the decision bar, at that bar's OPEN
    assert fill_ts == frame.index[decision_i + 1]
    assert entry["price"] == float(frame["open"].iloc[decision_i + 1])


def test_sb_r02_with_costs_every_fill_pays_the_broker_channels():
    eng = _zero_cost_engine()
    # now make the costs NON-zero on the same crafted frame
    eng.config.class_costs["crypto"] = {"commission_bps": 10.0,
                                       "slippage_bps": 4.0,
                                       "spread_bps": 6.0}
    frame = _flat_then_rise()
    eng.agents["data_feed"].sim.state[SYM]["bars"] = frame
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    entry = [t for t in res["trades"]
             if t["fill_id"].endswith("-open")][0]
    decision_i = _first_true_row(c, frame)
    raw_open = float(frame["open"].iloc[decision_i + 1])
    expected = raw_open * (1 + (4.0 + 6.0 / 2.0) / 1e4)  # buy pays
    assert abs(entry["price"] - expected) < 1e-9
    assert entry["commission"] > 0.0
    assert res["cost_model"]["basis"]  # declared, never a provider quote


def test_sb_r03_stop_fills_intra_bar_at_the_level():
    # flat -> rise triggers the entry; then one deep crash bar
    frame = _crafted_frame(
        [100.0] * 100 + [100.0 + (i + 1) * 1.0 for i in range(6)],
        crash=(108.0, 108.5, 90.0, 91.0))
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    # only the CLOSING legs count round trips (both legs carry the
    # trade's exit kind)
    stop_trades = [t for t in res["trades"]
                  if t["kind"] == "stop_stop" and t.get("trade_closed")]
    assert len(stop_trades) == 1
    exit_rec = stop_trades[0]
    entry = [t for t in res["trades"]
             if t["fill_id"] == exit_rec["trade_id"] + "-open"][0]
    stop_level = entry["price"] * (1 - 0.02)
    assert exit_rec["price"] == pytest.approx(stop_level, abs=1e-9)
    assert exit_rec["realized_pnl"] < 0
    assert exit_rec["mae_pct"] < 0  # the excursion is recorded


def test_sb_r04_gap_through_the_stop_fills_at_the_open():
    frame = _crafted_frame(
        [100.0] * 100 + [100.0 + (i + 1) * 1.0 for i in range(6)],
        crash=(95.0, 96.0, 90.0, 91.0))  # OPENS below the stop level
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    gap_trades = [t for t in res["trades"]
                  if t["kind"] == "stop_gap_through"
                  and t.get("trade_closed")]
    assert len(gap_trades) == 1
    assert gap_trades[0]["price"] == pytest.approx(95.0, abs=1e-9)
    assert gap_trades[0]["exit_ref_price"] == pytest.approx(95.0, abs=1e-9)


def test_sb_r05_signal_exit_at_the_next_open():
    # a WIDE stop (5%) + a gentle fall (-1/bar from the peak): the
    # stop is never touched, so the ONLY exit can be the fast < slow
    # signal crossing back down
    d = _doc(execution={"stop_dist": 0.05, "stop_basis": "test"})
    levels = [100.0] * 110 + [101.0 + i for i in range(6)] + \
        [106.0 - 1.0 * (i + 1) for i in range(9)]
    frame = _crafted_frame(levels)
    eng = _engine_with_frame(frame)
    c = compile_strategy(d, eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    exits = [t for t in res["trades"] if t["kind"] == "signal_exit"
             and t.get("trade_closed")]
    assert exits, "the gentle fall must produce a signal exit"
    # the exit fills at the bar AFTER the exit decision, at its open
    _, cond = c.evaluate_series(frame)
    first_exit_true = next(
        i for i in range(c.warmup_bars, len(frame))
        if bool(cond["exit_long"].iloc[i]) and i > 110)
    exit_rec = exits[0]
    fill_ts = pd.Timestamp(exit_rec["bar_ts"])
    assert fill_ts == frame.index[first_exit_true + 1]
    assert exit_rec["price"] == float(
        frame["open"].iloc[first_exit_true + 1])
    closed = {t["trade_id"] for t in res["trades"]
              if t.get("trade_closed")}
    assert len(closed) >= 1


def test_sb_r06_forced_liquidation_is_declared_not_hidden():
    # enter and NEVER exit: the frame ends while the position is open
    frame = _crafted_frame([100.0] * 100 + [100.0 + i for i in range(8)])
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    assert res["forced_liquidation"] is True
    assert res["open_at_end"] == 1
    kinds = {t["kind"] for t in res["trades"]}
    assert "forced_liquidation" in kinds


def test_sb_r07_zero_trade_run_is_labelled_no_trades_honestly():
    frame = _flat_then_rise(flat=120, rise=0)  # flat: cross never fires
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    assert res["verdict"]["label"] == "no_trades"
    assert res["verdict"]["reason"] is not None
    assert res["n_trades_closed"] == 0
    assert res["final_equity"] == res["initial_capital"]
    assert res["sample"] == "in_sample_only"


def test_sb_r08_insufficient_history_is_a_verdict_not_a_crash():
    frame = _flat_then_rise().head(50)  # warmup is 41 -> 50 < 43? no:
    eng = _engine_with_frame(frame)
    # force a huge warmup instead: period 999 (the frame is 50 rows)
    d = _doc(indicators=[{"id": "x", "kind": "ema", "period": 999},
                         {"id": "y", "kind": "ema", "period": 8}],
             entry_long="x > y", exit_long="x < y")
    c = compile_strategy(d, eng.config)
    res = run_strategy_research(c, eng, bars=100)
    assert res["verdict"]["label"] == "no_trades"
    assert res["verdict"]["reason"] == "insufficient_history"


def test_sb_r09_identical_inputs_identical_results():
    frame = _flat_then_rise()
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    r1 = run_strategy_research(c, eng, bars=len(frame))
    r2 = run_strategy_research(c, eng, bars=len(frame))
    assert r1["trades"] == r2["trades"]
    assert r1["equity_points"] == r2["equity_points"]
    assert r1["metrics"] == r2["metrics"]
    assert r1["strategy_fingerprint"] == r2["strategy_fingerprint"]


def test_sb_r10_run_identity_and_cost_manifest():
    frame = _flat_then_rise()
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    ident = res["run"]["config_identity"]
    assert ident["strategy_fingerprint"] == c.fingerprint
    assert ident["bars"] == len(frame)
    assert ident["semantics_version"] == res["semantics_version"]
    assert res["run"]["state"] == "completed"
    for channel in ("commission_bps", "spread_bps", "slippage_bps",
                    "stop_slippage_mult", "basis"):
        assert channel in res["cost_model"]


def test_sb_r11_bad_bars_range_is_refused():
    eng = _zero_cost_engine()
    with pytest.raises(ValueError):
        run_strategy_research(_doc(), eng, bars=99)
    with pytest.raises(ValueError):
        run_strategy_research(_doc(), eng, bars=5001)


def test_sb_r12_buy_hold_baseline_and_edge_are_computed():
    frame = _flat_then_rise()
    eng = _engine_with_frame(frame)
    c = compile_strategy(_doc(), eng.config)
    res = run_strategy_research(c, eng, bars=len(frame))
    assert isinstance(res["buy_hold_return_pct"], float)
    assert isinstance(res["edge_vs_buy_hold_pct"], float)
    # zero-cost engine: buy-hold over the same window is exact
    first_open = float(frame["open"].iloc[c.warmup_bars])
    last_close = float(frame["close"].iloc[-1])
    expected_bh = (last_close / first_open - 1.0) * 100.0
    assert res["buy_hold_return_pct"] == pytest.approx(
        expected_bh, abs=1e-6)


# ======================================================================
# SB-W: the paper deployment cycle
# ======================================================================
@pytest.fixture()
def paper_env(tmp_path):
    """An engine with committed final bars + an isolated paper broker
    whose state file lives in tmp (never the repo's state/)."""
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    for _ in range(3):
        eng.run_cycle()
    broker = paper_settings.build_paper_broker(
        eng, settings={"enabled": True, "initial_cash": 100000.0,
                       "state_path": str(tmp_path / "paper_state.json")})
    return eng, broker


def test_sb_w01_enter_submits_one_audited_strategy_order(paper_env):
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"
    order = out["order"]
    assert order["status"] == "queued"
    assert order["origin"] == "strategy"
    assert order["stop_dist"] == 0.02
    assert order["client_order_id"].startswith(f"strategy|sb:{c.short_id}:")
    assert out["ok"] is True and out["durable"] is True


def test_sb_w02_replay_is_idempotent_one_order_forever(paper_env):
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    c = compile_strategy(_doc(), eng.config)
    first = strategy_paper_cycle(c, eng, broker)
    second = strategy_paper_cycle(c, eng, broker)
    assert second["order"]["order_id"] == first["order"]["order_id"]
    strategy_orders = [o for o in broker.orders.values()
                       if o.get("origin") == "strategy"]
    assert len(strategy_orders) == 1  # the replay did NOT double


def test_sb_w03_non_final_bar_abstains_never_decides_on_partial_data(
        paper_env):
    eng, broker = paper_env
    frame = _flat_then_rise()
    feed = eng.agents["data_feed"]
    feed.frames[SYM] = frame
    # the final watermark points to an OLDER bar: the latest row is
    # still forming -> abstain, and NO order exists
    feed.last_final_ts[SYM] = frame.index[-2]
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "abstain"
    assert out["decision"]["reason"] == "bar_not_final"
    assert out["order"] is None


def test_sb_w04_no_frames_abstains_with_reason(paper_env):
    eng, broker = paper_env
    # simulate a feed that has served nothing yet for the symbol
    feed = eng.agents["data_feed"]
    feed.frames.pop(SYM, None)
    feed.last_final_ts.pop(SYM, None)
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "abstain"
    assert out["decision"]["reason"] == "no_data"
    assert out["order"] is None


def test_sb_w05_exit_is_a_sell_delta_to_flat(paper_env):
    eng, broker = paper_env
    # put a long paper position on the account, then demand the exit
    bar = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
           "volume": 1.0}
    broker.observe_price(SYM, 100.0, ts="2027-01-01 00:00:00",
                         final=True, source="simulator", bar=bar)
    broker.observe_price(SYM, 100.0, ts="2027-01-01 00:01:00",
                         final=True, source="simulator", bar=bar)
    o = broker.submit_intent({"symbol": SYM, "side": "buy", "qty": 0.5,
                              "client_order_id": "setup|1",
                              "stop_dist": 0.02})
    # the fill needs a candle STRICTLY newer than the submit watermark
    # (the event clock, C2)
    broker.observe_price(SYM, 100.0, ts="2027-01-01 00:02:00",
                         final=True, source="simulator", bar=bar)
    fills = broker.tick()
    assert fills, "the setup order must fill on the newer candle"
    pos_qty = broker.positions[SYM]["qty"]
    assert pos_qty > 0
    frame = _crafted_frame([100.0 - (i + 1) * 0.5 for i in range(50)])
    feed = eng.agents["data_feed"]
    feed.frames[SYM] = frame
    feed.last_final_ts[SYM] = frame.index[-1]
    c = compile_strategy(_doc(), eng.config)  # exit_long: fast < slow
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "exit_long"
    assert out["delta_qty"] == pytest.approx(-pos_qty)
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(pos_qty)


def test_sb_w06_kill_switch_still_gates_builder_orders(paper_env):
    eng, broker = paper_env
    broker.activate_kill_switch(operator="test",
                                reason="gate check")
    _mount_final_frame(eng, _flat_then_rise())
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    # the broker refuses the new exposure; the refusal is honest
    assert out["decision"]["decision"] == "enter_long"
    assert out["order"]["status"] == "rejected"
    assert out["ok"] is False
    assert "kill" in (out["order"].get("reason_code") or "")


def test_sb_w07_hold_and_target_match_spend_no_order(paper_env):
    eng, broker = paper_env
    frame = _crafted_frame([100.0] * 60)  # flat: no cross, no entry
    feed = eng.agents["data_feed"]
    feed.frames[SYM] = frame
    feed.last_final_ts[SYM] = frame.index[-1]
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "hold"
    assert out["order"] is None


def test_sb_w08_durable_state_survives_restore_and_stays_idempotent(
        paper_env, tmp_path):
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    path = broker.state_path
    broker.save_state()
    restored = PaperBroker.restore(
        path, symbols=list(eng.config.symbols),
        costs={SYM: {"commission_bps": 10.0, "spread_bps": 0.0,
                     "slippage_bps": 4.0}},
        state_path=path)  # the SAVED cash wins on restore (by design)
    # the restored account replays the SAME decision into idempotency
    out2 = strategy_paper_cycle(c, eng, restored)
    assert out2["order"]["order_id"] == out["order"]["order_id"]
    strategy_orders = [o for o in restored.orders.values()
                       if o.get("origin") == "strategy"]
    assert len(strategy_orders) == 1


# ---------------------------------------------------------------------
# SB-W (v1.9.1 unification): the SAME gate chain every other decision
# path runs - data quality -> session -> risk decision -> targets
# ---------------------------------------------------------------------
def _open_paper_long(broker, qty=0.5, price=100.0):
    """Put a real long position on the paper account (observed final
    prices -> submit -> fill on a strictly newer candle)."""
    bar = {"open": price, "high": price + 1.0, "low": price - 1.0,
           "close": price, "volume": 1.0}
    broker.observe_price(SYM, price, ts="2027-01-01 00:00:00",
                         final=True, source="simulator", bar=bar)
    broker.observe_price(SYM, price, ts="2027-01-01 00:01:00",
                         final=True, source="simulator", bar=bar)
    broker.submit_intent({"symbol": SYM, "side": "buy", "qty": qty,
                          "client_order_id": "setup|1",
                          "stop_dist": 0.02})
    broker.observe_price(SYM, price, ts="2027-01-01 00:02:00",
                         final=True, source="simulator", bar=bar)
    broker.tick()
    return float(broker.positions[SYM]["qty"])


def test_sb_w09_missing_dq_contract_refuses_the_entry(paper_env):
    # no proven eligible candle to enter on -> no builder entry
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    eng.agents["data_quality"].last_contracts.pop(SYM, None)
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"   # signal fires
    assert out["order"] is None                          # gate refuses
    gate = out["risk_gate"]
    assert gate["action"] == "OPEN"
    assert gate["approved_target"] is None
    assert "dq_contract_missing" in gate["block_reasons"]
    assert gate["allow_new_entry"] is False
    # de-risking stays possible even under the refusal
    assert gate["allow_reduce"] is True and gate["allow_close"] is True
    assert not [o for o in broker.orders.values()
                if o.get("origin") == "strategy"]


def test_sb_w10_dq_entry_not_eligible_refuses_new_exposure(paper_env):
    # a mark may be accepted while new exposure is refused (the DQ
    # contract's independent entry_eligible fact)
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    dq = eng.agents["data_quality"]
    saved = dict(dq.last_contracts[SYM])
    dq.last_contracts[SYM] = dict(saved, mark_eligible=True,
                                  entry_eligible=False)
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"
    assert out["order"] is None
    assert "dq_entry_not_eligible" in out["risk_gate"]["block_reasons"]


def test_sb_w11_unassessable_session_refuses_the_entry(paper_env):
    # an unknown session class is NEVER treated as open
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    eng.config.symbol_class[SYM] = "unheard_of"
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["order"] is None
    gate = out["risk_gate"]
    assert "session_unknown" in gate["block_reasons"]
    assert gate["session_state"] == "unknown_class"


def test_sb_w12_breaker_flattens_an_open_builder_position(paper_env):
    # agent_17 semantics: a tripped breaker FLATTENS, it never just
    # gates - even when the strategy's own decision is HOLD
    eng, broker = paper_env
    pos_qty = _open_paper_long(broker)
    assert pos_qty > 0
    # trip the account-of-record breaker: peak 20% above the current
    # equity -> a drawdown beyond the 10% trip level
    broker.peak_equity = broker.equity() * 1.2
    _mount_final_frame(eng, _flat_then_rise())  # rising: no exit signal
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "hold"   # the signal holds
    gate = out["risk_gate"]
    assert gate["action"] == "CLOSE"               # the chain flattens
    assert gate["approved_target"] == 0.0
    assert gate["block_reasons"] == ["circuit_breaker"]
    assert gate["clamped_to_flat"] is True
    order = out["order"]
    assert order["side"] == "sell"
    assert order["qty"] == pytest.approx(pos_qty)
    # the flatten is the RISK CHAIN's order, honestly labelled
    assert order["client_order_id"].endswith(":risk_flatten")
    assert order["origin"] == "strategy"


def test_sb_w13_failed_state_restore_refuses_new_exposure(paper_env):
    # P0-06: an engine that could not safely restore its state must
    # not add exposure; reduce/close stay allowed
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    eng.execution_fault_latch = True
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["order"] is None
    assert "state_restore_failed" in out["risk_gate"]["block_reasons"]
    assert out["risk_gate"]["allow_reduce"] is True


def test_sb_w14_target_clamped_to_the_account_cap(paper_env):
    # the account of record's own per-symbol cap bounds the approved
    # target (the broker would refuse it otherwise - the gate clamps
    # instead, exactly like agent_17's sizing cap)
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    broker.max_position_pct = 0.10     # tighter than the engine's 0.25
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    gate = out["risk_gate"]
    assert gate["action"] == "OPEN"
    assert any(t.startswith("clamp_per_symbol_cap")
               for t in gate["trace"])
    price = out["decision"]["price"]
    expected = 0.10 * broker.equity() / price
    assert gate["approved_target"] == pytest.approx(expected, rel=1e-9)
    assert out["order"]["qty"] == pytest.approx(expected, rel=1e-9)
    assert out["order"]["status"] == "queued"


def test_sb_w15_gross_exposure_cap_refuses_new_exposure(paper_env):
    # no gross room left on the account of record -> no new entry
    eng, broker = paper_env
    # consume the room with a second symbol's position (AAPL is in
    # the engine's default symbol set)
    bar = {"open": 250.0, "high": 251.0, "low": 249.0, "close": 250.0,
           "volume": 1.0}
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:00:00",
                         final=True, source="simulator", bar=bar)
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:01:00",
                         final=True, source="simulator", bar=bar)
    qty = 0.25 * broker.equity() / 250.0
    broker.submit_intent({"symbol": "AAPL", "side": "buy", "qty": qty,
                          "client_order_id": "setup|aapl"})
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:02:00",
                         final=True, source="simulator", bar=bar)
    broker.tick()
    assert broker.positions.get("AAPL", {}).get("qty", 0.0) > 0
    # pin the ENGINE's AAPL feed to the same 250.0 mark (the cycle
    # feeds every configured symbol's committed candle to the broker
    # BEFORE the gate runs - both sides must see the same price)
    _mount_final_frame(eng, _crafted_frame([250.0] * 60), symbol="AAPL")
    # shrink the cap until the builder's BTC entry has no room left
    gross = 0.0
    for s, p in broker.positions.items():
        mark = (broker.last_final_bar.get(s) or {}).get("close") \
            or p.get("avg_price", 0.0)
        gross += abs(p["qty"] * float(mark))
    equity = broker.equity()
    broker.gross_exposure_cap = (gross + 0.004 * equity) / equity
    _mount_final_frame(eng, _flat_then_rise())
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"
    assert out["order"] is None
    gate = out["risk_gate"]
    assert "gross_exposure_cap" in gate["block_reasons"]
    assert gate["action"] == "HOLD"


def test_sb_w16_close_always_passes_blocked_entry_gates(paper_env):
    # P0-02: an entry gate must NEVER prevent closing - the exit
    # submits while the very same contract refuses new exposure
    eng, broker = paper_env
    pos_qty = _open_paper_long(broker)
    frame = _crafted_frame([100.0 - (i + 1) * 0.5 for i in range(50)])
    _mount_final_frame(eng, frame)          # falling: exit_long fires
    dq = eng.agents["data_quality"]
    dq.last_contracts[SYM] = dict(dq.last_contracts[SYM],
                                  entry_eligible=False,
                                  mark_eligible=True)
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "exit_long"
    gate = out["risk_gate"]
    assert gate["action"] == "CLOSE"
    assert gate["approved_target"] == 0.0
    assert "dq_entry_not_eligible" in gate["block_reasons"]
    assert out["order"]["side"] == "sell"
    assert out["order"]["qty"] == pytest.approx(pos_qty)


def test_sb_w17_reverse_under_an_entry_block_is_clamped_to_flat(
        paper_env):
    # agent_17 STAGE 3: a REVERSE under an active block is CLAMPED to
    # FLAT - no opposite position may open while gates are blocked
    # v1.9.2: the DQ proof is BOUND to the decision bar ("t") - the
    # direct gate calls carry their own bar identity
    eng, broker = paper_env
    _sync_dq(eng, SYM, "t", entry_eligible=False)
    g = strategy_risk_gate(eng, broker, SYM, requested_target=-4.0,
                           current_qty=2.0, price=100.0, stop_dist=0.02,
                           bar_ts="t")
    assert g["action"] == "CLOSE"
    assert g["approved_target"] == 0.0
    assert g["clamped_to_flat"] is True
    assert "reverse_clamped_to_flat" in g["trace"]
    assert "dq_entry_not_eligible" in g["block_reasons"]
    # the mirror case: clean gates approve the same reverse
    _sync_dq(eng, SYM, "t")
    g2 = strategy_risk_gate(eng, broker, SYM, requested_target=-4.0,
                            current_qty=2.0, price=100.0,
                            stop_dist=0.02, bar_ts="t")
    assert g2["action"] == "REVERSE"
    assert g2["approved_target"] == pytest.approx(-4.0)
    assert g2["block_reasons"] == []


def test_sb_w18_stale_dq_contract_refuses_the_entry(paper_env):
    # v1.9.2 (review P1-1): the DQ proof must be FOR the decision bar -
    # a contract left over from an OLDER candle (every eligibility fact
    # green) proves nothing about the bar the strategy decided on; the
    # mismatch is a refusal, never a silently accepted stale proof
    eng, broker = paper_env
    frame = _flat_then_rise()
    _mount_final_frame(eng, frame)
    dq = eng.agents["data_quality"]
    stale = dict(dq.last_contracts[SYM])
    stale["bar_ts"] = str(frame.index[-2])      # one candle too old
    dq.last_contracts[SYM] = stale
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"   # signal fires
    assert out["order"] is None                          # proof refused
    gate = out["risk_gate"]
    assert gate["action"] == "OPEN"
    assert gate["approved_target"] is None
    assert "dq_bar_mismatch" in gate["block_reasons"]
    assert gate["allow_new_entry"] is False
    # de-risking stays possible even under the stale proof (P0-02)
    assert gate["allow_reduce"] is True and gate["allow_close"] is True
    assert not [o for o in broker.orders.values()
                if o.get("origin") == "strategy"]


def test_sb_w19_stale_data_facts_refuse_new_exposure(paper_env):
    # v1.9.2 (review P1-2): entry_eligible alone is NOT a data
    # permission - the DQ contract computes freshness_eligible and
    # price_execution_eligible as INDEPENDENT verdicts; a mark may be
    # accepted and the entry gate green while the data is stale or the
    # OHLC may not drive execution
    eng, broker = paper_env
    _mount_final_frame(eng, _flat_then_rise())
    dq = eng.agents["data_quality"]
    c = compile_strategy(_doc(), eng.config)
    out = strategy_paper_cycle(c, eng, broker)
    assert out["decision"]["decision"] == "enter_long"   # clean baseline
    assert out["order"] is not None
    assert out["risk_gate"]["block_reasons"] == []
    # a stale freshness verdict refuses the NEW exposure
    dq.last_contracts[SYM] = dict(dq.last_contracts[SYM],
                                  freshness_eligible=False)
    out2 = strategy_paper_cycle(c, eng, broker)
    assert out2["decision"]["decision"] == "enter_long"
    assert out2["order"] is None
    assert "dq_data_stale" in out2["risk_gate"]["block_reasons"]
    # the mirror: an unproven execution price refuses it too
    dq.last_contracts[SYM] = dict(dq.last_contracts[SYM],
                                  freshness_eligible=True,
                                  price_execution_eligible=False)
    out3 = strategy_paper_cycle(c, eng, broker)
    assert out3["order"] is None
    assert "dq_execution_not_proven" in out3["risk_gate"]["block_reasons"]


def test_sb_w20_the_gross_room_is_the_addable_headroom(paper_env):
    # v1.9.2 (review P1-3): the gross room is the ADDABLE headroom
    # (cap - gross) - the same delta the broker's own independent
    # check allows. The old formula (cap - gross + cur_notional)
    # counted the symbol's open position twice and approved targets
    # cur_notional ABOVE the account's cap - the paper broker then
    # refused the gate-approved order (the gate/broker divergence)
    eng, broker = paper_env
    pos_qty = _open_paper_long(broker)      # a real SYM long exists
    assert pos_qty > 0
    # a second symbol consumes most of the gross room (AAPL is in the
    # engine's default symbol set)
    bar = {"open": 250.0, "high": 251.0, "low": 249.0, "close": 250.0,
           "volume": 1.0}
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:00:00",
                         final=True, source="simulator", bar=bar)
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:01:00",
                         final=True, source="simulator", bar=bar)
    aapl_qty = 0.25 * broker.equity() / 250.0
    broker.submit_intent({"symbol": "AAPL", "side": "buy",
                          "qty": aapl_qty,
                          "client_order_id": "setup|aapl"})
    broker.observe_price("AAPL", 250.0, ts="2027-01-01 00:02:00",
                         final=True, source="simulator", bar=bar)
    broker.tick()
    assert broker.positions["AAPL"]["qty"] > 0
    # pin SYM's frame at the SAME 100.0 the broker marks it at, and
    # bind the DQ proof to that bar (the direct gate call reads the
    # broker's own marks)
    frame = _crafted_frame([100.0] * 70)
    _mount_final_frame(eng, frame)
    price = float(frame["close"].iloc[-1])
    # leave exactly 3,000 of ADDABLE room on the account
    equity = broker.equity()
    gross = sum(abs(p["qty"] * ((broker.last_final_bar.get(s) or {})
                                 .get("close") or p.get("avg_price", 0.0)))
                for s, p in broker.positions.items())
    broker.gross_exposure_cap = (gross + 3000.0) / equity
    # a target far beyond the true headroom: the per-symbol cap clamps
    # first, then the gross room clamps to the broker's own bound
    g = strategy_risk_gate(eng, broker, SYM, requested_target=500.5,
                           current_qty=pos_qty, price=price,
                           stop_dist=0.02, bar_ts=str(frame.index[-1]))
    assert g["action"] == "INCREASE"
    assert any(t.startswith("clamp_per_symbol_cap") for t in g["trace"])
    assert "clamp_gross_exposure_room" in g["trace"]
    cur_notional = abs(pos_qty) * price
    # the approved target's notional is EXACTLY the broker's bound:
    # cur_notional + the addable headroom, never cur_notional above it
    assert g["approved_target"] * price == pytest.approx(
        cur_notional + 3000.0, rel=1e-9)
    assert g["gross_room"] == pytest.approx(3000.0, rel=1e-9)
    # the honest proof of no gate/broker divergence: the broker ACCEPTS
    # a delta inside the true headroom...
    inside = broker.submit_intent(
        {"symbol": SYM, "side": "buy", "qty": 1500.0 / price,
         "client_order_id": "w20|inside", "stop_dist": 0.02})
    assert inside["status"] == "queued"
    # ...while the OLD double-counted bound (cur_notional beyond the
    # cap) is still refused by the broker's independent check
    old_style = broker.submit_intent(
        {"symbol": SYM, "side": "buy",
         "qty": (cur_notional + 3000.0 + cur_notional) / price - pos_qty,
         "client_order_id": "w20|old", "stop_dist": 0.02})
    assert old_style["status"] == "rejected"
    assert old_style["reason_code"] == "gross_exposure_cap_exceeded"


# ======================================================================
# SB-A: the API contract
# ======================================================================
@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    """An isolated app: config file in tmp (paper enabled, state in
    tmp) so the test never touches the repo's state/paper_state.json."""
    cfg_dir = tmp_path / "cfg"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "config" / "config.json").write_text(json.dumps({
        "paper": {"enabled": True,
                  "state_path": str(tmp_path / "paper_state.json")}}))
    monkeypatch.chdir(cfg_dir)
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    for _ in range(3):
        eng.run_cycle()
    _mount_final_frame(eng, _flat_then_rise())
    return TestClient(create_app(eng)), eng


def test_sb_a01_validate_ok_returns_the_report(api_env):
    client, _ = api_env
    r = client.post("/api/strategy/validate", json={"strategy": _doc()})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["valid"] is True
    assert body["strategy_fingerprint"]
    assert body["warmup_bars"] == 41


def test_sb_a02_validate_refusal_is_a_result_not_an_http_error(api_env):
    client, _ = api_env
    d = _doc()
    d["execution"]["stop_dist"] = 9.9  # above the ceiling
    r = client.post("/api/strategy/validate", json={"strategy": d})
    assert r.status_code == 200
    body = r.json()
    assert body["valid"] is False
    assert any(e["code"] == "out_of_range" for e in body["errors"])


def test_sb_a03_compile_ok_and_refused(api_env):
    client, _ = api_env
    r = client.post("/api/strategy/compile", json={"strategy": _doc()})
    assert r.status_code == 200
    comp = r.json()["compiled"]
    assert comp["rules"]["entry_long"] == "fast > slow"
    assert comp["stop_contract"]["stop_dist"] == 0.02
    # refusal: 400 envelope carrying the FULL validation report
    r2 = client.post("/api/strategy/compile",
                     json={"strategy": _doc(symbol="NOPE")})
    assert r2.status_code == 400
    body = r2.json()
    assert body["error"]["reason"] == "strategy_validation_failed"
    assert body["detail"]["errors"]


def test_sb_a04_research_full_result_and_identity(api_env):
    client, _ = api_env
    r = client.post("/api/strategy/research",
                    json={"strategy": _doc(), "bars": 200})
    assert r.status_code == 200
    body = r.json()
    assert body["run"]["state"] == "completed"
    assert body["verdict"]["label"] in ("traded", "no_trades")
    assert body["sample"] == "in_sample_only"
    assert body["run"]["config_identity"]["strategy_fingerprint"]


def test_sb_a05_research_bars_bounds_strict(api_env):
    client, _ = api_env
    for bad in (10, 5001, True, "300"):
        r = client.post("/api/strategy/research",
                        json={"strategy": _doc(), "bars": bad})
        assert r.status_code == 400, bad
        assert r.json()["error"]["reason"] == "bars_out_of_range"


def test_sb_a06_paper_cycle_full_contract(api_env):
    client, _ = api_env
    r = client.post("/api/strategy/paper/cycle",
                    json={"strategy": _doc()})
    assert r.status_code == 200
    body = r.json()
    assert body["decision"]["decision"] == "enter_long"
    assert body["order"]["origin"] == "strategy"
    assert body["durable"] is True
    assert body["order"]["client_order_id"].startswith("strategy|sb:")
    # idempotent replay over HTTP
    r2 = client.post("/api/strategy/paper/cycle",
                     json={"strategy": _doc()})
    assert r2.json()["order"]["order_id"] == body["order"]["order_id"]


def test_sb_a07_paper_disabled_is_a_404(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg2"
    (cfg_dir / "config").mkdir(parents=True)
    (cfg_dir / "config" / "config.json").write_text(json.dumps(
        {"paper": {"enabled": False}}))
    monkeypatch.chdir(cfg_dir)
    eng = build_engine(EngineConfig(persist_path="",
                                    execution_mode="paper"))
    client = TestClient(create_app(eng))
    r = client.post("/api/strategy/paper/cycle",
                    json={"strategy": _doc()})
    assert r.status_code == 404
    r2 = client.get("/api/paper/state")
    assert r2.status_code == 404  # the same gate as the paper routes


def test_sb_a08_envelope_on_malformed_bodies(api_env):
    client, _ = api_env
    r = client.post("/api/strategy/validate",
                    content=b"this is not json")
    assert r.status_code == 400
    assert r.json()["error"]["reason"] == "body_not_json"
    r2 = client.post("/api/strategy/validate",
                     json={"strategy": ["a", "list"]})
    assert r2.status_code == 400
    assert r2.json()["error"]["reason"] == "strategy_not_object"


def test_sb_a09_stateless_deployment_renamed_strategy_same_orders(
        api_env):
    client, _ = api_env
    doc_a = _doc()
    doc_b = _doc(name="renamed-identical-behaviour")
    r1 = client.post("/api/strategy/paper/cycle",
                     json={"strategy": doc_a})
    r2 = client.post("/api/strategy/paper/cycle",
                     json={"strategy": doc_b})
    # same behaviour -> same fingerprint -> SAME deterministic order id
    assert r1.json()["order"]["order_id"] == r2.json()["order"]["order_id"]
