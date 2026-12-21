"use client";

import { LineChart, Line, XAxis, YAxis, Tooltip, CartesianGrid, ResponsiveContainer } from "recharts";

const DIR_COLOR = { long: "#22c55e", short: "#ef4444", neutral: "#94a3b8" };

export default function PriceChart({ symbol, candles, signal }) {
  const data = (candles || []).map((c) => ({ t: c[0].slice(11, 16), close: c[4] }));
  const color = DIR_COLOR[signal?.direction] || DIR_COLOR.neutral;
  return (
    <div className="card">
      <div className="card-head">
        <h3>{symbol} - Price</h3>
        <span className="chip" style={{ borderColor: color, color }}>
          {signal?.direction || "-"} {signal ? Math.round(signal.confidence * 100) + "%" : ""}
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
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
