# ---------------------------------------------------------------- execution / persistence (part 2)

def test_execution_queues_then_fills_at_next_open():
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    order = {"symbol": "X", "side": "buy", "qty": 10.0, "ref_price": 100.0}
    ctx1 = {"symbol": "X", "bars": bars_frame([100.0]),
            "agents": {"portfolio": pf}, "order_result": {"order": order},
            "time": "t1"}
    out1 = ex.process(ctx1)
    assert out1.get("queued") is True and out1.get("filled") is False
    assert pf.cash == config.initial_capital          # nothing filled yet
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 102.0]),
            "agents": {"portfolio": pf}, "order_result": {}, "time": "t2"}
    out2 = ex.process(ctx2)
    assert out2.get("filled") is True
    assert out2["fill_price"] == pytest.approx(102.0 + 102.0 * config.slippage_bps / 10000.0)
    assert out2["fill_bar"] == "next_open"
    assert pf.cash < config.initial_capital


def test_execution_refuses_same_bar_fill():
    """v1.3: an order queued on candle N must NOT fill at candle N's own
    open - the old engine ran ~40 cycles per candle and could fill at a
    price that existed BEFORE the signal. Execution now compares the
    order's signal timestamp with the current bar timestamp and waits."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ts = "2026-01-01 00:01:00+00:00"
    ctx = {"symbol": "X", "bars": bars_frame([100.0, 101.0]),
           "agents": {"portfolio": pf}, "time": "t", "bar_ts": ts}
    ex.pending["X"] = {"kind": "target", "symbol": "X", "side": "buy",
                       "qty": 10.0, "ref_price": 100.0, "signal_ts": ts}
    out = ex.process(ctx)
    assert out["filled"] is False
    assert "NEW candle" in out["reason"]
    assert "X" in ex.pending                        # still queued
    assert pf.cash == config.initial_capital        # nothing filled
    # a genuinely NEW bar fills normally
    ctx2 = {"symbol": "X", "bars": bars_frame([100.0, 101.0, 102.0]),
            "agents": {"portfolio": pf}, "time": "t2",
            "bar_ts": "2026-01-01 00:02:00+00:00"}
    out2 = ex.process(ctx2)
    assert out2["filled"] is True
    assert pf.cash < config.initial_capital


def test_stop_order_fills_with_extra_slippage():
    """v1.3: a triggered stop is a market order - it pays the spread
    (stop_slippage_mult x normal slippage)."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell",
                       "qty": 10.0, "stop": True, "stop_gap": False}
    pf.positions["X"] = {"qty": 10.0, "avg": 100.0}
    pf.last_price["X"] = 100.0
    ctx = {"symbol": "X", "bars": bars_frame([100.0, 95.0]),
           "agents": {"portfolio": pf}, "time": "t"}
    out = ex.process(ctx)
    assert out["filled"] is True and out["stop_order"] is True
    expected_slip = config.slippage_bps * config.stop_slippage_mult
    assert out["fill_price"] == pytest.approx(95.0 - 95.0 * expected_slip / 10000.0)


# ------------------------------------------------------------ persistence

def test_state_persists_and_reloads(tmp_path):
    config = EngineConfig(persist_path=str(tmp_path / "state.json"))
    engine = build_engine(config)
    for _ in range(5):
        engine.run_cycle()
    engine.save_state()
    pf_before = engine.agents["portfolio"]
    engine2 = build_engine(config)
    assert engine2.cycle == engine.cycle
    pf2 = engine2.agents["portfolio"]
    assert pf2.cash == pytest.approx(pf_before.cash)
    assert set(pf2.positions) == set(pf_before.positions)


def test_one_equity_point_per_cycle():
    """v1.3: the portfolio records ONE equity point per cycle even though
    process() runs once per symbol. The old code recorded 3 points with
    identical timestamps per cycle and compute_metrics treated them as
    evenly spaced returns - corrupting Sharpe/volatility."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    df = bars_frame([100.0, 101.0])
    for cycle in (1, 2):
        for sym in ("A", "B", "C"):
            pf.process({"symbol": sym, "bars": df, "cycle": cycle,
                        "time": f"t{cycle}"})
    assert [p.get("cycle") for p in pf.equity_curve] == [1, 2]


# --------------------------------------------------------- data quality

def test_data_quality_flags_structural_violations():
    """v1.3: impossible OHLC bars, non-positive prices and bad volume are
    detected (and the impossible/non-positive rows dropped) - the old gate
    only dropped NaN closes and let analysts vote on broken data."""
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.date_range("2026-01-01", periods=4, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": [10.0, 10.0, 10.0, 10.0],
        "high": [11.0, 9.0, 11.0, 11.0],     # row 1: high < open/close
        "low": [9.0, 8.0, 12.0, -2.0],       # row 2: low > close (row 3 has a bad price instead)
        "close": [10.5, 10.5, 10.5, -1.0],   # row 3: non-positive
        "volume": [100.0, 100.0, -5.0, 100.0]},
        index=idx)
    ctx = {"bars": df}
    out = dq.process(ctx)
    assert out["issues"]["ohlc_violations"] == 2
    assert out["issues"]["bad_prices"] == 1
    assert out["issues"]["bad_volume"] == 1
    assert ctx["bars"].shape[0] == 1          # only the clean first row survives
    assert ctx["data_quality"]["ok"] is False


def test_data_quality_flags_duplicates_and_staleness():
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.to_datetime(["2026-01-01 00:00", "2026-01-01 00:01",
                          "2026-01-01 00:01", "2026-01-01 00:03"], utc=True)
    df = pd.DataFrame({"open": [1.0] * 4, "high": [1.1] * 4,
                       "low": [0.9] * 4, "close": [1.0] * 4,
                       "volume": [100.0] * 4}, index=idx)
    out = dq.process({"bars": df})
    assert out["issues"]["duplicate_ts"] == 1      # deduplicated, keep last
    assert out["rows_out"] == 3


def test_data_quality_reports_gaps_without_dropping():
    """Sessions genuinely gap; gaps are REPORTED, never silently dropped."""
    bus, config = make_bus_config()
    dq = DataQualityAgent(bus, config)
    idx = pd.to_datetime(["2026-01-01 00:00", "2026-01-01 00:01",
                          "2026-01-01 00:10", "2026-01-01 00:11"], utc=True)
    df = pd.DataFrame({"open": [1.0] * 4, "high": [1.1] * 4,
                       "low": [0.9] * 4, "close": [1.0] * 4,
                       "volume": [100.0] * 4}, index=idx)
    out = dq.process({"bars": df})
    assert out["issues"]["time_gaps"] == 1
    assert out["rows_out"] == 4


# ------------------------------------------- v1.3 shared-portfolio backtest

@pytest.fixture(scope="module")
def engine():
    eng = build_engine(EngineConfig(persist_path=""))
    yield eng


def test_portfolio_backtest_uses_one_shared_capital(engine):
    """v1.3: all symbols run on ONE portfolio (shared cash, one risk
    manager, one execution queue) on their common timeline - the old code
    gave every symbol its own fresh 100k account, which tested three
    separate strategies, not a portfolio."""
    frames = {"AAA": bars_frame(random_walk(230, seed=5)),
              "BBB": bars_frame(random_walk(230, seed=9))}
    out = engine.agents["backtest"].process(
        {"mode": "backtest", "symbols": frames, "agents": engine.agents})
    assert out["shared_portfolio"] is True
    assert out["symbols"] == ["AAA", "BBB"]
    assert set(out["per_symbol_signals"]) == {"AAA", "BBB"}
    steps = out["bars"] - out["warmup"]
    assert len(out["equity_full"]) == steps   # ONE point per timestamp
    assert "forced_liquidations" in out


# ------------------------------------------- adversarial random-walk test

def test_random_walk_does_not_print_money(engine):
    """Falsification test: on a pure random walk the live pipeline must not
    produce a strongly positive equity curve. Seeds are fixed, so this is
    deterministic; bounds are generous to stay robust to minor refactors.
    Asserts on sharpe_per_bar so the test cannot be gamed or broken by the
    annualization factor (v1.1 asserted on a Sharpe annualized wrong)."""
    prices = random_walk(400, seed=7, drift=0.0)
    dirs = run_pipeline_signals(engine, prices)
    neutral = dirs.count("neutral") / len(dirs)

    bt = engine.agents["backtest"]
    df = bars_frame(prices)
    out = bt.process({"mode": "backtest", "symbol": "RW/USD", "bars": df,
                      "agents": engine.agents})
    spb = out["strategy"]["sharpe_per_bar"]
    # Engine must NOT look like it discovered alpha in pure noise:
    assert spb < 0.05, f"per-bar sharpe {spb} on a random walk - signals shape noise"
    print(f"\n[random-walk] neutral={neutral:.0%} sharpe_per_bar={spb} "
          f"sharpe_annualized={out['strategy']['sharpe']} "
          f"mix={out['signal_mix']} trades={out['n_trades']}")


def test_trending_series_produces_more_directional_signals(engine):
    """Contrast check: the same pipeline on a strongly drifting series must
    emit MORE directional (non-neutral) signals than on the random walk -
    otherwise it cannot tell signal from noise at all."""
    trend = random_walk(400, seed=11, drift=0.0015)
    dirs = run_pipeline_signals(engine, trend)
    non_neutral = 1 - dirs.count("neutral") / len(dirs)
    rw = random_walk(400, seed=7, drift=0.0)
    dirs_rw = run_pipeline_signals(engine, rw)
    non_neutral_rw = 1 - dirs_rw.count("neutral") / len(dirs_rw)
    print(f"\n[contrast] trend non-neutral={non_neutral:.0%} "
          f"random-walk non-neutral={non_neutral_rw:.0%}")
    assert non_neutral > non_neutral_rw, (
        "pipeline emits as many directional signals on noise as on a trend")


def test_simulator_fat_tails_and_vol_clustering():
    """v1.2: the simulator is no longer Gaussian-constant-sigma. t(6) tails
    (kurtosis above 3) and GARCH clustering (autocorrelated squared
    returns) mean the anomaly filter and the high-volatility regime are
    actually reachable and testable offline. A 6000-step direct loop of
    the simulator's own innovation/GARCH functions gives a stable estimate
    (the heavy tails make 400-sample estimates swing wildly)."""
    from engine.data.simulator import MarketSimulator, GARCH_ALPHA, GARCH_BETA, GARCH_OMEGA, GARCH_VOL0
    rng = np.random.default_rng(99)
    vol = GARCH_VOL0
    shocks = np.empty(6000)
    for i in range(6000):
        shocks[i] = vol * MarketSimulator._std_t(rng)
        vol = float(np.sqrt(GARCH_OMEGA + GARCH_ALPHA * shocks[i] ** 2
                            + GARCH_BETA * vol ** 2))
    rets = shocks  # drift is negligible for these statistics
    kurt = float(((rets - rets.mean()) ** 4).mean() / (rets.var() ** 2))
    assert kurt > 4.0, f"kurtosis {kurt:.2f} - simulator looks Gaussian still"
    sq = rets ** 2
    ac = float(np.corrcoef(sq[1:], sq[:-1])[0, 1])
    assert ac > 0.10, f"squared-return autocorr {ac:.3f} - no vol clustering"
    print(f"\n[simulator] kurtosis={kurt:.2f} sq-acorr(1)={ac:.3f}")


def test_stale_orders_reconciled_at_fill():
    """v1.2: queued orders are stale by one fill (the risk manager runs
    before the same cycle's fill). Execution reconciles them against the
    CURRENT position - filling a stale close for a flipped position once
    opened an unintended doubled position on the wrong side."""
    bus, config = make_bus_config()
    pf = PortfolioAgent(bus, config)
    ex = ExecutionAgent(bus, config)
    ctx = {"symbol": "X", "bars": bars_frame([100.0]),
           "agents": {"portfolio": pf}, "time": "t"}

    # stale close for a long 50, but the position is already flat -> skipped
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is False and "flat" in out["reason"]
    assert pf.positions.get("X") is None

    # stale close vs a shrunk long 20 -> clamped to the real size
    pf.positions["X"] = {"qty": 20.0, "avg": 100.0}
    ex.pending["X"] = {"kind": "close", "symbol": "X", "side": "sell", "qty": 50.0}
    out = ex.process(ctx)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions.get("X") is None

    # target order recomputes delta against the current position:
    # target +30 vs actual +50 -> sell 20, not buy 30
    pf.positions["Y"] = {"qty": 50.0, "avg": 100.0}
    pf.last_price["Y"] = 100.0
    ex.pending["Y"] = {"kind": "target", "symbol": "Y", "side": "buy", "qty": 30.0}
    ctxY = {"symbol": "Y", "bars": bars_frame([100.0]),
            "agents": {"portfolio": pf}, "time": "t2"}
    out = ex.process(ctxY)
    assert out["filled"] is True
    assert out["side"] == "sell" and out["qty"] == pytest.approx(20.0)
    assert pf.positions["Y"]["qty"] == pytest.approx(30.0)


# ------------------------------------- v1.3 new-candle guard (engine loop)

def test_candle_guard_runs_pipeline_once_per_candle():
    """v1.3: run_cycle fetches each symbol's bars once and only runs the
    pipeline when the last bar's timestamp was never processed. The old
    loop re-analysed the SAME candle every 1.5 s (~40 duplicate cycles per
    1-minute bar), issuing duplicate orders against stale next-opens."""
    eng = build_engine(EngineConfig(persist_path=""))
    df = bars_frame([100.0] * 60)
    feed = eng.agents["data_feed"]

    def fixed(ctx):
        ctx["bars"] = df.tail(400)
        return {"agent": "data_feed", "source": "fixed"}

    feed.process = fixed
    runs0 = eng.agents["orchestrator"].runs
    eng.run_cycle()
    assert eng.agents["orchestrator"].runs == runs0 + len(eng.config.symbols)
    eng.run_cycle()   # SAME candle timestamps -> nothing re-analysed
    assert eng.agents["orchestrator"].runs == runs0 + len(eng.config.symbols)
    assert eng.cycles_skipped == 1
    assert eng.cycles_run == 1


def test_engine_marks_all_positions_to_market_before_cycle():
    """v1.3: mark_to_market re-prices every position BEFORE the pipelines
    run, so risk sizing/cap/VaR/breaker see the current bar's prices."""
    eng = build_engine(EngineConfig(persist_path=""))
    df = bars_frame([100.0] * 60)
    feed = eng.agents["data_feed"]
    feed.process = lambda ctx: (ctx.update({"bars": df.tail(400)}),
                                {"agent": "data_feed", "source": "fixed"})[1]
    pf = eng.agents["portfolio"]
    pf.positions["AAPL"] = {"qty": 10.0, "avg": 90.0}
    pf.last_price["AAPL"] = 90.0
    eng.run_cycle()
    assert pf.last_price["AAPL"] == pytest.approx(100.0)
    assert pf.peak_equity == pytest.approx(pf.equity_value())


# -------------------------------------- v1.3 research validation lab

def test_ablation_builds_system_up_family_by_family(engine):
    from engine.research import ablation
    frames = {"AAA": bars_frame(random_walk(260, seed=21))}
    results = ablation(engine.agents, frames)
    assert [r["stage"] for r in results] == [
        "baseline_trend_only", "plus_momentum_family", "plus_reversion_family",
        "plus_flow_family", "full_system"]
    # baseline has zero families -> no trades at all
    assert results[0]["n_trades"] == 0
    # the aggregator's families setting must be restored afterwards
    assert engine.agents["aggregator"].enabled_families is None


def test_walk_forward_out_of_sample_folds(engine):
    from engine.research import walk_forward
    frames = {"AAA": bars_frame(random_walk(300, seed=23))}
    res = walk_forward(engine.agents, frames, n_folds=3)
    assert res["n_folds"] == 3
    assert len(res["folds"]) == 3
    assert "out_of_sample" in res
    # folds are contiguous and non-overlapping
    assert res["folds"][0]["bars"] + res["folds"][1]["bars"] + res["folds"][2]["bars"] == 300 - 150


def test_monte_carlo_drawdown_distribution(engine):
    from engine.research import monte_carlo
    rng = np.random.default_rng(4)
    eq = list(100000.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.004, 300)))
    mc = monte_carlo(eq, n=200)
    assert mc["n_paths"] == 200
    # drawdowns are negative and the p5 (worst 5%) is worse than the median
    assert mc["max_drawdown_pct"]["p50"] < 0
    assert mc["max_drawdown_pct"]["p5"] <= mc["max_drawdown_pct"]["p50"]


def test_engine_backtest_is_isolated_from_live_state(engine):
    """v1.3: run_backtest deep-copies the agents - the replay must not
    pollute the LIVE portfolio, and must not hold the engine lock."""
    pf = engine.agents["portfolio"]
    cash_before, trades_before = pf.cash, len(pf.trades)
    out = engine.run_backtest(bars=230)
    assert pf.cash == pytest.approx(cash_before)
    assert len(pf.trades) == trades_before   # replay never touched live state
    assert out["portfolio"]["shared_portfolio"] is True
    assert engine.backtest_status()["running"] is False  # lock was never held


# -------------------------------------- v1.3 real-news sentiment agent

def test_news_lexicon_scoring_is_deterministic():
    from engine.data.newsfeed import NewsFeed
    sc = NewsFeed.score([
        {"title": "Company reports record profits, beats estimates"},
        {"title": "Shares plunge as probe into losses widens"},
        {"title": "Stocks trade flat ahead of the meeting"},
    ])
    assert sc["positive"] == 1 and sc["negative"] == 1 and sc["neutral"] == 1
    assert sc["n"] == 3
    assert -1.0 <= sc["avg"] <= 1.0


def test_sentiment_replay_mode_never_touches_network(engine):
    """v1.3: in replay/backtest the sentiment agent must NOT fetch news
    (today's headlines on historical bars = look-ahead leak) and must say
    explicitly that its output is NOT real sentiment."""
    sent = engine.agents["sentiment"]
    out = sent.process({"symbol": "TEST/USD", "bars_override": True,
                        "features": {"ret20": 0.05, "vol20": 0.01}})
    assert out["source"] == "price_fallback"
    assert "NOT real sentiment" in out["note"]


def test_sentiment_uses_real_headlines_when_available():
    from engine.agents.agent_13_sentiment import SentimentAgent
    bus, config = make_bus_config()
    sent = SentimentAgent(bus, config)
    sent.news.get_headlines = lambda sym: [
        {"title": "Profits surge to record high, company beats estimates"},
        {"title": "Revenue growth accelerates on strong demand"},
        {"title": "Analysts upgrade the stock to bullish on gains"},
        {"title": "Shares rally as earnings top forecasts again"},
    ]
    out = sent.process({"symbol": "TEST/USD",
                        "features": {"ret20": -0.05, "vol20": 0.01}})
    # the price proxy would say SHORT here; real news must win
    assert out["source"] == "news_rss"
    assert out["direction"] == "long"
    assert out["n_headlines"] == 4


def test_report_agent_uses_symbol_calendar():
    bus, config = make_bus_config()
    from engine.agents.agent_21_report import ReportAgent
    rep = ReportAgent(bus, config)
    eq = [100000.0, 100001.0, 100002.0]
    out_sym = rep.process({"equity": eq, "symbol": "BTC/USD"})
    out_pf = rep.process({"equity": eq})
    assert out_sym["metrics"]["annualized_on"].startswith("525600")
    assert out_pf["metrics"]["annualized_on"].startswith("98280")
