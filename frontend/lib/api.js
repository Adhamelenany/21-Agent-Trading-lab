// v1.5 (spec 5.7): when the backend has api_key set, the dashboard must
// send the SAME header the middleware checks. The key comes from the
// environment at build time (NEXT_PUBLIC_API_KEY) - never hard-coded.
function authHeaders() {
  const key = typeof process !== "undefined" ? process.env.NEXT_PUBLIC_API_KEY : null;
  return key ? { "X-API-Key": key } : {};
}

async function check(res) {
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      if (j?.detail) detail = j.detail;
    } catch { /* non-JSON error body */ }
    throw new Error(detail);
  }
  return res.json();
}

export async function fetchState() {
  const r = await fetch("/api/state", { cache: "no-store" });
  return check(r);
}

export async function setSource(source) {
  const r = await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ source }),
  });
  return check(r);
}

export async function runCycles(n) {
  const r = await fetch(`/api/cycles/${n}`, { method: "POST", headers: authHeaders() });
  return check(r);
}

// v1.3: optional bars/modes (replay, out_of_sample, walk_forward,
// monte_carlo); the backend maps non-replay modes onto the Research
// Validation Lab suite, so one request can start both threads.
export async function startBacktest(bars, modes) {
  const body = {};
  if (bars) body.bars = bars;
  if (modes) body.modes = modes;
  const r = await fetch("/api/backtest", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  return check(r);
}

export async function backtestStatus() {
  const r = await fetch("/api/backtest/status", { cache: "no-store" });
  return check(r);
}

// v1.3: the Research Validation Lab (ablation, walk-forward, Monte Carlo,
// cost stress, regime breakdown) runs on an isolated agent copy in its own
// background thread; the panel polls it the same way as the backtest.
export async function startResearch() {
  const r = await fetch("/api/research", { method: "POST", headers: authHeaders() });
  return check(r);
}

export async function researchStatus() {
  const r = await fetch("/api/research/status", { cache: "no-store" });
  return check(r);
}
