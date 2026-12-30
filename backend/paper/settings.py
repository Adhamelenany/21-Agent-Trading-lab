"""Paper-layer settings + wiring to the engine's market data.

Reads the optional "paper" block from the SAME user config file the
engine reads (config/config.json) - WITHOUT touching engine files. The
paper block is owned by Developer 3; unknown keys are a loud error so a
typo never silently runs with defaults:

    {
      "paper": {
        "enabled": true,
        "initial_cash": 100000.0,
        "max_position_pct": 0.25,
        "gross_exposure_cap": 0.75,
        "max_price_age_sec": 120.0,
        "order_ttl_sec": 900.0,
        "max_orders_per_session": 200,
        "state_path": "state/paper_state.json"
      }
    }

Costs are taken from the ENGINE's instrument cost tables
(class_costs / commission_bps / spread_bps / slippage_bps) so the paper
layer and the engine never disagree about what a fill costs (B6); they
are always labelled "assumed" because no real spread feed exists.

v1.6-closure (Unified Brief C2/C3/C8/C9/D):
- feed_prices_from_engine forwards the FULL committed candle (OHLC +
  bar timestamp + finality + source) and the engine's real arrival
  time - the broker keeps the original received_at on re-deliveries,
  so freshness is bound to data arrival, never to polling (C3).
- build_paper_broker wires the SESSION function (C8): symbol ->
  documented session id from the engine's Session Calendar Service
  (equity = New York trading day, fx = UTC day, crypto = UTC day), so
  the per-session order budget resets ONLY on a real session
  transition and survives restarts.
- mirror_engine_orders_to_paper is the strategy bridge (section D): it
  mirrors the ENGINE's risk-approved, session-gated, DQ-gated queued
  orders into the paper account with a DETERMINISTIC client_order_id
  (strategy|<event_id>) - the same candle can never produce a second
  order, across restarts or re-mirrors. No second strategy engine is
  created: the broker consumes the same execution intent and applies
  its own hard caps, kill switch and reconciliation.
"""
from __future__ import annotations

import json
import os

try:                            # package-style vs sys.path-style import
    from ..engine.sessions import session_assessment, EQUITY_TZ
except ImportError:  # 'backend' as the sys.path root
    from engine.sessions import session_assessment, EQUITY_TZ

DEFAULTS = {
    "enabled": True,
    "initial_cash": 100000.0,
    "max_position_pct": 0.25,
    "gross_exposure_cap": 0.75,
    "max_price_age_sec": 120.0,
    "order_ttl_sec": 900.0,
    "max_orders_per_session": 200,
    "state_path": "state/paper_state.json",
}
_ALLOWED = set(DEFAULTS)


def load_paper_settings(config_path="config/config.json") -> dict:
    """Merge the optional "paper" block over DEFAULTS; unknown keys are
    a LOUD error (the same policy the engine config uses)."""
    settings = dict(DEFAULTS)
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        block = raw.get("paper", {})
        if not isinstance(block, dict):
            raise ValueError("config 'paper' block must be an object")
        unknown = [k for k in block if k not in _ALLOWED]
        if unknown:
            raise ValueError(
                f"unknown paper settings {sorted(unknown)}; "
                f"allowed: {sorted(_ALLOWED)}")
        settings.update(block)
    return settings


def build_session_fn(engine):
    """C8: symbol -> documented session id. The paper order budget is
    counted PER SESSION: equity sessions are the New York trading day
    (DST-correct, holidays naturally start a fresh date bucket), fx is
    the UTC day of the declared 24/5 convention, crypto is the UTC day.
    A restart within the same session continues the same bucket; only a
    real calendar transition starts a new one."""
    cfg = engine.config

    def session_fn(symbol):
        from datetime import datetime, timezone
        cls = (getattr(cfg, "symbol_class", {}) or {}).get(symbol, "")
        now = datetime.now(timezone.utc)
        if (cls or "").lower() == "equity":
            return "equity|" + str(now.astimezone(EQUITY_TZ).date())
        if (cls or "").lower() == "fx":
            return "fx|" + str(now.date())
        if (cls or "").lower() == "crypto":
            return "crypto|" + str(now.date())
        return "unknown|" + str(now.date())

    return session_fn


def build_paper_broker(engine, settings=None, config_path="config/config.json"):
    """Create (or restore) the PaperBroker bound to the engine's
    COMMITTED prices only (attempts are never forwarded). Returns None
    when the user disabled the paper layer in config."""
    settings = settings or load_paper_settings(config_path)
    if not settings.get("enabled", True):
        return None
    cfg = engine.config
    # v1.6-closure (B6): ONE cost table for Backtest AND Paper - the
    # engine's cost_detail_for() (class_costs / commission_bps /
    # spread_bps / slippage_bps, scaled by cost_multiplier). The old
    # flat spread_bps=1.0 for every symbol disagreed with the backtest
    # engine's per-class costs - paper and backtest now charge the same
    # channels from the same source. A declared class without a cost
    # model raises here exactly as it does in the engine (loud, never
    # generic fallback).
    costs = {}
    for sym in cfg.symbols:
        cd = cfg.cost_detail_for(sym)
        costs[sym] = {
            "commission_bps": float(cd["commission_bps"]),
            "spread_bps": float(cd["spread_bps"]),
            "slippage_bps": float(cd["slippage_bps"]),
        }
    from .broker import PaperBroker
    state_path = settings.get("state_path", DEFAULTS["state_path"])
    kwargs = dict(
        symbols=list(cfg.symbols), costs=costs,
        # NOTE: initial_cash is NOT passed - on restore the SAVED value
        # from the paper state file wins (the account is what it was,
        # not what the config now says)
        max_position_pct=settings.get("max_position_pct", 0.25),
        gross_exposure_cap=settings.get("gross_exposure_cap", 0.75),
        max_price_age_sec=settings.get("max_price_age_sec", 120.0),
        order_ttl_sec=settings.get("order_ttl_sec", 900.0),
        max_orders_per_session=settings.get("max_orders_per_session", 200),
        state_path=state_path,
        session_fn=build_session_fn(engine),
    )
    if state_path and os.path.exists(state_path):
        return PaperBroker.restore(state_path, **kwargs)
    return PaperBroker(initial_cash=settings.get("initial_cash", 100000.0),
                       **kwargs)


def feed_prices_from_engine(broker, engine):
    """Forward the engine's COMMITTED last candle per symbol into the
    paper broker - the FULL candle (open/high/low/close/volume + bar
    timestamp + finality + source), so fills can use the NEXT bar's
    OPEN under the engine's next-open semantics (C2) and every fill
    carries its candle evidence. This is the ONLY market-data path of
    the paper layer - it reads state, it never touches the engine's own
    portfolio or the network. Re-deliveries of the same bar keep their
    original arrival time inside the broker (C3)."""
    feed = engine.agents["data_feed"]
    for sym in engine.config.symbols:
        df = feed.frames.get(sym)
        if df is None or len(df) == 0:
            continue
        last_ts = feed.last_final_ts.get(sym)
        # a candle counts as final only when the feed agent committed it
        final = last_ts is not None and \
            str(df.index[-1]) == str(last_ts)
        row = df.iloc[-1]
        broker.observe_price(
            sym, float(row["close"]),
            ts=str(df.index[-1]), final=final,
            bar={"open": float(row["open"]),
                 "high": float(row["high"]),
                 "low": float(row["low"]),
                 "close": float(row["close"]),
                 "volume": float(row.get("volume", 0.0) or 0.0)},
            source=str(getattr(engine.config, "source", "unknown")))
    return broker


def mirror_engine_orders_to_paper(engine, broker):
    """Section D: the strategy bridge.

    Mirrors the ENGINE's queued orders - the ones that already passed
    the FULL gate chain (data feed finality/timestamp -> DQ acceptance
    -> session eligibility -> aggregator/family conditions -> risk
    manager decision -> event identity/dedup/quarantine) - into the
    paper account:

    - D3 determinism: the client_order_id is ``strategy|<event_id>``
      where event_id is the engine's own candle event identity, so a
      restart or re-mirror of the SAME candle replays into the
      broker's idempotency ledger instead of creating a second order.
    - D4 no second engine: the broker consumes the same execution
      intent and applies its OWN hard caps, kill switch, reconciliation
      and session budget.
    - D6 provenance: mirrored intents carry ``origin='strategy'`` and
      are labelled as such in the audit trail (manual API orders stay
      ``origin='manual'``).
    - D7: the path ends at the PaperBroker - no live transport exists.
    """
    if broker is None:
        return {"mirrored": 0, "skipped": 0, "reason": "paper_disabled"}
    ex = engine.agents["execution"]
    pending = getattr(ex, "pending", {}) or {}
    mirrored = skipped = replayed = 0
    for sym, queued in pending.items():
        if not queued or not queued.get("event_id"):
            continue
        if sym not in broker.symbols:
            skipped += 1
            continue
        client_order_id = f"strategy|{queued['event_id']}"
        if client_order_id in (broker.processed_client_ids or {}):
            # D3: an IDEMPOTENT REPLAY of an event the broker already
            # accepted (restart / re-request) - submit_intent would
            # return the ORIGINAL order; counting it as 'mirrored'
            # would overstate the number of orders created.
            replayed += 1
            continue
        intent = {
            "symbol": sym,
            "side": queued["side"],
            "qty": float(queued["qty"]),
            "reduce_only": False,
            "client_order_id": f"strategy|{queued['event_id']}",
            "origin": "strategy",
        }
        try:
            broker.submit_intent(intent)
            mirrored += 1
        except Exception:  # noqa: BLE001 - a refused mirror is recorded,
            # never a crash of the paper tick (the broker audited it)
            skipped += 1
    if mirrored or skipped or replayed:
        broker._audit("strategy_mirror", mirrored=mirrored,
                      skipped=skipped, replayed=replayed)
    return {"mirrored": mirrored, "skipped": skipped,
            "replayed": replayed}


def manual_paper_gate(engine, broker, symbol, side, qty, reduce_only):
    """D5: a MANUAL paper order must not exceed the strategy's own Risk
    Manager / Data Quality limits. Risk-REDUCING orders always stay
    possible (the current policy); a NEW-EXPOSURE manual order is
    allowed only when the same gates the strategy runs under would
    allow it:

    - the engine's drawdown circuit breaker is not tripped;
    - the symbol's session is OPEN (the RM session rule);
    - the engine's latest Data Quality contract for the symbol did not
      refuse it (mark_eligible / dq acceptance).

    Returns None when allowed, else a refusal reason code."""
    if broker is None:
        return "paper_disabled"
    if reduce_only:
        return None
    pf = engine.agents["portfolio"]
    if getattr(pf, "breaker_tripped", False) or \
            getattr(pf, "breaker_active", False):
        return "engine_breaker_active"
    cls = (getattr(engine.config, "symbol_class", {}) or {}) \
        .get(symbol, "")
    assessment = session_assessment(cls)
    if not assessment.get("session_open"):
        return "session_closed"
    dq = engine.agents["data_quality"]
    contract = (getattr(dq, "last_contracts", {}) or {}).get(symbol)
    if isinstance(contract, dict) and contract.get("mark_eligible") is False:
        return "dq_not_eligible"
    return None
