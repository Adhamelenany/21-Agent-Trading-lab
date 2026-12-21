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
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ source }),
  });
  return check(r);
}

export async function runCycles(n) {
  const r = await fetch(`/api/cycles/${n}`, { method: "POST" });
  return check(r);
}

export async function startBacktest() {
  const r = await fetch("/api/backtest", { method: "POST" });
  return check(r);
}

export async function backtestStatus() {
  const r = await fetch("/api/backtest/status", { cache: "no-store" });
  return check(r);
}
