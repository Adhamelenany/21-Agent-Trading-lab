"use client";

import { LineChart, Line, XAxis, YAxis, Tooltip, CartesianGrid, ResponsiveContainer } from "recharts";

export default function PortfolioPanel({ portfolio, report, health }) {
  const curve = (portfolio?.equity_curve || []).map((p) => ({
    t: (p.t || "").slice(11, 19),
    equity: p.equity,
  }));
  const pnl = portfolio?.pnl || 0;
  return (
    <div className="grid2">
      <div className="card">
        <div className="card-head">
          <h3>Portfolio</h3>
          <span className={"chip " + (pnl >= 0 ? "pos" : "neg")}>
            PnL {pnl >= 0 ? "+" : ""}{(pnl || 0).toLocaleString()} USD
          </span>
        </div>
        <div className="stats">
          <div><label>Equity</label><b>{(portfolio?.equity || 0).toLocaleString()}</b></div>
          <div><label>Cash</label><b>{(portfolio?.cash || 0).toLocaleString()}</b></div>
          <div><label>Trades</label><b>{portfolio?.trades?.length || 0}</b></div>
          {report?.metrics?.sharpe !== undefined && (
            <div><label>Sharpe</label><b>{report.metrics.sharpe}</b></div>
          )}
          {report?.metrics?.max_drawdown_pct !== undefined && (
            <div><label>Max DD</label><b>{report.metrics.max_drawdown_pct}%</b></div>
          )}
          {health && (
            <div><label>Health</label><b>{health.agents_ok}/21 ok</b></div>
          )}
        </div>
        <h4>Positions</h4>
        <div className="table-wrap">
          <table>
            <thead><tr><th>Symbol</th><th>Qty</th><th>Avg</th><th>Stop</th><th>Value</th><th>uPnL</th></tr></thead>
            <tbody>
              {(portfolio?.positions || []).map((p) => (
                <tr key={p.symbol}>
                  <td>{p.symbol}</td><td>{p.qty}</td><td>{p.avg_price}</td>
                  <td>{p.stop_price ?? "-"}</td>
                  <td>{p.market_value}</td>
                  <td className={p.unrealized_pnl >= 0 ? "up" : "down"}>{p.unrealized_pnl}</td>
                </tr>
              ))}
              {!(portfolio?.positions || []).length && (
                <tr><td colSpan={6} className="empty">No open positions</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
      <div className="card">
        <div className="card-head"><h3>Equity curve</h3></div>
        <ResponsiveContainer width="100%" height={260}>
          <LineChart data={curve}>
            <CartesianGrid stroke="#1e293b" />
            <XAxis dataKey="t" minTickGap={40} stroke="#64748b" fontSize={11} />
            <YAxis domain={["auto", "auto"]} stroke="#64748b" fontSize={11} width={70} />
            <Tooltip contentStyle={{ background: "#121a2b", border: "1px solid #24334d" }} />
            <Line type="monotone" dataKey="equity" stroke="#22c55e" dot={false} strokeWidth={2} />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}
