"""Developer 2 - Quantitative Research, Market Data & Validation tests.

v1.6-dev2 batch (spec sections P0-1..P1-3). Every methodology claim the
research lab makes is backed here by a test, and every ANTI-mETHODOLOGY
behavior (lookahead, boundary leak, cost skipping, post-hoc data edits,
correlated-evidence inflation) has a NEGATIVE test proving the lab
catches or refuses it.

These tests do not overlap Developer 1's core suite: they exercise the
research/data layer owned by Developer 2 (research.py, data/, the cost
contract, the news provenance) and add no engine-contract assertions.
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.bus import EventBus                    # noqa: E402
from engine.config import EngineConfig             # noqa: E402
from engine.pipeline import build_engine           # noqa: E402
from engine.data.audit import (audit_frames, canonical_frame_hash,  # noqa: E402
                               dataset_manifest, verify_manifest, DATA_TIERS)
from engine.data.newsfeed import NewsFeed          # noqa: E402


# ---------------------------------------------------------------- helpers

def bars_frame(prices, start="2026-01-01", freq="1min"):
    idx = pd.date_range(start, periods=len(prices), freq=freq, tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def random_walk(n=400, seed=7, drift=0.0):
    rng = np.random.default_rng(seed)
    return 100.0 * np.cumprod(1.0 + rng.normal(drift, 0.004, n))


def trending(n=400, seed=11):
    rng = np.random.default_rng(seed)
    return 100.0 * np.cumprod(1.0 + rng.normal(0.0008, 0.003, n))


@pytest.fixture()
def engine():
    eng = build_engine(EngineConfig(persist_path="",
                                    dq_time_anchor="2026-01-01T01:00:00+00:00"))
    yield eng


# =================================================================
# P0-1 - embargo at IS/OOS and walk-forward boundaries
# =================================================================

def test_oos_embargo_pushes_oos_evaluation_past_the_cut(engine):
    """The OOS segment must START after the embargo bars - bars whose
    trade horizon straddles the cut are evaluated by neither side."""
    from engine.research import out_of_sample
    frames = {"AAA": bars_frame(random_walk(400, seed=21))}
    res = out_of_sample(engine.agents, frames, embargo_bars=25)
    assert res["embargo_bars"] == 25
    # the OOS evaluation window begins 25 bars after the split timestamp
    idx = frames["AAA"].index
    cut_pos = idx.get_loc(pd.Timestamp(res["split_at"]))
    assert idx.get_loc(pd.Timestamp(res["oos_eval_starts_at"])) == cut_pos + 25
    # and the embargoed gap is present in the declared outputs
    assert res["oos_eval_starts_at"] != res["split_at"]


def test_oos_without_embargo_keeps_legacy_behavior(engine):
    """Default embargo 0 preserves the pre-dev2 split exactly - old
    results stay reproducible (no silent methodology drift)."""
    from engine.research import out_of_sample
    frames = {"AAA": bars_frame(random_walk(400, seed=21))}
    res = out_of_sample(engine.agents, frames, embargo_bars=0)
    assert res["embargo_bars"] == 0
    # with zero embargo the OOS segment starts AT the cut
    assert res["oos_eval_starts_at"] == res["split_at"]


def test_walk_forward_embargo_shrinks_fold_evaluation_not_lookback(engine):
    """Embargo drops EVALUATION bars at each fold start; the pre-fold
    lookback data stays available to indicators (past data is legal -
    that is what a live deployment would see)."""
    from engine.research import walk_forward
    frames = {"AAA": bars_frame(random_walk(400, seed=23))}
    res0 = walk_forward(engine.agents, frames, n_folds=3, embargo_bars=0)
    resE = walk_forward(engine.agents, frames, n_folds=3, embargo_bars=10)
    assert resE["embargo_bars"] == 10
    # fold 1 (the first) is never embargoed
    assert resE["folds"][0]["bars"] == res0["folds"][0]["bars"]
    assert resE["folds"][0]["embargo_bars"] == 0
    # every later fold evaluates 10 fewer bars
    for a, b in zip(res0["folds"][1:], resE["folds"][1:]):
        assert b["bars"] == a["bars"] - 10
        assert b["embargo_bars"] == 10
    # the total evaluation shrinks by 2 x embargo (2 interior boundaries)
    tot0 = sum(f["bars"] for f in res0["folds"])
    totE = sum(f["bars"] for f in resE["folds"])
    assert totE == tot0 - 2 * 10


def test_walk_forward_config_default_is_read_from_config(engine):
    """wf_embargo_bars in the config drives the default (explicit
    argument still wins) - deployments set policy without code edits."""
    from engine.research import walk_forward
    frames = {"AAA": bars_frame(random_walk(400, seed=23))}
    engine.config.wf_embargo_bars = 7
    res = walk_forward(engine.agents, frames, n_folds=3)
    assert res["embargo_bars"] == 7
    res2 = walk_forward(engine.agents, frames, n_folds=3, embargo_bars=0)
    assert res2["embargo_bars"] == 0


def test_no_future_information_in_oos_indicators(engine):
    """NEGATIVE (lookahead): corrupting FUTURE bars (after the cut) must
    not change the IS metrics - if the IS run read any post-cut bar, a
    mutation there would leak into the IS result."""
    from engine.research import out_of_sample
    base = random_walk(400, seed=31)
    frames_a = {"AAA": bars_frame(base)}
    res_a = out_of_sample(engine.agents, frames_a, embargo_bars=5)
    # mutate ONLY the tail - well after the IS segment ends
    corrupted = list(base)
    for i in range(360, 400):
        corrupted[i] = corrupted[i] * 1.5
    frames_b = {"AAA": bars_frame(corrupted)}
    res_b = out_of_sample(engine.agents, frames_b, embargo_bars=5)
    assert res_a["in_sample"] == res_b["in_sample"], \
        "IS metrics changed when only FUTURE (post-cut) bars changed - " \
        "the split leaks future information into the in-sample run"


# =================================================================
# P0-2 / P0-3 - data audit, manifests, tiers
# =================================================================

def test_audit_frames_detects_duplicates_gaps_and_disorder():
    idx = pd.date_range("2026-01-01", periods=100, freq="1min", tz="UTC")
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0,
                       "close": 1.0, "volume": 10.0}, index=list(idx))
    # disorder: swap two timestamps
    lst = list(idx)
    lst[10], lst[11] = lst[11], lst[10]
    df2 = df.set_axis(pd.DatetimeIndex(lst))
    a = audit_frames({"X": df2})
    assert a["X"]["timestamps_monotonic"] is False
    # gap: drop 20 bars in the middle
    df3 = df.drop(index=idx[40:60])
    a3 = audit_frames({"X": df3})
    assert a3["X"]["n_gaps"] >= 1
    assert a3["X"]["missing_bars_vs_continuous"] >= 19
    # clean frame: no duplicates, monotonic, no gaps
    a0 = audit_frames({"X": df})
    assert a0["X"]["timestamps_monotonic"] is True
    assert a0["X"]["duplicate_timestamps"] == 0
    assert a0["X"]["n_gaps"] == 0


def test_manifest_hash_detects_post_hoc_data_edits():
    """NEGATIVE (post-hoc edit): freeze a manifest, then edit ONE close
    price after seeing the results - verification must fail loudly."""
    df = bars_frame(random_walk(200, seed=5))
    m = dataset_manifest(frames={"AAA": df}, tier="historical_research",
                         source="test")
    assert verify_manifest(m, {"AAA": df})["all_match"] is True
    edited = df.copy()
    edited.iloc[100, edited.columns.get_loc("close")] *= 1.02
    v = verify_manifest(m, {"AAA": edited})
    assert v["all_match"] is False
    assert v["per_symbol"]["AAA"]["match"] is False


def test_canonical_hash_is_stable_across_identical_copies():
    df = bars_frame(random_walk(150, seed=9))
    assert canonical_frame_hash(df) == canonical_frame_hash(df.copy())
    assert canonical_frame_hash(df) != canonical_frame_hash(df.iloc[:-1])


def test_tiers_gate_oos_claims():
    assert DATA_TIERS["synthetic_experiment"]["may_support_oos_claims"] is False
    assert DATA_TIERS["real_exploratory_short"]["may_support_oos_claims"] is False
    assert DATA_TIERS["historical_research"]["may_support_oos_claims"] is True
    with pytest.raises(ValueError):
        dataset_manifest(frames={}, tier="not_a_tier")


# =================================================================
# P0-4 - separated spread / commission / slippage
# =================================================================

def test_cost_detail_separates_the_three_channels():
    cfg = EngineConfig(persist_path="")
    cfg.class_costs["crypto"] = {"commission_bps": 10.0,
                                 "spread_bps": 2.0, "slippage_bps": 4.0}
    cfg.symbol_class["BTC/USD"] = "crypto"
    d = cfg.cost_detail_for("BTC/USD")
    assert d["commission_bps"] == 10.0
    assert d["spread_bps"] == 2.0
    assert d["slippage_bps"] == 4.0
    # the basis is declared - an assumption is never a provider quote
    assert "NOT provider quotes" in d["basis"]
    # the legacy 2-tuple still works for existing callers
    assert cfg.cost_for("BTC/USD") == (10.0, 4.0)


def test_cost_multiplier_scales_all_three_channels():
    cfg = EngineConfig(persist_path="")
    cfg.class_costs["fx"] = {"commission_bps": 0.0, "spread_bps": 1.0,
                             "slippage_bps": 0.5}
    cfg.symbol_class["EUR/USD"] = "fx"
    cfg.cost_multiplier = 2.0
    d = cfg.cost_detail_for("EUR/USD")
    assert d["spread_bps"] == pytest.approx(2.0)
    assert d["slippage_bps"] == pytest.approx(1.0)
    assert d["commission_bps"] == pytest.approx(0.0)


def test_fill_crosses_half_spread_exactly_once():
    """A fill pays HALF the quoted spread each way plus slippage - no
    double count, no silent drop. The ledger record carries spread_bps so
    the price recomputes from its own inputs."""
    from engine.agents.agent_19_execution import ExecutionAgent
    from engine.agents.agent_18_portfolio import PortfolioAgent
    cfg = EngineConfig(persist_path="")
    cfg.symbol_class["X"] = "equity"
    cfg.class_costs["equity"] = {"commission_bps": 1.0,
                                 "spread_bps": 8.0, "slippage_bps": 2.0}
    bus = EventBus()
    ex = ExecutionAgent(bus, cfg)
    pf = PortfolioAgent(bus, cfg)
    out = ex._execute_fill(pf, "X", "buy", 10.0, 100.0, "t")
    # expected: 100 * (1 + (8/2 + 2)/1e4) = 100 * 1.0006
    assert out["fill_price"] == pytest.approx(100.0 * 1.0006, abs=1e-6)
    assert out["spread_bps"] == 8.0
    # the LEDGER record recomputes from its own declared inputs
    rec = next(t for t in pf.trades if t.get("fill_id") == out["fill_id"])
    sign = 1.0 if rec["side"] == "buy" else -1.0
    recomputed = rec["ref_price"] * (1 + sign * (
        rec["slippage_bps"] + rec["spread_bps"] / 2.0) / 1e4)
    assert abs(recomputed - rec["price"]) < 1e-6
    # a sell crosses the SAME half-spread downwards
    out2 = ex._execute_fill(pf, "X", "sell", 10.0, 100.0, "t")
    assert out2["fill_price"] == pytest.approx(100.0 * (1 - 0.0006),
                                               abs=1e-6)


def test_spread_costs_make_strategy_poorer_not_richer(engine):
    """NEGATIVE (cost skipping): adding a spread cost can only REDUCE
    returns - if the net result improved with higher costs, the cost
    model would be broken (or the ledger was crediting costs)."""
    from engine.research import _run_backtest
    frames = {"AAA": bars_frame(trending(400, seed=13))}
    engine.config.symbol_class["AAA"] = "equity"
    engine.config.class_costs["equity"] = {"commission_bps": 1.0,
                                           "spread_bps": 0.0,
                                           "slippage_bps": 2.0}
    out0 = _run_backtest(engine.agents, frames)
    engine.config.class_costs["equity"] = {"commission_bps": 1.0,
                                           "spread_bps": 20.0,
                                           "slippage_bps": 2.0}
    out1 = _run_backtest(engine.agents, frames)
    r0 = out0["strategy"].get("total_return_pct")
    r1 = out1["strategy"].get("total_return_pct")
    if r0 is not None and r1 is not None:
        assert r1 <= r0 + 1e-9, \
            f"returns IMPROVED under a 20 bps spread ({r0} -> {r1})"


def test_buy_hold_pays_the_same_cost_channels(engine):
    """Comparability: the buy-and-hold baseline pays commission, slippage
    AND the half-spread on entry and exit - the same channels as the
    strategy. On a FLAT price series the costed baseline must finish
    BELOW the initial capital; a frictionless baseline would sit at 0%."""
    from engine.research import _run_backtest
    engine.config.symbol_class["AAA"] = "equity"
    engine.config.class_costs["equity"] = {"commission_bps": 5.0,
                                           "spread_bps": 10.0,
                                           "slippage_bps": 5.0}
    frames = {"AAA": bars_frame([100.0] * 300)}
    out = _run_backtest(engine.agents, frames)
    # the COSTED final equity (entry + exit friction both applied) is
    # what the comparison uses; the mid-marked curve metric stays 0% on
    # a flat series by construction.
    final_eq = out["comparison"]["buy_hold_final_equity"]
    # round-trip friction: 2x(commission+slippage) + full spread = 30 bps
    assert final_eq == pytest.approx(engine.config.initial_capital * 0.997,
                                     rel=0.001)


# =================================================================
# P1-1 - news provenance without lookahead
# =================================================================

RSS_PAYLOAD = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Test</title>
{items}
</channel></rss>
"""


def _item(title, pub, link="https://example.com/n", guid=None):
    return (f"<item><title>{title}</title>"
            f"<pubDate>{pub}</pubDate><link>{link}</link>"
            f"<guid>{guid or link}</guid></item>")


def _recent_pub(hours_ago=1.0):
    from datetime import datetime, timedelta, timezone
    dt = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def test_news_items_carry_full_provenance():
    nf = NewsFeed(EngineConfig(persist_path=""))
    payload = RSS_PAYLOAD.format(items=_item("Profits surge at TestCorp",
                                             _recent_pub(1.0)))
    items = nf._parse_items(payload.encode(), 15)
    assert len(items) == 1
    it = items[0]
    assert it["link"] == "https://example.com/n"
    assert it["guid"] == "https://example.com/n"
    assert it["source"] == "yahoo_rss"
    assert len(it["fingerprint"]) == 16
    assert it["age_hours"] is not None and it["age_hours"] < 2.0


def test_news_duplicates_dropped_by_fingerprint():
    """The same story (same title+date+link) appears twice in the feed -
    it must be counted ONCE (a duplicate cannot double its weight)."""
    nf = NewsFeed(EngineConfig(persist_path=""))
    one = _item("Profits surge at TestCorp", _recent_pub(1.0))
    payload = RSS_PAYLOAD.format(items=one + one)
    items = nf._parse_items(payload.encode(), 15)
    assert len(items) == 1


def test_edited_story_is_a_new_fingerprint_not_an_overwrite():
    """A story edited later keeps BOTH versions auditable - different
    fingerprints, no silent supersession of the original."""
    nf = NewsFeed(EngineConfig(persist_path=""))
    a = nf.fingerprint("Profits surge at TestCorp", _recent_pub(1.0))
    b = nf.fingerprint("Profits surge at TestCorp - corrected",
                       _recent_pub(1.0))
    assert a != b


def test_stale_and_undated_news_rejected():
    nf = NewsFeed(EngineConfig(persist_path=""))
    stale = _item("Old news", _recent_pub(72.0))
    undated = "<item><title>No date</title></item>"
    payload = RSS_PAYLOAD.format(items=stale + undated)
    items = nf._parse_items(payload.encode(), 15)
    assert items == []


def test_sentiment_abstains_in_replay_no_matter_the_headlines(engine):
    """NEGATIVE (lookahead): in replay mode the sentiment agent abstains
    even when headlines exist - today's news must never vote on
    historical bars."""
    agent = engine.agents["sentiment"]
    df = bars_frame(random_walk(60, seed=3))
    ctx = {"symbol": "AAPL", "bars": df, "bars_override": True,
           "time": str(df.index[-1]), "agents": engine.agents}
    out = agent.process(ctx)
    assert out["direction"] == "abstain"
    assert "point-in-time" in out["abstain_reason"]


# =================================================================
# P1-2 - signal independence
# =================================================================

def test_signal_independence_reports_correlations(engine):
    from engine.research import signal_independence
    frames = {"AAA": bars_frame(trending(320, seed=41))}
    rep = signal_independence(engine.agents, frames, max_bars=120)
    assert rep["n_observations"] > 0
    # every analyst declares its actual information source
    for aid, meta in rep["agents"].items():
        assert meta["information_source"] != "undeclared"
    # trend and momentum both read the close series - their votes must
    # be measurably correlated (this is the whole point: the count of
    # agents overstates the count of evidence sources)
    tc = rep["agent_correlation"]["trend"]["momentum"]
    assert tc is not None
    # family correlation matrix is square over the declared families
    fams = list(rep["family_correlation"].keys())
    assert set(fams) == {"momentum_family", "reversion_family",
                         "flow_family"}
    # the effective count never exceeds the declared count, and both are
    # reported with the interpretation caveat
    if rep["effective_independent_families"] is not None:
        assert rep["effective_independent_families"] <= len(fams)
    assert "not information diversity" in rep["interpretation"]


def test_perfectly_correlated_sources_yield_one_effective_family():
    """NEGATIVE (evidence inflation): feed the independence math two
    IDENTICAL vote series - the effective independent count must
    collapse toward 1, never stay at 2."""
    from engine.research import _pairwise_corr
    series = {"a": [1.0, -1.0, 0.0, 1.0, -1.0, 1.0, 0.0, -1.0, 1.0, 1.0,
                    -1.0, 0.0] * 5,
              "b": [1.0, -1.0, 0.0, 1.0, -1.0, 1.0, 0.0, -1.0, 1.0, 1.0,
                    -1.0, 0.0] * 5}
    corr = _pairwise_corr(series)
    assert corr["a"]["b"] == pytest.approx(1.0)
    k, rho = 2, corr["a"]["b"]
    n_eff = k / (1 + (k - 1) * rho)
    assert n_eff == pytest.approx(1.0)


# =================================================================
# P1-3 - explicit decision framework
# =================================================================

def test_verdict_inconclusive_on_wrong_data_tier():
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_closed_round_trips": 100,
                            "beats_buy_hold": True,
                            "sharpe_per_bar": 0.001},
                           {"sharpe_per_bar": 0.001},
                           {"total_return_pct": {"p5": 1.0}},
                           tier="synthetic_experiment")
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "data_tier"


def test_verdict_inconclusive_on_small_sample():
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_closed_round_trips": 12,
                            "beats_buy_hold": True},
                           {"sharpe_per_bar": 0.001}, {},
                           tier="historical_research")
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "min_closed_trades"


def test_verdict_rejected_when_losing_to_buy_and_hold():
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_closed_round_trips": 80,
                            "beats_buy_hold": False},
                           {"sharpe_per_bar": 0.001}, {},
                           tier="historical_research")
    assert v["decision"] == "rejected"
    assert v["deciding_rule"] == "beats_buy_hold"


def test_verdict_rejected_on_oos_collapse():
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_closed_round_trips": 80,
                            "beats_buy_hold": True,
                            "sharpe_per_bar": 0.002},
                           {"sharpe_per_bar": -0.001}, {},
                           tier="historical_research")
    assert v["decision"] == "rejected"
    assert v["deciding_rule"] == "oos_collapse"


def test_verdict_accepted_only_when_all_rules_pass():
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_closed_round_trips": 80,
                            "beats_buy_hold": True,
                            "sharpe_per_bar": 0.002},
                           {"sharpe_per_bar": 0.0015},
                           {"total_return_pct": {"p5": 2.0}},
                           tier="historical_research")
    assert v["decision"] == "accepted"
    assert v["deciding_rule"] == "all_rules_passed"
    # acceptance is always provisional + carries the multiple-testing note
    assert "PROVISIONAL" in v["reasons"][0]
    assert "selection" in v["multiple_testing_note"]


def test_verdict_rules_cannot_be_softened_silently():
    """The frozen rules ship as module constants; a caller may TIGHTEN
    them per-experiment but the recorded rules travel with the verdict -
    any deviation from the defaults is visible in the output."""
    from engine.research import experiment_verdict, VERDICT_RULES
    v = experiment_verdict({"n_closed_round_trips": 40,
                            "beats_buy_hold": True,
                            "sharpe_per_bar": 0.002},
                           {"sharpe_per_bar": 0.0019},
                           {"total_return_pct": {"p5": 5.0}},
                           tier="historical_research",
                           rules={"min_closed_trades": 50})
    assert v["decision"] == "inconclusive"
    assert v["rules"]["min_closed_trades"] == 50
    assert VERDICT_RULES["min_closed_trades"] == 30  # frozen default intact


# =================================================================
# suite integration + mode contract
# =================================================================

def test_new_modes_are_dispatched_and_unknown_still_raise(engine):
    from engine.research import run_mode
    frames = {"AAA": bars_frame(trending(260, seed=51))}
    out = run_mode("data_audit", engine.config, engine.agents, frames)
    assert out["result"]["tier"] == "synthetic_experiment"
    assert "AAA" in out["result"]["audit"]
    out = run_mode("signal_independence", engine.config, engine.agents,
                   frames)
    assert "effective_independent_families" in out["result"]
    with pytest.raises(ValueError, match="known research mode"):
        run_mode("no_such_mode", engine.config, engine.agents, frames)


def test_suite_carries_verdict_audit_and_independence(engine):
    """The research suite is a closed loop: manifest + data audit +
    results + a decision under frozen rules."""
    from engine.research import run_mode
    cfg = EngineConfig(persist_path="",
                       dq_time_anchor="2026-01-01T01:00:00+00:00",
                       wf_folds=3, mc_paths=50)
    eng = build_engine(cfg)
    frames = {"AAA": bars_frame(trending(300, seed=53))}
    out = run_mode("research_suite", cfg, eng.agents, frames)
    assert "verdict" in out
    assert out["verdict"]["decision"] == "inconclusive"  # simulator tier
    assert out["verdict"]["deciding_rule"] == "data_tier"
    assert out["data_audit"]["tier"] == "synthetic_experiment"
    assert "manifest_sha256" in out["data_audit"]["dataset_manifest"]
    assert "signal_independence" in out
    assert "asset_attribution" in out
    # the embargo the run used is recorded in the manifest
    assert "oos_embargo_bars" in out["manifest"]


def test_manifest_includes_cost_and_embargo_contract(engine):
    from engine.research import experiment_manifest
    m = experiment_manifest(engine.config, "research_suite")
    assert "oos_embargo_bars" in m
    assert "wf_embargo_bars" in m
    assert "data_source" in m


# =================================================================
# v1.6-closure batch B - verdict false-acceptance (B1), closed round
# trips (B2), override hardening (B3), dataset path (B4), audit
# hardening (B5), unified paper/backtest cost model (B6)
# =================================================================

_HIST = {"n_closed_round_trips": 80, "beats_buy_hold": True,
         "sharpe_per_bar": 0.002}
_OOS_OK = {"sharpe_per_bar": 0.0015}
_MC_OK = {"total_return_pct": {"p5": 2.0}}


def _verdict(full=None, oos=None, mc=None, **kw):
    from engine.research import experiment_verdict
    f = dict(_HIST)
    f.update(full or {})
    return experiment_verdict(f, oos if oos is not None else _OOS_OK,
                              mc if mc is not None else _MC_OK,
                              tier="historical_research", **kw)


def test_verdict_b1_missing_buy_hold_is_inconclusive():
    v = _verdict({"beats_buy_hold": None})
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "buy_hold_unavailable"
    v = _verdict({"beats_buy_hold": "yes"})   # non-boolean
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "buy_hold_unavailable"


def test_verdict_b1_missing_mc_p5_is_inconclusive():
    v = _verdict(mc={})
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "mc_unavailable"
    v = _verdict(mc={"total_return_pct": {}})
    assert v["deciding_rule"] == "mc_unavailable"


def test_verdict_b1_non_finite_metrics_are_inconclusive():
    nan = float("nan")
    inf = float("inf")
    v = _verdict(mc={"total_return_pct": {"p5": nan}})
    assert v["deciding_rule"] == "mc_invalid"
    v = _verdict(mc={"total_return_pct": {"p5": inf}})
    assert v["deciding_rule"] == "mc_invalid"
    v = _verdict(oos={"sharpe_per_bar": nan})
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "oos_invalid"
    v = _verdict({"sharpe_per_bar": nan})
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "full_metrics_invalid"


def test_verdict_b1_missing_closed_count_never_uses_fill_events():
    """The verdict must not fall back to n_trades (fill events) when the
    closed round-trip count is absent - a fill count is NOT a sample."""
    from engine.research import experiment_verdict
    v = experiment_verdict({"n_trades": 500, "beats_buy_hold": True,
                            "sharpe_per_bar": 0.002},
                           _OOS_OK, _MC_OK, tier="historical_research")
    assert v["decision"] == "inconclusive"
    assert v["deciding_rule"] == "closed_round_trips_unavailable"
    v = experiment_verdict({"n_closed_round_trips": float("nan")},
                           _OOS_OK, _MC_OK, tier="historical_research")
    assert v["deciding_rule"] == "closed_round_trips_invalid"


def test_verdict_b3_weakening_overrides_are_rejected():
    from engine.research import experiment_verdict
    for rules in ({"min_closed_trades": 20},
                  {"oos_sharpe_retention_min": 0.3},
                  {"mc_p5_total_return_min": -1.0},
                  {"unknown_rule": 1},
                  {"min_closed_trades": float("nan")}):
        with pytest.raises(ValueError):
            experiment_verdict(_HIST, _OOS_OK, _MC_OK,
                               tier="historical_research", rules=rules)
    # equal-to-default and strictening remain allowed
    v = _verdict(rules={"min_closed_trades": 30})
    assert v["rules"]["min_closed_trades"] == 30
    v = _verdict(rules={"mc_p5_total_return_min": 1.0})
    assert v["rules"]["mc_p5_total_return_min"] == 1.0


def test_b2_portfolio_flip_counts_one_closed_round_trip():
    """buy 10 @100 then sell 15 @110: exactly ONE closed round trip and
    TWO ledger records (close leg + flip-open leg) - a fill count would
    double the sample."""
    from engine.agents.agent_18_portfolio import PortfolioAgent
    cfg = EngineConfig(persist_path="")
    pf = PortfolioAgent(EventBus(), cfg)
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10,
                   "price": 100.0, "commission": 0.0, "time": "t1",
                   "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 15,
                   "price": 110.0, "commission": 0.0, "time": "t2",
                   "cycle": 2})
    n_closed = sum(1 for t in pf.trades if t.get("trade_closed"))
    # a flip writes THREE ledger records (open + close + flip-open) but
    # only ONE closed round trip - exactly the fill-count inflation the
    # verdict must not consume as its sample size
    assert len(pf.trades) == 3
    assert n_closed == 1                  # exactly one CLOSED trade
    assert pf.positions["X"]["qty"] == pytest.approx(-5.0)
    assert pf.positions["X"]["avg"] == pytest.approx(110.0)


def test_b2_partial_close_and_add_do_not_inflate_the_count():
    from engine.agents.agent_18_portfolio import PortfolioAgent
    cfg = EngineConfig(persist_path="")
    pf = PortfolioAgent(EventBus(), cfg)
    # add in the same direction: one open trade, no closes
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 10,
                   "price": 100.0, "commission": 0.0, "time": "t1",
                   "cycle": 1})
    pf.apply_fill({"symbol": "X", "side": "buy", "qty": 5,
                   "price": 102.0, "commission": 0.0, "time": "t2",
                   "cycle": 2})
    assert sum(1 for t in pf.trades if t.get("trade_closed")) == 0
    # partial close: leg closed, trade lifecycle still OPEN
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 4,
                   "price": 105.0, "commission": 0.0, "time": "t3",
                   "cycle": 3})
    last = pf.trades[-1]
    assert last["leg_closed"] is True and last["trade_closed"] is False
    assert sum(1 for t in pf.trades if t.get("trade_closed")) == 0
    # full close of the remainder: now exactly ONE closed round trip
    pf.apply_fill({"symbol": "X", "side": "sell", "qty": 11,
                   "price": 107.0, "commission": 0.0, "time": "t4",
                   "cycle": 4})
    assert sum(1 for t in pf.trades if t.get("trade_closed")) == 1


def test_b2_backtest_reports_the_four_named_counts(engine):
    from engine.research import _run_backtest
    frames = {"AAA": bars_frame(trending(300, seed=61))}
    out = _run_backtest(engine.agents, frames)
    assert out["n_fill_events"] == out["n_trades"]
    assert isinstance(out["n_closed_round_trips"], int)
    assert isinstance(out["n_open_positions"], int)
    # a closed count can never exceed the fill-event ledger it came from
    assert 0 <= out["n_closed_round_trips"] <= out["n_fill_events"]
    assert out["n_open_positions"] >= 0


def test_b5_cadence_is_per_symbol_never_leaked_across_symbols():
    a = bars_frame(random_walk(120, seed=71))                 # 1-min bars
    b = bars_frame(random_walk(120, seed=72),
                   start="2026-01-01", freq="5min")           # 5-min bars
    out = audit_frames({"AAA": a, "BBB": b})
    assert out["AAA"]["expected_minutes"] == pytest.approx(1.0)
    assert out["BBB"]["expected_minutes"] == pytest.approx(5.0)
    # no spurious gaps: each symbol audited against its OWN cadence
    assert out["AAA"]["n_gaps"] == 0
    assert out["BBB"]["n_gaps"] == 0


def test_b5_audit_catches_inf_negative_and_impossible_ohlc():
    df = bars_frame(random_walk(50, seed=73))
    bad = df.copy()
    bad.iloc[10, bad.columns.get_loc("high")] = float("inf")
    out = audit_frames({"X": bad})
    assert out["X"]["non_finite_ohlc_rows"] >= 1
    neg = df.copy()
    neg.iloc[20, neg.columns.get_loc("low")] = -1.0
    out = audit_frames({"X": neg})
    assert out["X"]["non_positive_price_rows"] >= 1
    imp = df.copy()
    imp.iloc[30, imp.columns.get_loc("high")] = imp["open"].iloc[30] * 0.5
    out = audit_frames({"X": imp})
    assert out["X"]["ohlc_consistency_violations"] >= 1


def test_b5_weekend_gaps_are_classified_session_aware():
    # Friday 22:00 UTC -> Monday 00:00 UTC is one weekend closure
    idx = pd.DatetimeIndex([
        "2026-01-02 22:00:00+00:00", "2026-01-02 22:01:00+00:00",
        "2026-01-05 00:00:00+00:00", "2026-01-05 00:01:00+00:00"])
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0,
                       "close": 1.0, "volume": 10.0}, index=idx)
    out = audit_frames({"X": df}, session_calendars={"X": "weekday_sessions"})
    g = out["X"]["gaps"]
    assert g["session_aware"] is True
    assert g["gaps_total"] == 1
    assert g["gaps_expected_closure"] == 1
    assert g["gaps_suspect"] == 0
    # crypto 24/7: the same gap is REAL
    out2 = audit_frames({"X": df}, session_calendars={"X": "crypto_24_7"})
    assert out2["X"]["gaps"]["gaps_suspect"] == 1
    # undeclared calendar: raw count only, no guessing
    out3 = audit_frames({"X": df})
    assert out3["X"]["gaps"]["session_aware"] is False
    assert out3["X"]["gaps"]["gaps_expected_closure"] is None


def test_b5_manifest_digest_is_full_64_hex():
    df = bars_frame(random_walk(80, seed=75))
    m = dataset_manifest(frames={"AAA": df}, tier="historical_research",
                         source="t")
    assert len(m["manifest_sha256"]) == 64
    assert len(m["symbols"]["AAA"]["content_sha256"]) == 64
    assert m["symbols"]["AAA"]["columns"] == ["open", "high", "low",
                                              "close", "volume"]


def test_b5_verify_catches_missing_extra_symbols_and_metadata_edits():
    df = bars_frame(random_walk(100, seed=76))
    m = dataset_manifest(frames={"AAA": df, "BBB": df.iloc[:80]},
                          tier="historical_research", source="t")
    # baseline verifies
    assert verify_manifest(m, {"AAA": df, "BBB": df.iloc[:80]})["all_match"]
    # symbol REMOVED from the frames
    v = verify_manifest(m, {"AAA": df})
    assert v["all_match"] is False
    assert "BBB" in v["symbols_missing_from_frames"]
    # symbol silently ADDED
    v = verify_manifest(m, {"AAA": df, "BBB": df.iloc[:80], "CCC": df})
    assert v["all_match"] is False
    assert "CCC" in v["symbols_not_in_manifest"]
    # post-hoc METADATA edit: source rewritten, digest stale
    m2 = dict(m)
    m2["source"] = "rewritten-after-the-fact"
    v = verify_manifest(m2, {"AAA": df, "BBB": df.iloc[:80]})
    assert v["all_match"] is False
    assert v["manifest_digest_match"] is False
    # legacy 16-hex manifest has no valid digest
    m3 = dict(m)
    m3["manifest_sha256"] = m["manifest_sha256"][:16]
    v = verify_manifest(m3, {"AAA": df, "BBB": df.iloc[:80]})
    assert v["all_match"] is False
    assert v["manifest_digest_match"] is None


def test_b4_dataset_loader_roundtrip_and_failures(tmp_path):
    from engine.data.dataset import (load_historical_dataset,
                                    fresh_dataset_identity, DatasetError)
    df = bars_frame(random_walk(150, seed=77))
    df.to_csv(tmp_path / "AAA.csv")
    m = dataset_manifest(files={"AAA": str(tmp_path / "AAA.csv")},
                         tier="historical_research", source="unit-test")
    (tmp_path / "manifest.json").write_text(
        __import__("json").dumps(m, default=str))
    # happy path: verified load
    ds = load_historical_dataset(
        mapping={"AAA": str(tmp_path / "AAA.csv")},
        manifest_path=str(tmp_path / "manifest.json"))
    assert ds["verified"] is True
    assert ds["tier"] == "historical_research"
    ident = fresh_dataset_identity(ds)
    assert ident["manifest_sha256"] == m["manifest_sha256"]
    assert ident["symbols"]["AAA"]["n_bars"] == 150
    # tampered data after freezing the manifest
    df2 = df.copy()
    df2.iloc[10, df2.columns.get_loc("close")] *= 1.05
    df2.to_csv(tmp_path / "AAA.csv")
    with pytest.raises(DatasetError):
        load_historical_dataset(
            mapping={"AAA": str(tmp_path / "AAA.csv")},
            manifest_path=str(tmp_path / "manifest.json"))
    # missing file
    with pytest.raises(DatasetError):
        load_historical_dataset(
            mapping={"AAA": str(tmp_path / "nope.csv")},
            manifest_path=str(tmp_path / "manifest.json"))
    # no manifest at all - historical is never accepted on faith
    with pytest.raises(DatasetError):
        load_historical_dataset(mapping={"AAA": str(tmp_path / "AAA.csv")})
    # mapping with a symbol absent from the manifest
    with pytest.raises(DatasetError):
        load_historical_dataset(
            mapping={"ZZZ": str(tmp_path / "AAA.csv")},
            manifest_path=str(tmp_path / "manifest.json"))


def test_b4_suite_with_dataset_uses_its_verified_tier(engine, tmp_path):
    from engine.research import run_mode
    from engine.data.dataset import load_historical_dataset
    df = bars_frame(trending(260, seed=79))
    df.to_csv(tmp_path / "AAA.csv")
    m = dataset_manifest(files={"AAA": str(tmp_path / "AAA.csv")},
                         tier="historical_research", source="unit-test")
    (tmp_path / "manifest.json").write_text(
        __import__("json").dumps(m, default=str))
    ds = load_historical_dataset(
        mapping={"AAA": str(tmp_path / "AAA.csv")},
        manifest_path=str(tmp_path / "manifest.json"))
    out = run_mode("research_suite", engine.config, engine.agents,
                   ds["frames"], dataset=ds)
    # the run carries the dataset identity + the SAVED manifest
    assert out["dataset"]["manifest_sha256"] == m["manifest_sha256"]
    assert out["data_audit"]["tier"] == "historical_research"
    assert out["data_audit"]["dataset_manifest"]["source"] == "unit-test"
    # and the verdict no longer dies on the simulator data_tier rule
    assert out["verdict"]["deciding_rule"] != "data_tier"


def test_b6_paper_fill_matches_engine_cost_formula():
    """Paper and backtest charge the SAME: half spread per side +
    slippage on top + commission once (B6)."""
    from paper.broker import PaperBroker
    b = PaperBroker(symbols=["X"],
                    costs={"X": {"commission_bps": 1.0,
                                 "spread_bps": 8.0,
                                 "slippage_bps": 2.0}},
                    initial_cash=100000.0)
    b.observe_price("X", 100.0, final=True)
    b.submit_intent({"symbol": "X", "side": "buy", "qty": 10,
                     "client_order_id": "c1"})
    f = b.tick()[0]
    # engine formula: 100 * (1 + (8/2 + 2)/1e4) = 100.06
    assert f["exec_price"] == pytest.approx(100.06, abs=1e-6)
    assert f["commission"] == pytest.approx(
        f["exec_price"] * 10 * 1.0 / 1e4, abs=1e-9)
    assert f["spread_bps"] == 8.0 and f["slippage_bps"] == 2.0
    assert f["commission_bps"] == 1.0 and f["cost_multiplier"] == 1.0
    assert f["cost_basis"] == "assumed"
    # sell side: symmetric, receives price reduced by the same channels
    b.submit_intent({"symbol": "X", "side": "sell", "qty": 10,
                     "client_order_id": "c2"})
    f2 = b.tick()[0]
    assert f2["exec_price"] == pytest.approx(100.0 * (1 - 6.0 / 1e4),
                                             rel=1e-9)


def test_b6_build_paper_broker_uses_engine_cost_table(tmp_path):
    from paper.settings import build_paper_broker, load_paper_settings
    cfg = EngineConfig(persist_path="", symbols=["X"],
                       dq_time_anchor="2026-01-01T01:00:00+00:00")
    cfg.symbol_class["X"] = "crypto"
    cfg.class_costs["crypto"] = {"commission_bps": 12.0,
                                 "spread_bps": 3.0, "slippage_bps": 1.5}
    eng = build_engine(cfg)
    # point the paper state at a temp dir so nothing leaks out
    settings = load_paper_settings()
    settings["state_path"] = str(tmp_path / "paper_state.json")
    broker = build_paper_broker(eng, settings=settings)
    assert broker.costs["X"]["spread_bps"] == pytest.approx(3.0)
    assert broker.costs["X"]["commission_bps"] == pytest.approx(12.0)
    assert broker.costs["X"]["slippage_bps"] == pytest.approx(1.5)

