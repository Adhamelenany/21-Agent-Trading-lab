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
(class_costs / commission_bps / slippage_bps) so the paper layer and the
engine never disagree about what a fill costs; they are always labelled
"assumed" because no real spread feed exists in this build.
"""
from __future__ import annotations

import json
import os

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
    )
    if state_path and os.path.exists(state_path):
        return PaperBroker.restore(state_path, **kwargs)
    return PaperBroker(initial_cash=settings.get("initial_cash", 100000.0),
                       **kwargs)


def feed_prices_from_engine(broker, engine):
    """Forward the engine's COMMITTED last candle per symbol into the
    paper broker (final flag + bar timestamp included). This is the ONLY
    market-data path of the paper layer - it reads state, it never
    touches the engine's own portfolio or the network."""
    feed = engine.agents["data_feed"]
    for sym in engine.config.symbols:
        df = feed.frames.get(sym)
        if df is None or len(df) == 0:
            continue
        last_ts = feed.last_final_ts.get(sym)
        # a candle counts as final only when the feed agent committed it
        final = last_ts is not None and \
            str(df.index[-1]) == str(last_ts)
        broker.observe_price(
            sym, float(df["close"].iloc[-1]), ts=str(df.index[-1]),
            final=final)
