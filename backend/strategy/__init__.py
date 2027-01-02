"""The Strategy Builder package (v1.9, priority 3).

A user-authored strategy travels one path: DSL document -> VALIDATE
(every error, loudly, before any capital moves) -> COMPILE (pure,
deterministic, content-bound fingerprint) -> RESEARCH (an isolated
next-open replay with the lab's cost discipline and an honest verdict)
-> PAPER (deployment into the isolated paper account through the
broker's audited, idempotent submit path).

Nothing here touches real trading: the paper broker is virtual-only and
real trading stays gated off (LIVE_TRADING_ALLOWED=False). The builder
is a risk-first surface - every account-protecting bound (the stop
contract, stop_ratio_max, the exposure cap, the broker's kill switch
and budget gates) applies to user strategies exactly as it applies to
the engine's own.
"""
from .compiler import CompiledStrategy, compile_strategy
from .dsl import DSLError, DSL_VERSION, parse_expression
from .validator import StrategyValidationError, validate_strategy
from .workflow import (run_strategy_research, strategy_paper_cycle,
                       strategy_risk_gate)

__all__ = [
    "DSL_VERSION", "DSLError", "parse_expression",
    "StrategyValidationError", "validate_strategy",
    "CompiledStrategy", "compile_strategy",
    "run_strategy_research", "strategy_paper_cycle",
    "strategy_risk_gate",
]
