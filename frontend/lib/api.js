export async function fetchState() {
  const r = await fetch("/api/state", { cache: "no-store" });
  if (!r.ok) throw new Error("backend unavailable");
  return r.json();
}

export async function setSource(source) {
  await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ source }),
  });
}

export async function runCycles(n) {
  await fetch(`/api/cycles/${n}`, { method: "POST" });
}

export async function runBacktest() {
  const r = await fetch("/api/backtest", { method: "POST" });
  return r.json();
}
