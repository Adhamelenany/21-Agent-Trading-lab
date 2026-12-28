"use client";

import { useEffect, useRef, useState } from "react";
import { startBacktest, backtestStatus, researchStatus } from "../lib/api";

/**
 * Backtest panel: starts the engine backtest as a background job, polls
 * its status and shows the strategy-vs-buy-and-hold metrics.
 *
 * v1.4 (shared portfolio): the replay runs ONE shared portfolio across all
 * symbols (the old UI invented a fresh 100k per symbol, which triple-counted
 * capital), so the panel renders a single portfolio block plus the research
 * suite (walk-forward folds, Monte Carlo band, ablation, cost stress,
 * regime breakdown) served by the Research Validation Lab thread.
 */
export default function BacktestPanel() {
  const [running, setRunning] = useState(false);
  const [run, setRun] = useState(null);          // v1.6: run identity (P0-2)
  const [busyNote, setBusyNote] = useState(null);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);
  const [research, setResearch] = useState(null);
  const [researchRunning, setResearchRunning] = useState(false);
  const [researchError, setResearchError] = useState(null);
  const [validate, setValidate] = useState(true);
  const timer = useRef(null);
  const rtimer = useRef(null);

  const poll = async () => {
    try {
      const st = await backtestStatus();
      setRunning(st.running);
      setRun(st.run || null);
      setBusyNote(st.state === "busy" ? "engine busy - another run is in progress" : null);
      setError(st.error || null);
      setResult(st.result || null);
      if (!st.running && timer.current) {
        clearInterval(timer.current);
        timer.current = null;
      }
    } catch (e) {
      setError(String(e.message || e));
    }
  };

  const pollResearch = async () => {
    try {
      const st = await researchStatus();
      setResearchRunning(st.running);
      setResearchError(st.error || null);
      setResearch(st.result || null);
      if (!st.running && rtimer.current) {
        clearInterval(rtimer.current);
        rtimer.current = null;
      }
    } catch (e) {
      setResearchError(String(e.message || e));
    }
  };

  useEffect(() => () => {
    if (timer.current) clearInterval(timer.current);
    if (rtimer.current) clearInterval(rtimer.current);
  }, []);

  async function onRun() {
    setError(null);
    setBusyNote(null);
    try {
      // "replay" always runs; the validation modes map to the research suite
      // on the server side (one request can start both background threads).
      const modes = validate
        ? ["replay", "out_of_sample", "walk_forward", "monte_carlo"]
        : ["replay"];
      const started = await startBacktest(1500, modes);
      // v1.6 (P0-2): an already-running job is REFUSED server-side - the
      // old result is never silently presented as the new run's outcome
      if (started.ok === false) {
        setBusyNote(started.detail || "a backtest is already running");
        setRunning(true);
      } else {
        setRunning(true);
      }
      if (!timer.current) timer.current = setInterval(poll, 2000);
      poll();
      if (validate && started.research_started !== false) {
        setResearchRunning(true);
        if (!rtimer.current) rtimer.current = setInterval(pollResearch, 2500);
        pollResearch();
      }
    } catch (e) {
      setError(String(e.message || e));
    }
  }

  const res0 = result?.engine_result || result;   // v1.6 shape with fallback
  const bt = res0?.portfolio || res0 || {};
  const s = bt.strategy || {};
  const b = bt.buy_hold || {};
  const beats = bt.comparison?.beats_buy_hold;
  const mix = bt.signal_mix || {};
  const ident = result?.semantics_version
    ? `${result.semantics_version}, ${result.sample_bars ?? "?"} bars`
    : "";

  const wf = research?.walk_forward;
  const mc = research?.monte_carlo;
  const ablation = research?.ablation;
  const stress = research?.cost_stress;
  const regimes = research?.regime_breakdown?.per_symbol;

  return (
    <div className="card">
      <div className="card-head">
        <h3>Backtest (shared-portfolio replay vs buy &amp; hold)</h3>
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <label style={{ fontSize: 12, color: "#94a3b8" }}>
            <input type="checkbox" checked={validate}
                   onChange={(e) => setValidate(e.target.checked)} />{" "}
            validation suite
          </label>
          <button className="btn" disabled={running} onClick={onRun}>
            {running ? "running..." : "Run backtest"}
          </button>
        </div>
      </div>
      {running && <div className="banner">Replaying the live pipeline over history - this takes a while...</div>}
      {busyNote && <div className="banner warn">{busyNote}</div>}
      {error && <div className="banner error">{error}</div>}
      {researchRunning && <div className="banner">Research Validation Lab running (walk-forward, Monte Carlo, ablation, cost stress)...</div>}
      {researchError && <div className="banner error">{researchError}</div>}

      {result && !running && (
        <>
          <div className="banner">
            Result of run <b>{run?.run_id || "-"}</b> started {run?.started_at || "-"} ({ident || "semantics unknown"}) -
            sample: {bt.symbols?.length ?? 0} symbols over {bt.bars} bars
            (warmup {bt.warmup}) - {bt.n_trades} fills ({bt.n_round_trips ?? "-"} round trips),
            {bt.forced_liquidations ? ` ${bt.forced_liquidations} forced liquidation(s) at backtest end -` : ""}
            signals: {mix.long ?? 0} long / {mix.short ?? 0} short / {mix.neutral ?? 0} neutral
          </div>
          <h4 style={{ margin: "10px 0 6px" }}>
            Portfolio{" "}
            <span className={"chip " + (beats ? "pos" : "neg")}>
              {beats ? "beats buy & hold" : "loses to buy & hold (after costs)"}
            </span>
          </h4>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Metric</th><th>Strategy</th><th>Buy &amp; Hold</th></tr>
              </thead>
              <tbody>
                <tr><td>Total return %</td><td>{s.total_return_pct}</td><td>{b.total_return_pct}</td></tr>
                <tr><td>Sharpe</td><td>{s.sharpe}</td><td>{b.sharpe}</td></tr>
                <tr><td>Sortino</td><td>{s.sortino}</td><td>{b.sortino}</td></tr>
                <tr><td>Max DD %</td><td>{s.max_drawdown_pct}</td><td>{b.max_drawdown_pct}</td></tr>
                <tr><td>Volatility % (annualized)</td><td>{s.volatility_pct}</td><td>{b.volatility_pct}</td></tr>
                <tr><td>Win rate % (completed, net of costs)</td><td>{s.win_rate_pct ?? "-"}</td><td>-</td></tr>
                <tr><td>Profit factor</td><td>{s.profit_factor ?? "-"}</td><td>-</td></tr>
                <tr><td>Final equity</td><td>{bt.comparison?.strategy_final_equity}</td><td>{bt.comparison?.buy_hold_final_equity}</td></tr>
              </tbody>
            </table>
          </div>
        </>
      )}

      {wf && !wf.error && (
        <>
          <h4 style={{ margin: "14px 0 6px" }}>Walk-forward ({wf.n_folds} folds)</h4>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Fold</th><th>Bars</th><th>Return %</th><th>Sharpe</th><th>Max DD %</th><th>Trades</th></tr>
              </thead>
              <tbody>
                {wf.folds?.map((f) => (
                  <tr key={f.fold}>
                    <td>{f.fold}</td><td>{f.bars}</td>
                    <td>{f.metrics?.total_return_pct}</td>
                    <td>{f.metrics?.sharpe}</td>
                    <td>{f.metrics?.max_drawdown_pct}</td>
                    <td>{f.n_trades}</td>
                  </tr>
                ))}
                <tr>
                  <td colSpan={5}>Aggregate out-of-sample ({wf.annualized_on})</td>
                  <td>{wf.out_of_sample?.total_return_pct ?? wf.out_of_sample?.note}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </>
      )}

      {mc && !mc.error && (
        <>
          <h4 style={{ margin: "14px 0 6px" }}>
            Monte Carlo (block bootstrap, {mc.n_paths} paths, block {mc.block})
          </h4>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Quantile</th><th>Total return %</th><th>Max DD %</th></tr>
              </thead>
              <tbody>
                <tr><td>p5</td><td>{mc.total_return_pct?.p5}</td><td>{mc.max_drawdown_pct?.p5}</td></tr>
                <tr><td>p50</td><td>{mc.total_return_pct?.p50}</td><td>{mc.max_drawdown_pct?.p50}</td></tr>
                <tr><td>p95</td><td>{mc.total_return_pct?.p95}</td><td>{mc.max_drawdown_pct?.p95}</td></tr>
              </tbody>
            </table>
          </div>
        </>
      )}

      {Array.isArray(ablation) && ablation.length > 0 && (
        <>
          <h4 style={{ margin: "14px 0 6px" }}>Ablation (cumulative family build-up, net of costs)</h4>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Stage</th><th>Families</th><th>Return %</th><th>Sharpe</th><th>PF</th><th>Trades</th></tr>
              </thead>
              <tbody>
                {ablation.map((r, i) => (
                  <tr key={i}>
                    <td>{r.stage}</td><td>{r.families}</td>
                    <td>{r.total_return_pct}</td><td>{r.sharpe}</td>
                    <td>{r.profit_factor}</td><td>{r.n_trades}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      {stress && !stress.error && Array.isArray(stress.stages) && (
        <>
          <h4 style={{ margin: "14px 0 6px" }}>
            Cost stress {stress.sharpe_degrades_with_costs ? "- Sharpe degrades with costs" : "- Sharpe holds at 2x costs"}
          </h4>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Cost multiplier</th><th>Return %</th><th>Sharpe</th><th>Max DD %</th><th>Trades</th></tr>
              </thead>
              <tbody>
                {stress.stages.map((r, i) => (
                  <tr key={i}>
                    <td>{r.cost_multiplier}x</td>
                    <td>{r.total_return_pct}</td><td>{r.sharpe}</td>
                    <td>{r.max_drawdown_pct}</td><td>{r.n_trades}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      {regimes && Object.keys(regimes).length > 0 && (
        <>
          <h4 style={{ margin: "14px 0 6px" }}>Regime breakdown (per symbol)</h4>
          {Object.entries(regimes).map(([sym, rows]) => (
            <div key={sym} style={{ marginBottom: 10 }}>
              <strong style={{ fontSize: 13 }}>{sym}</strong>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr><th>Regime</th><th>Bars</th><th>Cum. return %</th><th>Mean bps/bar</th><th>Hit ratio %</th></tr>
                  </thead>
                  <tbody>
                    {Object.entries(rows).map(([label, r]) => (
                      <tr key={label}>
                        <td>{label}</td><td>{r.n_bars}</td>
                        <td>{r.cumulative_return_pct}</td>
                        <td>{r.mean_return_bps}</td>
                        <td>{r.hit_ratio_pct}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ))}
        </>
      )}

      {!result && !running && !error && (
        <div className="banner">No backtest yet - run one to see strategy vs buy &amp; hold.</div>
      )}
    </div>
  );
}
