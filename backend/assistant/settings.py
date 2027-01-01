"""Assistant settings (v1.9, feature 4): the optional ``assistant``
block of the SAME config file the engine reads.

    {
      "assistant": {
        "enabled": true,
        "grants": ["read:state", "read:paper", "read:strategy"],
        "log_path": "state/assistant_operations.jsonl"
      }
    }

Unknown keys are a LOUD error (the same contract the paper and
live-demo blocks use) so a typo never silently runs with defaults.
``enabled`` defaults to True: the assistant is read-only over the
same state GET /api/state already serves, so it needs no explicit
opt-in - but the API key middleware (SEC-01) guards it exactly like
every other endpoint, and the grant set can shrink it to nothing.
"""
from __future__ import annotations

import json
import os

from .permissions import DEFAULT_GRANTS, validate_grants

DEFAULT_CONFIG_PATH = "config/config.json"

DEFAULTS = {
    "enabled": True,
    "grants": list(DEFAULT_GRANTS),
    "log_path": "state/assistant_operations.jsonl",
}

_ALLOWED_KEYS = set(DEFAULTS)


def load_assistant_settings(config_path=DEFAULT_CONFIG_PATH):
    """Read the optional ``assistant`` block with loud validation."""
    out = dict(DEFAULTS)
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        block = raw.get("assistant", {}) if isinstance(raw, dict) else {}
        if not isinstance(block, dict):
            raise ValueError("config 'assistant' block must be an object")
        unknown = [k for k in block if k not in _ALLOWED_KEYS]
        if unknown:
            raise ValueError(
                f"unknown assistant settings {sorted(unknown)}; "
                f"allowed: {sorted(_ALLOWED_KEYS)}")
        out.update(block)
    # validate here, not at first use: a broken grant set must stop
    # the STARTUP, never a single request later
    out["grants"] = list(validate_grants(out.get("grants")))
    return out


def build_assistant(engine, paper=None, live_demo=None,
                    settings=None,
                    config_path=DEFAULT_CONFIG_PATH):
    """Create the TradingAssistant from the config block. Returns
    None when the operator disabled the assistant in config."""
    from .core import TradingAssistant
    settings = settings or load_assistant_settings(config_path)
    if not settings.get("enabled", True):
        return None
    return TradingAssistant(
        engine, paper, live_demo,
        grants=settings.get("grants"),
        log_path=settings.get("log_path"))
