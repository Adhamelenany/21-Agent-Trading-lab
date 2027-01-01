"""The assistant's closed tool registry (v1.9, feature 4).

ONE registry, TWO front-ends: the in-process AI Assistant (natural
language over the same toolset) and the MCP server (JSON-RPC 2.0 over
stdio, feature 5) both dispatch through the tools registered here.
Whatever a caller says, only what is in this registry is reachable.

The toolset is READ-ONLY over the lab's own contracts - the same
objects the REST API reads (engine.snapshot(), engine.health_status(),
PaperBroker.state(), the audit export, the demo adapter's state) and
the same pure strategy path the Strategy Builder exposes
(validate / compile / research). There is no write tool in this build:
nothing that moves capital - real OR paper - is reachable through a
chat or a tool call, and the broker's own gates apply without
exception because the assistant never touches them at all.

Tool arguments are plain dicts validated by each tool's own guard
(loud, specific errors); results are JSON-safe values. ``ToolError``
is the tool's own refusal (bad arguments, disabled layer, refused
document) and maps to JSON-RPC -32002 on the MCP path.
"""
from __future__ import annotations

from .permissions import KNOWN_SCOPES  # noqa: F401 - re-exported contract


class ToolError(Exception):
    """A tool-level refusal or failure. ``details`` is a JSON-safe
    dict the surfaces can render (e.g. the validator's full report
    when a strategy document is refused)."""

    def __init__(self, message, details=None):
        self.details = dict(details or {})
        super().__init__(message)


class Tool:
    """One registered capability: name, description, input schema,
    required scopes and the handler. The schema is documentation the
    surfaces render (the handler re-validates its own arguments -
    a schema is a contract statement, never the enforcement)."""

    __slots__ = ("name", "description", "input_schema", "scopes",
                 "handler", "examples")

    def __init__(self, name, description, input_schema, scopes, handler,
                 examples=None):
        if not isinstance(name, str) or not name:
            raise ValueError("a tool needs a non-empty string name")
        if not isinstance(description, str) or len(description) < 10:
            raise ValueError(
                f"tool {name!r} needs a real description (>=10 chars)")
        if not isinstance(input_schema, dict):
            raise ValueError(f"tool {name!r} needs a dict input_schema")
        for s in tuple(scopes or ()):
            if s not in KNOWN_SCOPES:
                raise ValueError(
                    f"tool {name!r} declares unknown scope {s!r}")
        if not callable(handler):
            raise ValueError(f"tool {name!r} needs a callable handler")
        self.name = name
        self.description = description
        self.input_schema = dict(input_schema)
        self.scopes = tuple(scopes)
        self.handler = handler
        self.examples = tuple(examples or ())

    def definition(self):
        """The JSON-safe definition the surfaces list (MCP tools/list
        and GET /api/assistant/tools return exactly this shape)."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "scopes": list(self.scopes),
            "examples": list(self.examples),
        }


class ToolRegistry:
    """The closed set of tools. Duplicate names are refused (a silent
    override would let one handler impersonate another tool's audit
    trail); an unknown name is a ToolError, never a KeyError."""

    def __init__(self):
        self._tools = {}

    def register(self, tool):
        if not isinstance(tool, Tool):
            raise ValueError("register() takes a Tool instance")
        if tool.name in self._tools:
            raise ValueError(
                f"tool {tool.name!r} is already registered - the "
                "registry is closed, override is refused")
        self._tools[tool.name] = tool
        return tool

    def get(self, name):
        tool = self._tools.get(str(name))
        if tool is None:
            raise ToolError(
                f"unknown tool {name!r} - available: {self.names()}")
        return tool

    def names(self):
        return tuple(self._tools)

    def list(self):
        return [t.definition() for t in self._tools.values()]

    def call(self, name, arguments, grants):
        """The ONE guarded dispatch path: lookup -> scope check ->
        argument guard -> handler. Used by the assistant; the MCP
        server performs the same steps itself so its error mapping
        stays protocol-level (they share the same components)."""
        tool = self.get(name)
        from .permissions import check_scopes  # local: no cycle risk
        check_scopes(tool.scopes, grants)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ToolError(
                f"tool {name!r} takes an arguments object, not "
                f"{type(arguments).__name__!r}")
        return tool.handler(arguments)


# ----------------------------------------------------------------------
# argument guards (shared by the strategy tools)
# ----------------------------------------------------------------------
def _strategy_doc_argument(arguments):
    """Extract the ``strategy`` document from tool arguments. The
    document is the SAME object the /api/strategy/* routes accept."""
    doc = arguments.get("strategy")
    if not isinstance(doc, dict):
        raise ToolError(
            "the 'strategy' argument must be the strategy document "
            "as an object (schema sb/1)", details={
                "expected": "object",
                "got": type(doc).__name__,
            })
    return doc


def _bars_argument(arguments, default=500, lo=100, hi=5000):
    """The research window - the SAME strict bounds the API route
    enforces (refused with the range, never clamped)."""
    bars = arguments.get("bars", default)
    if isinstance(bars, bool) or not isinstance(bars, int) \
            or not lo <= bars <= hi:
        raise ToolError(
            f"bars must be an integer between {lo} and {hi}",
            details={"got": bars, "range": [lo, hi]})
    return bars


def build_default_registry(engine, paper=None, live_demo=None,
                           config=None):
    """Build the closed default toolset over the engine's own
    contracts. ``paper``/``live_demo`` may be None (the layer is
    disabled) - the corresponding tools still register, but answer
    with a LOUD ToolError pointing at the config, so the surface can
    never present a disabled layer as an empty success."""
    registry = ToolRegistry()

    # ------------------------------------------------------- engine
    registry.register(Tool(
        "engine.state",
        "The full engine snapshot - cycle, per-symbol candles and "
        "last prices, portfolio positions, queued orders, risk state "
        "(the same object GET /api/state returns).",
        {"type": "object", "properties": {}, "additionalProperties":
         False},
        ("read:state",),
        lambda arguments: engine.snapshot(),
        examples=["what is the engine state?",
                  "show me the current snapshot"]))

    registry.register(Tool(
        "engine.health",
        "The derived engine health - status (healthy / degraded / "
        "critical), reason codes and whether entries are allowed.",
        {"type": "object", "properties": {}, "additionalProperties":
         False},
        ("read:state",),
        lambda arguments: engine.health_status(),
        examples=["is the engine healthy?",
                  "why are entries blocked?"]))

    # ------------------------------------------------------- paper
    def _paper():
        if paper is None:
            raise ToolError(
                "the paper layer is disabled - set config 'paper'."
                "enabled' = true and restart",
                details={"layer": "paper", "enabled": False})
        return paper

    def _paper_state(arguments):
        return _paper().state()

    registry.register(Tool(
        "paper.state",
        "The isolated paper account's state - cash, equity, "
        "drawdown, open positions, recent orders, kill switch, "
        "session budgets (virtual only; the same object GET "
        "/api/paper/state returns).",
        {"type": "object", "properties": {}, "additionalProperties":
         False},
        ("read:paper",),
        _paper_state,
        examples=["how is the paper account doing?",
                  "paper equity and drawdown"]))

    def _paper_audit(arguments):
        b = _paper()
        last = arguments.get("last", 20)
        if isinstance(last, bool) or not isinstance(last, int) \
                or not 1 <= last <= 500:
            raise ToolError("last must be an integer between 1 and 500",
                            details={"got": last, "range": [1, 500]})
        events = b.export_audit()
        return {"events": events[-last:],
                "total": len(events),
                "returned": min(last, len(events))}

    registry.register(Tool(
        "paper.audit",
        "The paper account's audit trail (the newest events first "
        "returned last) - every submit, fill, stop and refusal the "
        "broker recorded.",
        {"type": "object",
         "properties": {"last": {"type": "integer", "minimum": 1,
                                "maximum": 500, "default": 20}},
         "additionalProperties": False},
        ("read:audit",),
        _paper_audit,
        examples=["show me the paper audit trail",
                  "last 50 audit events"]))

    # -------------------------------------------------- live demo
    def _live_demo_state(arguments):
        if live_demo is None:
            raise ToolError(
                "the live-demo layer is disabled - set config "
                "'live_demo'.enabled' = true and restart (demo-scoped "
                "endpoints only; real trading stays gated off)",
                details={"layer": "live_demo", "enabled": False})
        return live_demo.state()

    registry.register(Tool(
        "live_demo.state",
        "The demo execution adapter's state - account, open orders, "
        "kill switch (DEMO-scoped only: no real broker transport "
        "exists in this build).",
        {"type": "object", "properties": {}, "additionalProperties":
         False},
        ("read:live_demo",),
        _live_demo_state,
        examples=["demo adapter state",
                  "what is open on the demo broker?"]))

    # --------------------------------------------------- strategy
    def _strategy_validate(arguments):
        from strategy import validate_strategy
        doc = _strategy_doc_argument(arguments)
        # a validation refusal is a RESULT - the report IS the answer
        # (the same contract as POST /api/strategy/validate)
        return validate_strategy(doc, engine_config=engine.config)

    registry.register(Tool(
        "strategy.validate",
        "Validate a strategy document (schema sb/1) WITHOUT compiling "
        "it. Returns the full report - valid, errors, warnings, "
        "fingerprint, warmup. An invalid document is a RESULT here, "
        "not an error.",
        {"type": "object",
         "properties": {"strategy": {"type": "object"}},
         "required": ["strategy"], "additionalProperties": False},
        ("read:strategy",),
        _strategy_validate,
        examples=["validate this strategy: {...}"]))

    def _strategy_compile(arguments):
        from strategy import StrategyValidationError, compile_strategy
        doc = _strategy_doc_argument(arguments)
        try:
            compiled = compile_strategy(doc, engine_config=engine.config)
        except StrategyValidationError as exc:
            # the API contract: compilation refusal carries the FULL
            # report in the detail - a partial compilation of a
            # broken document must never exist
            raise ToolError(
                f"the strategy document has "
                f"{len(exc.report['errors'])} error(s) - see details",
                details={"errors": exc.report["errors"],
                         "warnings": exc.report["warnings"]}) from exc
        return compiled.describe()

    registry.register(Tool(
        "strategy.compile",
        "Validate + compile a strategy document into its executable "
        "form - fingerprint, warmup, indicators, rules (pure: no "
        "capital, no account, nothing deployed).",
        {"type": "object",
         "properties": {"strategy": {"type": "object"}},
         "required": ["strategy"], "additionalProperties": False},
        ("read:strategy",),
        _strategy_compile,
        examples=["compile this strategy: {...}"]))

    def _strategy_research(arguments):
        from strategy import (StrategyValidationError, compile_strategy,
                              run_strategy_research)
        doc = _strategy_doc_argument(arguments)
        bars = _bars_argument(arguments)
        try:
            compiled = compile_strategy(doc, engine_config=engine.config)
        except StrategyValidationError as exc:
            raise ToolError(
                f"the strategy document has "
                f"{len(exc.report['errors'])} error(s) - see details",
                details={"errors": exc.report["errors"],
                         "warnings": exc.report["warnings"]}) from exc
        try:
            return run_strategy_research(compiled, engine, bars=bars)
        except ValueError as exc:
            raise ToolError(f"research refused: {exc}") from exc
        except RuntimeError as exc:
            raise ToolError(f"research failed: {exc}") from exc

    registry.register(Tool(
        "strategy.research",
        "Replay a strategy over history - isolated, deterministic, "
        "next-open fills, the lab's full cost discipline, the honest "
        "verdict (in-sample only). Read-only: nothing is deployed.",
        {"type": "object",
         "properties": {"strategy": {"type": "object"},
                        "bars": {"type": "integer", "minimum": 100,
                                 "maximum": 5000, "default": 500}},
         "required": ["strategy"], "additionalProperties": False},
        ("read:strategy",),
        _strategy_research,
        examples=["research this strategy over 800 bars: {...}"]))

    return registry
