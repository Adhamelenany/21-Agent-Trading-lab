// lib/api.js - the ONLY place the dashboard talks to the backend.
//
// v1.6 (Developer 3, spec P0-2 / P1-2):
// - every request has a TIMEOUT (AbortController, 10s): a hung backend
//   surfaces as "timeout", not as an eternal spinner;
// - every error is normalized through the unified backend envelope
//   { error: { code, reason, message } } with the legacy `detail` as
//   fallback - the UI renders one string, never internals;
// - the optional X-API-Key for protected deployments is entered by the
//   user at runtime (stored in sessionStorage) - it is NEVER baked into
//   the bundle via NEXT_PUBLIC_* (a NEXT_PUBLIC value ships to every
//   browser; secrets must not live there).

const TIMEOUT_MS = 10000;

export function getApiKey() {
  try { return window.sessionStorage.getItem("lab_api_key") || ""; }
  catch { return ""; }
}

export function setApiKey(key) {
  try {
    if (key) window.sessionStorage.setItem("lab_api_key", key);
    else window.sessionStorage.removeItem("lab_api_key");
  } catch { /* storage unavailable */ }
}

function authHeaders() {
  const key = getApiKey();
  return key ? { "X-API-Key": key } : {};
}

async function call(path, options = {}) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
  let res;
  try {
    res = await fetch(path, { ...options, signal: ctrl.signal });
  } catch (e) {
    if (e && e.name === "AbortError")
      throw new Error("request timeout - backend did not answer in " + TIMEOUT_MS / 1000 + "s");
    throw new Error("backend unreachable - start it with: cd backend && python run.py");
  } finally {
    clearTimeout(t);
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      // unified envelope first, legacy detail second
      if (j?.error?.message) msg = j.error.message;
      else if (j?.detail) msg = typeof j.detail === "string"
        ? j.detail : JSON.stringify(j.detail);
    } catch { /* non-JSON error body */ }
    throw new Error(msg);
  }
  return res.json();
}

export async function fetchState() {
  return call("/api/state", { cache: "no-store" });
}

export async function fetchHealth() {
  return call("/api/health", { cache: "no-store" });
}

export async function setSource(source) {
  return call("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ source }),
  });
}

export async function runCycles(n) {
  return call(`/api/cycles/${n}`, { method: "POST", headers: authHeaders() });
}

// v1.6: the response now carries run identity (run_id, state) - the
// caller can label every result with the run it belongs to.
export async function startBacktest(bars, modes) {
  const body = {};
  if (bars) body.bars = bars;
  if (modes) body.modes = modes;
  return call("/api/backtest", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
}

export async function backtestStatus() {
  return call("/api/backtest/status", { cache: "no-store" });
}

export async function startResearch() {
  return call("/api/research", { method: "POST", headers: authHeaders() });
}

export async function researchStatus() {
  return call("/api/research/status", { cache: "no-store" });
}

export async function clearSafeMode(operator, reason) {
  return call("/api/safe_mode/clear", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ operator, reason }),
  });
}

// ---------------------------------------------------------------------------
// Paper trading (spec P1-1) - the isolated virtual account
// ---------------------------------------------------------------------------

export async function paperState() {
  return call("/api/paper/state", { cache: "no-store" });
}

export async function paperOrder({ symbol, side, qty, reduceOnly, clientOrderId }) {
  return call("/api/paper/order", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({
      symbol, side, qty,
      reduce_only: !!reduceOnly,
      client_order_id: clientOrderId || null,
    }),
  });
}

export async function paperKill(reason, operator = "dashboard") {
  return call("/api/paper/kill", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ operator, reason }),
  });
}

export async function paperKillClear(reason, operator = "dashboard") {
  return call("/api/paper/kill/clear", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ operator, reason }),
  });
}

export async function paperReconcile() {
  return call("/api/paper/reconcile", { method: "POST", headers: authHeaders() });
}

export async function paperAudit() {
  return call("/api/paper/audit", { cache: "no-store" });
}
