"""Test suite v1.4 (API-surface merge): the integration of the
v1.3-engine-hardening API/frontend surface with the v1.4 backend.

Covers:
- EngineConfig.load: unknown keys from older deployments are dropped
  loudly (never a TypeError before the first cycle);
- the validation knobs (backtest_modes, wf_folds, mc_paths, mc_block)
  load as first-class config fields;
- the aggregator consensus carries bar_ts (the dashboard anchors the
  signal arrow to that exact bar);
- POST /api/backtest: modes validation, replay stays replay-only, and
  non-replay modes map onto the Research Validation Lab thread.

Run (from repo root):  python -m pytest backend/tests/test_api_surface_merge.py -v
"""
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")))

from engine.config import EngineConfig  # noqa: E402
from engine.pipeline import build_engine  # noqa: E402


def random_walk(n=400, seed=7, drift=0.0):
    rng = np.random.default_rng(seed)
    steps = rng.normal(drift, 0.004, n)
    return 100.0 * np.cumprod(1.0 + steps)


def bars_frame(prices):
    idx = pd.date_range("2026-01-01", periods=len(prices), freq="1min", tz="UTC")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p * 1.001, "low": p * 0.999,
                         "close": p, "volume": 1000.0}, index=idx)


def make_cycle_ctx(engine, prices, i):
    df = bars_frame(prices)
    window = df.iloc[max(0, i - 399):i + 1]
    return {"agents": engine.agents, "cycle": i, "symbol": "TEST/USD",
            "time": str(df.index[i]), "bars": window,
            "bars_override": True, "bar_ts": str(df.index[i]),
            "replay": True, "votes": []}


import pytest  # noqa: E402


@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


def test_config_load_drops_unknown_keys_loudly(tmp_path):
    """A stale extra key in config/config.json (from an older deployment)
    must never crash the engine with TypeError before any cycle runs. It
    is dropped loudly: the known keys load, the unknown one is gone."""
    cfg_file = tmp_path / "config.json"
    data = {"source": "simulator", "initial_capital": 12345.0,
            "stale_key_from_old_deploy": True}
    cfg_file.write_text(json.dumps(data))
    cfg = EngineConfig.load(str(cfg_file))
    assert cfg.initial_capital == 12345.0
    assert not hasattr(cfg, "stale_key_from_old_deploy")


def test_config_load_reads_validation_knobs(tmp_path):
    """backtest_modes / wf_folds / mc_paths / mc_block are first-class
    config fields (the API and the research suite read them)."""
    cfg_file = tmp_path / "config.json"
    data = {"backtest_modes": ["replay"], "wf_folds": 3,
            "mc_paths": 150, "mc_block": 7}
    cfg_file.write_text(json.dumps(data))
    cfg = EngineConfig.load(str(cfg_file))
    assert cfg.backtest_modes == ["replay"]
    assert (cfg.wf_folds, cfg.mc_paths, cfg.mc_block) == (3, 150, 7)


def test_aggregator_consensus_carries_bar_ts(engine):
    """The consensus record the dashboard renders carries the bar timestamp
    it was computed on (None when no bar_ts is stamped, e.g. some replays)
    - the chart anchors the signal arrow to that exact bar."""
    prices = random_walk(400)
    ctx = make_cycle_ctx(engine, prices, 399)
    out = engine.agents["aggregator"].process(ctx)
    assert out["bar_ts"] == ctx["bar_ts"]


def test_backtest_api_maps_non_replay_modes_to_research(engine):
    """POST /api/backtest with validation modes: the replay starts in the
    backtest thread AND the research suite starts in its own thread; the
    backtest agent itself stays a pure replay (no duplicated validation
    logic). Unknown modes are rejected with 400."""
    from fastapi.testclient import TestClient
    from api.server import create_app
    client = TestClient(create_app(engine))

    # engine.run_cycle() has never run: snapshot/backtest work on empty
    # frames safely; we only assert the START semantics here.
    r = client.post("/api/backtest", json={"bars": 300,
                                           "modes": ["replay"]})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["modes"] == ["replay"]
    assert body["research_started"] is None  # replay only: no research run

    r = client.post("/api/backtest",
                    json={"modes": ["replay", "walk_forward", "monte_carlo"]})
    assert r.status_code == 200
    body = r.json()
    assert body["research_started"] is True  # validation suite kicked off

    r = client.post("/api/backtest", json={"modes": ["moonshots"]})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "moonshots" in detail.get("error", detail)   # structured mode contract (5.8)
