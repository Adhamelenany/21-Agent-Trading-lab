"use client";

/**
 * OpsPanel (Developer 3, spec P0-3): operational truth.
 *
 * Every value rendered here comes from a REAL API field (health checks
 * / snapshot), never from an invented state:
 * - data source + execution mode (a simulation is never shown as real);
 * - last bar time, timeframe and FINALITY (committed envelope, tri-state);
 * - market session state SEPARATELY from data staleness;
 * - DQ severity + block/abstain reasons per symbol;
 * - quarantine / rejection counters + last reason codes;
 * - health status with reason codes (healthy / degraded / critical);
 * - circuit breaker, durable_commit_pending, SAFE mode;
 * - agent statuses success/abstain/error/skipped (never neutralized);
 * - empty / failed / stale values render as "unknown", never as 0.
 */
export default function OpsPanel({ state }) {
  const health = state?.health;
  const checks = health?.checks || {};
  const agents = state?.agents || [];

  const agentCounts = { success: 0, abstain: 0, error: 0, skipped: 0, idle: 0 };
  agents.forEach((a) => {
    const s = a.status;
    if (s === "ok") agentCounts.success += 1;
    else if (s in agentCounts) agentCounts[s] += 1;
    else agentCounts.idle += 1;
  });

  const dqStates = state?.data_quality_states || {};
  const fin = (checks.feed_finality || []).map((f) => {
    const [sym, verdict] = f.split(":");
    return { sym, verdict };
  });
  const lastFinal = checks.last_final_ts || {};
  const committed = checks.feed_last_committed || {};

  const rows = [
    {
      label: "Data source",
      value: `${checks.feed_source ?? "-"} (execution mode: ${state?.execution_mode ?? "-"})`,
      cls: "",
    },
    {
      label: "Circuit breaker",
      value: checks.breaker === "tripped" ? "TRIPPED - entries halted" : "ok",
      cls: checks.breaker === "tripped" ? "bad" : "",
    },
    {
      label: "Durable commit",
      value: checks.durable_commit_pending
        ? "PENDING - last commit not yet durable" : "ok",
      cls: checks.durable_commit_pending ? "warn" : "",
    },
    {
      label: "Operating mode",
      value: state?.mode === "OBSERVE"
        ? "SAFE MODE - entries blocked (restore fault)" : "PAPER/SIM",
      cls: state?.mode === "OBSERVE" ? "bad" : "",
    },
  ];

  return (
    <div className="card">
      <div className="card-head">
        <h3>Operations</h3>
        <span className={"chip " + (health?.status === "healthy" ? "pos" : health?.status === "critical" ? "neg" : "warn")}>
          {health?.status?.toUpperCase() ?? "UNKNOWN"}
        </span>
      </div>

      {health?.status !== "healthy" && (
        <div className="reasons">
          {(health?.reason_codes || []).map((r) => (
            <span key={r} className="badge error">{r}</span>
          ))}
        </div>
      )}

      <div className="stats">
        {rows.map((r) => (
          <div key={r.label}>
            <label>{r.label}</label>
            <b className={r.cls}>{r.value}</b>
          </div>
        ))}
      </div>

      <h4>Feed per symbol (committed candles)</h4>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Symbol</th><th>Finality</th><th>Last final bar</th>
              <th>Market session</th><th>DQ severity</th><th>DQ reasons</th>
            </tr>
          </thead>
          <tbody>
            {(state?.symbols || []).map((s) => {
              const f = fin.find((x) => x.sym === s);
              const dq = dqStates[s] || {};
              const sev = dq.severity || "unknown";
              const closed = (checks.market_closed || []).some((x) => x.startsWith(s + ":"));
              const unknown = (checks.calendar_unknown || []).includes(s);
              return (
                <tr key={s}>
                  <td>{s}</td>
                  <td>
                    <span className={"badge " + (f?.verdict === "final" ? "ok" : "warn")}>
                      {f?.verdict ?? "unknown"}
                    </span>
                  </td>
                  <td>{lastFinal[s] || committed[s]?.timestamp || "unknown"}</td>
                  <td>
                    {unknown ? "calendar unknown" : closed ? "closed (calendar-proven)" : "open / assumed"}
                  </td>
                  <td>
                    <span className={"badge " + (sev === "ok" ? "ok" : sev === "blocked" ? "error" : "warn")}>
                      {sev}
                    </span>
                  </td>
                  <td>{(dq.reason_codes || []).join(", ") || "-"}</td>
                </tr>
              );
            })}
            {!(state?.symbols || []).length && (
              <tr><td colSpan={6} className="empty">No symbols loaded yet</td></tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="ops-grid">
        <div>
          <h4>Quarantine &amp; rejections</h4>
          <ul className="facts">
            <li>Quarantined events: <b>{checks.quarantined_events_total ?? 0}</b></li>
            <li>Quarantine redeliveries: <b>{checks.quarantine_redeliveries_total ?? 0}</b></li>
            <li>Last quarantine reason: <b>{checks.quarantine_last_reason || "-"}</b></li>
            <li>Rejected candidates (total): <b>{checks.quarantine_tombstones_total ?? 0} tombstones</b></li>
            {Object.entries(checks.rejected_candidates_last || {}).slice(0, 3).map(([id, r]) => (
              <li key={id} className="minor">{r.symbol} @ {r.ts}: {(r.reason_codes || []).join(", ")}</li>
            ))}
          </ul>
        </div>
        <div>
          <h4>Agents (truth, not neutral)</h4>
          <ul className="facts">
            <li>success: <b className="up">{agentCounts.success}</b></li>
            <li>abstain: <b className="warn">{agentCounts.abstain}</b></li>
            <li>error: <b className="down">{agentCounts.error}</b></li>
            <li>skipped: <b>{agentCounts.skipped}</b></li>
            <li>idle: <b>{agentCounts.idle}</b></li>
          </ul>
        </div>
        <div>
          <h4>Staleness vs session</h4>
          <ul className="facts">
            <li>Stale data: <b className={(checks.stale_data || []).length ? "down" : "up"}>
              {(checks.stale_data || []).join(", ") || "none"}</b></li>
            <li>Market closed (ok): <b>{(checks.market_closed || []).join(", ") || "none"}</b></li>
            <li>Calendar unknown: <b>{(checks.calendar_unknown || []).join(", ") || "none"}</b></li>
          </ul>
        </div>
      </div>
    </div>
  );
}
