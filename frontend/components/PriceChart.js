"use client";

import { LineChart, Line, XAxis, YAxis, Tooltip, CartesianGrid, ResponsiveContainer, Scatter } from "recharts";

const DIR_COLOR = { long: "#22c55e", short: "#ef4444", neutral: "#94a3b8" };

function Arrow({ cx, cy, payload }) {
  const color = DIR_COLOR[payload.dir] || DIR_COLOR.neutral;
  // one triangle per signal bar - the backend stamps exactly one signal
  // per bar (new-bar guard), so this renders ONE arrow per cycle.
  const up = payload.dir === "long";
  const d = up
    ? `M ${cx} ${cy - 8} L ${cx - 6} ${cy + 4} L ${cx + 6} ${cy + 4} Z`
    : `M ${cx} ${cy + 8} L ${cx - 6} ${cy - 4} L ${cx + 6} ${cy - 4} Z`;
  return <path d={d} fill={color} opacity={0.95} />;
}

export default function PriceChart({ symbol, candles, signal }) {
  const data = (candles || []).map((c) => ({ t: c[0].slice(11, 16), close: c[4], ts: c[0] }));
  const color = DIR_COLOR[signal?.direction] || DIR_COLOR.neutral;
  // R6: a single arrow, anchored to the bar the consensus was stamped with
  // (signal.bar_ts) - repeated polling can never duplicate it.
  const arrowData = signal?.bar_ts && signal?.direction !== "neutral"
    ? data.filter((d) => d.ts.startsWith(signal.bar_ts.slice(0, 16)))
        .slice(-1)
        .map((d) => ({ ...d, dir: signal.direction }))
    : [];
  return (
    <div className="card">
      <div className="card-head">
        <h3>{symbol} - Price</h3>
        <span className="chip" style={{ borderColor: color, color }}>
          {signal?.direction || "-"} {signal ? Math.round((signal.signal_strength ?? signal.confidence) * 100) + "%" : ""}
          {signal?.anomaly ? " | anomaly" : ""} | regime: {signal?.regime || "-"}
        </span>
      </div>
      <ResponsiveContainer width="100%" height={280}>
        <LineChart data={data}>
          <CartesianGrid stroke="#1e293b" />
          <XAxis dataKey="t" minTickGap={40} stroke="#64748b" fontSize={11} />
          <YAxis domain={["auto", "auto"]} stroke="#64748b" fontSize={11} width={70} />
          <Tooltip contentStyle={{ background: "#121a2b", border: "1px solid #24334d" }} />
          <Line type="monotone" dataKey="close" stroke="#4f9cff" dot={false} strokeWidth={2} />
          {arrowData.length > 0 && (
            <Scatter data={arrowData} dataKey="close" shape={<Arrow />} />
          )}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
