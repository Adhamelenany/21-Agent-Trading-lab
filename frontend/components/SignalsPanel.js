"use client";

const DIR_COLOR = { long: "#22c55e", short: "#ef4444", neutral: "#94a3b8" };
const ANALYTICAL = ["trend", "momentum", "volatility", "volume", "pattern",
  "mean_reversion", "sentiment", "anomaly", "regime"];
const CONFLICT_COLOR = { high: "#ef4444", medium: "#f59e0b", low: "#94a3b8" };

export default function SignalsPanel({ agents, signal, symbol }) {
  const votes = (agents || []).filter((a) => ANALYTICAL.includes(a.id));
  // v1.5 (spec 5.9): the consensus number is a FUSION AGREEMENT score
  // (|combined family score|), NOT a calibrated win probability. It is
  // labeled "Agreement x/100" without a % sign and explained inline.
  const agreement = Math.round((signal?.signal_strength ?? signal?.confidence ?? 0) * 100);
  const conflict = signal?.conflict_level || (signal?.conflict ? "medium" : "low");
  return (
    <div className="card">
      <div className="card-head">
        <h3>Consensus - {symbol}</h3>
        <span>
          <span className="chip" style={{ borderColor: DIR_COLOR[signal?.direction], color: DIR_COLOR[signal?.direction] }}>
            {signal?.direction || "-"} - Agreement {agreement}/100 (not a win probability)
          </span>{" "}
          <span className="chip" style={{
            borderColor: CONFLICT_COLOR[conflict], color: CONFLICT_COLOR[conflict]
          }}>
            conflict: {conflict} - families agreeing: {signal?.families_agreeing ?? "-"}
          </span>
        </span>
      </div>
      <ul className="votes">
        {votes.map((a) => {
          const v = a.last_output || {};
          const dir = v.direction || "neutral";
          const abstained = dir === "abstain";
          const s = Math.round((v.strength ?? 0) * 100);
          return (
            <li key={a.id} style={abstained ? { opacity: 0.55 } : undefined}>
              <span className="v-name">{a.name}</span>
              <span className="v-dir" style={{ color: DIR_COLOR[abstained ? "neutral" : dir] }}>
                {dir}
              </span>
              <span className="bar"><span className="fill" style={{ width: s + "%", background: DIR_COLOR[dir] }} /></span>
              <span className="v-note">{v.note || v.abstain_reason || ""}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
