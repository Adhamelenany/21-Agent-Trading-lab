"use client";

const DIR_COLOR = { long: "#22c55e", short: "#ef4444", neutral: "#94a3b8" };
const ANALYTICAL = ["trend", "momentum", "volatility", "volume", "pattern",
  "mean_reversion", "sentiment", "anomaly", "regime"];

export default function SignalsPanel({ agents, signal, symbol }) {
  const votes = (agents || []).filter((a) => ANALYTICAL.includes(a.id));
  return (
    <div className="card">
      <div className="card-head">
        <h3>Consensus - {symbol}</h3>
        <span className="chip" style={{ borderColor: DIR_COLOR[signal?.direction], color: DIR_COLOR[signal?.direction] }}>
          {signal?.direction || "-"} ({Math.round((signal?.confidence || 0) * 100)}%)
        </span>
      </div>
      <ul className="votes">
        {votes.map((a) => {
          const v = a.last_output || {};
          const dir = v.direction || "neutral";
          const s = Math.round((v.strength ?? 0) * 100);
          return (
            <li key={a.id}>
              <span className="v-name">{a.name}</span>
              <span className="v-dir" style={{ color: DIR_COLOR[dir] }}>{dir}</span>
              <span className="bar"><span className="fill" style={{ width: s + "%", background: DIR_COLOR[dir] }} /></span>
              <span className="v-note">{v.note || ""}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
