"use client";

import { useCallback, useEffect, useState } from "react";
import PriceChart from "../components/PriceChart";
import AgentsTable from "../components/AgentsTable";
import SignalsPanel from "../components/SignalsPanel";
import PortfolioPanel from "../components/PortfolioPanel";
import BacktestPanel from "../components/BacktestPanel";
import OpsPanel from "../components/OpsPanel";
import PaperPanel from "../components/PaperPanel";
import { fetchState, setSource, runCycles, getApiKey, setApiKey } from "../lib/api";

export default function Home() {
  const [state, setState] = useState(null);
  const [selected, setSelected] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [keyInput, setKeyInput] = useState("");
  const [keySaved, setKeySaved] = useState(false);

  useEffect(() => { setKeyInput(getApiKey()); }, []);

  const load = useCallback(async () => {
    try {
      const data = await fetchState();
      setState(data);
      setError(null);
    } catch (e) {
      setError("Backend offline - start it with: cd backend && python run.py (" +
        String(e.message || e) + ")");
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

  function saveKey() {
    setApiKey(keyInput.trim());
    setKeySaved(true);
    setTimeout(() => setKeySaved(false), 2000);
    load();
  }

  const symbols = state?.symbols || [];
  const sym = symbols[selected] || symbols[0];

  return (
    <main className="main">
      <header className="header">
        <div>
          <h1>Quantitative Engine</h1>
          <p className="sub">
            21-agent quantitative trading lab - cycle {state?.cycle ?? 0} -
            source: {state?.source ?? "-"} - mode: {state?.execution_mode ?? "-"}
          </p>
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

      <div className="keybar">
        <span className="minor">
          API key (only needed when the backend has one configured; kept in
          this browser session, never bundled into the app):
        </span>
        <input type="password" placeholder="X-API-Key" value={keyInput}
          onChange={(e) => setKeyInput(e.target.value)} />
        <button className="btn" onClick={saveKey}>{keySaved ? "saved" : "save"}</button>
      </div>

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

          <OpsPanel state={state} />

          <div className="grid">
            <PriceChart symbol={sym} candles={state.candles[sym]} signal={state.signals[sym]} />
            <SignalsPanel votes={state.agents} signal={state.signals[sym]} symbol={sym} />
          </div>

          <PortfolioPanel portfolio={state.portfolio} report={state.report} health={state.health} />

          <PaperPanel symbols={symbols} />

          <BacktestPanel />

          <AgentsTable agents={state.agents} />
        </>
      )}
    </main>
  );
}
