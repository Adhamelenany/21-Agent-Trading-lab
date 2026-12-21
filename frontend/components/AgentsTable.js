"use client";

const ROLE_LABEL = { analytical: "Analytical", executive: "Executive", orchestration: "Orchestration" };

export default function AgentsTable({ agents }) {
  return (
    <div className="card">
      <div className="card-head"><h3>Agents ({agents?.length || 0} / 21)</h3></div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>#</th><th>Agent</th><th>Role</th><th>Status</th>
              <th>Runs</th><th>ms</th><th>Last output</th>
            </tr>
          </thead>
          <tbody>
            {(agents || []).map((a, i) => (
              <tr key={a.id}>
                <td>{String(i + 1).padStart(2, "0")}</td>
                <td className="name">{a.name}<div className="desc">{a.description}</div></td>
                <td>{ROLE_LABEL[a.role] || a.role}</td>
                <td><span className={"badge " + a.status}>{a.status}</span></td>
                <td>{a.runs}</td>
                <td>{a.last_ms}</td>
                <td className="out">{summarize(a.last_output)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function summarize(out) {
  if (!out) return "-";
  if (out.error) return "error: " + out.error;
  if (out.direction) return `${out.direction} @ ${out.strength ?? out.confidence ?? 0}`;
  if (out.equity !== undefined && out.agent === "portfolio") return `equity ${out.equity}`;
  if (out.filled !== undefined) return out.filled ? `filled ${out.side} ${out.qty} @ ${out.fill_price}` : "no fill";
  if (out.triggered !== undefined) return out.triggered ? `cycle ${out.cycle}` : "idle";
  if (out.metrics) return `ret ${out.metrics.total_return_pct}% sharpe ${out.metrics.sharpe}`;
  if (out.rows_out !== undefined) return `${out.rows_out} rows (${out.status})`;
  if (out.regime) return out.regime;
  if (out.agents_ok !== undefined) return `${out.agents_ok} ok, ${out.agents_error?.length || 0} errors`;
  return "ok";
}
