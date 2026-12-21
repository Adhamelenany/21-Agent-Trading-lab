"use client";

import { useEffect, useRef, useState } from "react";
import { startBacktest, backtestStatus } from "../lib/api";

/**
 * Backtest panel: starts the engine backtest as a background job, polls
 * its status and shows the strategy-vs-buy-and-hold metrics per symbol.
 * Before v1.2 the API exposed a backtest but the dashboard had no way to
 * reach it - the headline feature was invisible.
 */
export default function BacktestPanel() {
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);
  const timer = useRef(null);

  const poll = async () => {
    try {
      const st = await backtestStatus();
      setRunning(st.running);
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

  useEffect(() => () => { if (timer.current) clearInterval(timer.current); }, []);

  async function onRun() {
    setError(null);
    try {
      await startBacktest();
      setRunning(true);
      if (!timer.current) timer.current = setInterval(poll, 2000);
      poll();
    } catch (e) {
      setError(String(e.message || e));
    }
  }

  const metrics = (bt) => bt?.backtest?.strategy || {};
  const bh = (bt) => bt?.backtest?.buy_hold || {};
  const symbols = result ? Object.keys(result) : [];

  return (
    <div className="card">
      <div className="card-head">
        <h3>Backtest (live pipeline replay vs buy &amp; hold)</h3>
        <button className="btn" disabled={running} onClick={onRun}>
          {running ? "running..." : "Run backtest"}
        </button>
      </div>
      {running && <div className="banner">Replaying the live pipeline over history - this takes a while...</div>}
      {error && <div className="banner error">{error}</div>}
      {result && !running && symbols.map((sym) => {
        const s = metrics(result[sym]);
        const b = bh(result[sym]);
        const bt = result[sym]?.backtest || {};
        const beats = bt.comparison?.beats_buy_hold;
        return (
          <div key={sym} style={{ marginBottom: 14 }}>
            <h4 style={{ marginBottom: 6 }}>
              {sym}{" "}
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
                  <tr><td>Win rate %</td><td>{s.win_rate_pct ?? "-"}</td><td>-</td></tr>
                  <tr><td>Profit factor</td><td>{s.profit_factor ?? "-"}</td><td>-</td></tr>
                  <tr><td>Trades</td><td>{bt.n_trades}</td><td>-</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        );
      })}
      {!result && !running && !error && (
        <div className="banner">No backtest yet - run one to see strategy vs buy &amp; hold.</div>
      )}
    </div>
  );
}
