"use client";

import { useEffect, useState, useCallback } from "react";
import { paperState, paperOrder, paperKill, paperKillClear, paperReconcile, paperAudit } from "../lib/api";

/**
 * PaperPanel (Developer 3, spec P1-1): the isolated VIRTUAL account.
 *
 * The banner is permanent: everything here is paper - no order is ever
 * sent to a broker, all costs are ASSUMED models. The panel shows the
 * full order lifecycle (queued -> filled/rejected with reason codes),
 * the kill switch (blocks new exposure, keeps risk-reducing orders),
 * reconciliation state and the exportable audit log.
 */
export default function PaperPanel({ symbols }) {
  const [state, setState] = useState(null);
  const [error, setError] = useState(null);
  const [audit, setAudit] = useState(null);
  const [form, setForm] = useState({ symbol: "", side: "buy", qty: "", reduceOnly: false });
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const s = await paperState();
      setState(s);
      setError(null);
    } catch (e) {
      setError(String(e.message || e));
    }
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, 2500);
    return () => clearInterval(t);
  }, [load]);

  useEffect(() => {
    if (symbols?.length && !form.symbol)
      setForm((f) => ({ ...f, symbol: symbols[0] }));
  }, [symbols]); // eslint-disable-line react-hooks/exhaustive-deps

  async function submit(e) {
    e.preventDefault();
    const qty = parseFloat(form.qty);
    if (!(qty > 0)) { setError("quantity must be a positive number"); return; }
    setBusy(true);
    try {
      const res = await paperOrder({
        symbol: form.symbol, side: form.side, qty,
        reduceOnly: form.reduceOnly,
        clientOrderId: `ui-${Date.now()}`,
      });
      setError(res.ok ? null : `order refused: ${res.order?.reason_code || "unknown reason"}`);
      await load();
    } catch (err) {
      setError(String(err.message || err));
    }
    setBusy(false);
  }

  async function toggleKill() {
    setBusy(true);
    try {
      if (state?.kill_switch?.active)
        await paperKillClear("cleared from dashboard");
      else
        await paperKill("activated from dashboard");
      await load();
    } catch (e) { setError(String(e.message || e)); }
    setBusy(false);
  }

  async function reconcile() {
    setBusy(true);
    try {
      const r = await paperReconcile();
      if (!r.ok) setError("RECONCILIATION MISMATCH - new entries blocked: " +
        JSON.stringify(r.reconciliation?.breach?.mismatches || []));
      await load();
    } catch (e) { setError(String(e.message || e)); }
    setBusy(false);
  }

  async function showAudit() {
    try { setAudit(await paperAudit()); } catch (e) { setError(String(e.message || e)); }
  }

  const ks = state?.kill_switch;
  const rec = state?.reconciliation;

  return (
    <div className="card">
      <div className="card-head">
        <h3>Paper trading (virtual only)</h3>
        <span className="chip warn">PAPER - no broker, virtual money</span>
      </div>

      <div className="banner warn">
        Everything in this panel is a simulation: orders are filled by the local
        paper engine at committed candle prices with ASSUMED costs (commission /
        spread / slippage). No order is ever sent to any broker or exchange.
      </div>

      {error && <div className="banner error">{error}</div>}
      {!state && !error && <div className="banner">Loading paper account...</div>}

      {state && (
        <>
          <div className="stats">
            <div><label>Cash</label><b>{state.cash?.toLocaleString()}</b></div>
            <div><label>Equity</label><b>{state.equity?.toLocaleString()}</b></div>
            <div><label>Trades</label><b>{state.trades_count}</b></div>
            <div><label>Open orders</label><b>{state.open_orders?.length || 0}</b></div>
            <div>
              <label>Kill switch</label>
              <b className={ks?.active ? "down" : "up"}>
                {ks?.active ? `ACTIVE (${ks.reason})` : "off"}
              </b>
            </div>
            <div>
              <label>Reconciliation</label>
              <b className={rec?.ok ? "up" : "down"}>{rec?.ok ? "ok" : "BREACH - entries blocked"}</b>
            </div>
          </div>

          <h4>Positions</h4>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Symbol</th><th>Qty</th><th>Avg price</th><th>Realized PnL</th></tr></thead>
              <tbody>
                {Object.entries(state.positions || {}).map(([s, p]) => (
                  <tr key={s}><td>{s}</td><td>{p.qty}</td><td>{p.avg_price}</td>
                    <td className={p.realized_pnl >= 0 ? "up" : "down"}>{p.realized_pnl}</td></tr>
                ))}
                {!Object.keys(state.positions || {}).length && (
                  <tr><td colSpan={4} className="empty">No open paper positions</td></tr>
                )}
              </tbody>
            </table>
          </div>

          <h4>Place a paper order</h4>
          <form className="paper-form" onSubmit={submit}>
            <select value={form.symbol} onChange={(e) => setForm({ ...form, symbol: e.target.value })}>
              {(symbols || []).map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
            <select value={form.side} onChange={(e) => setForm({ ...form, side: e.target.value })}>
              <option value="buy">buy</option>
              <option value="sell">sell</option>
            </select>
            <input type="number" step="any" min="0" placeholder="qty"
              value={form.qty} onChange={(e) => setForm({ ...form, qty: e.target.value })} />
            <label className="inline">
              <input type="checkbox" checked={form.reduceOnly}
                onChange={(e) => setForm({ ...form, reduceOnly: e.target.checked })} />
              reduce-only
            </label>
            <button className="btn" disabled={busy || ks?.active && !form.reduceOnly}>Submit</button>
          </form>
          {(state.orders || []).length > 0 && (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Order</th><th>Symbol</th><th>Side</th><th>Qty</th><th>Status</th><th>Reason</th><th>Fill price</th></tr></thead>
                <tbody>
                  {state.orders.slice(-8).reverse().map((o) => (
                    <tr key={o.order_id}>
                      <td className="minor">{o.order_id?.slice(0, 11)}</td>
                      <td>{o.symbol}</td><td>{o.side}</td><td>{o.qty}</td>
                      <td><span className={"badge " + (o.status === "filled" ? "ok" : o.status === "rejected" || o.status === "expired" ? "error" : "warn")}>{o.status}</span></td>
                      <td className="minor">{o.reason_code || "-"}</td>
                      <td>{o.fill ? o.fill.exec_price : "-"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <div className="controls">
            <button className="btn" disabled={busy} onClick={toggleKill}>
              {ks?.active ? "Clear kill switch" : "KILL SWITCH (block new exposure)"}
            </button>
            <button className="btn" disabled={busy} onClick={reconcile}>Reconcile now</button>
            <button className="btn" disabled={busy} onClick={showAudit}>Audit log</button>
            {state.restored_from && (
              <span className="minor">
                restored from {state.restored_from.saved_at} - {state.restored_from.queued_orders_cancelled} queued order(s) cancelled (never re-executed)
              </span>
            )}
          </div>

          {audit && (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Time</th><th>Event</th><th>Facts</th></tr></thead>
                <tbody>
                  {audit.audit.slice(-10).reverse().map((e, i) => (
                    <tr key={i}>
                      <td className="minor">{(e.ts || "").slice(11, 19)}</td>
                      <td>{e.event}</td>
                      <td className="minor">{JSON.stringify(
                        Object.fromEntries(Object.entries(e).filter(([k]) => !["event", "ts", "schema_version"].includes(k)))
                      ).slice(0, 120)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}
