"use client";

import { useCallback, useEffect, useState } from "react";
import PriceChart from "../components/PriceChart";
import AgentsTable from "../components/AgentsTable";
import SignalsPanel from "../components/SignalsPanel";
import PortfolioPanel from "../components/PortfolioPanel";
import BacktestPanel from "../components/BacktestPanel";
import { fetchState, setSource, runCycles } from "../lib/api";

export default function Home() {
  const [state, setState] = useState(null);
  const [selected, setSelected] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    try {
      const data = await fetchState();
      setState(data);
      setError(null);
    } catch (e) {
      setError("Backend offline - start it with: cd backend && python run.py");
    }
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, 2000);
    return () => clearInterval(t);
  }, [load]);

  async function onSwitch(source) {
    setBusy(true);
    try {
      await setSource(source);
      await load();
    } catch (e) {
      setError(String(e.message || e));
    }
    setBusy(false);
  }

  async function onCycles(n) {
    setBusy(true);
    try {
      await runCycles(n);
      await load();
    } catch (e) {
      setError(String(e.message || e));
    }
    setBusy(false);
  }

  const symbols = state?.symbols || [];
  const sym = symbols[selected] || symbols[0];

  return (
    <main className="main">
      <header className="header">
        <div>
          <h1>Quantitative Engine</h1>
          <p className="sub">21-agent quantitative trading lab - cycle {state?.cycle ?? 0} - source: {state?.source ?? "-"}</p>
        </div>
        <div className="controls">
          {["simulator", "real"].map((s) => (
            <button key={s} className={"btn" + (state?.source === s ? " active" : "")}
              disabled={busy || !state} onClick={() => onSwitch(s)}>
              {s}
            </button>
          ))}
          <button className="btn" disabled={busy || !state} onClick={() => onCycles(10)}>+10 cycles</button>
          <button className="btn" disabled={busy || !state} onClick={() => onCycles(50)}>+50 cycles</button>
        </div>
      </header>

      {error && <div className="banner error">{error}</div>}
      {!state && !error && <div className="banner">Loading engine state...</div>}

      {state && (
        <>
          <div className="symbol-tabs">
            {symbols.map((s, i) => (
              <button key={s} className={"tab" + (i === selected ? " active" : "")}
                onClick={() => setSelected(i)}>
                {s} <span className={(state.prices[s]?.change_pct ?? 0) >= 0 ? "up" : "down"}>
                  {(state.prices[s]?.change_pct ?? 0) >= 0 ? "+" : ""}
                  {state.prices[s]?.change_pct ?? 0}%
                </span>
              </button>
            ))}
          </div>

          <div className="grid">
            <PriceChart symbol={sym} candles={state.candles[sym]} signal={state.signals[sym]} />
            <SignalsPanel votes={state.agents} signal={state.signals[sym]} symbol={sym} />
          </div>

          <PortfolioPanel portfolio={state.portfolio} report={state.report} health={state.health} />

          <BacktestPanel />

          <AgentsTable agents={state.agents} />
        </>
      )}
    </main>
  );
}
