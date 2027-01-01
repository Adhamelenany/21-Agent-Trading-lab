"""The AI Assistant core (v1.9, feature 4): a deterministic,
permissioned, auditable front-end over the closed tool registry.

What "AI assistant" means in THIS build - and what it deliberately
does not mean:

- DETERMINISTIC: a small rule-based intent router maps a natural
  language utterance to AT MOST one registry tool. No model calls,
  no network, no eval, no prompt injection surface - the same text
  always routes to the same tool, and nothing outside the registry
  is ever reachable. Creativity is not a feature here; auditability
  is.
- PERMISSIONED: the assistant runs with an explicit GRANTED scope
  subset. A routed tool whose scopes are not granted is a loud
  refusal naming the missing scopes - never a silent skip, never a
  quiet downgrade.
- AUDITABLE: EVERY operation - success, refusal, error - is
  appended to the operation log (state/assistant_operations.jsonl,
  the same log the MCP server writes through this same ``_log``).
  An unlogged assistant action cannot exist by construction.
- READ-ONLY: the registry has no write tools at all (see
  registry.py). The assistant can answer questions; it cannot move
  capital, flip a switch, or deploy anything.

Structured arguments (the strategy document, the research window,
the audit tail length) arrive in ``arguments`` - the router's job is
tool SELECTION, not argument scraping out of prose (a document
pasted into a chat message would be silently truncated or mangled
by naive extraction; the structured field is the honest channel).
"""
from __future__ import annotations

import json
import os
import threading
import uuid

from .permissions import (DEFAULT_GRANTS, PermissionDenied, check_scopes,
                          validate_grants)
from .registry import ToolError, build_default_registry

# the router's input bound - a chat utterance is not a document
# transport; oversized text is refused, not truncated
MAX_TEXT_CHARS = 2000

# the operation log bound per record: a tool result can be large
# (a snapshot with candles); the log keeps the routing facts and a
# bounded result digest, never the full payload
_MAX_LOGGED_RESULT_CHARS = 2000


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _bounded(value, limit=_MAX_LOGGED_RESULT_CHARS):
    """A JSON-safe, size-bounded digest of a tool result for the
    operation log. The full result is returned to the caller; the
    LOG records what was answered, not a copy of everything. The
    bound is on the SERIALIZED form (escaping can inflate a preview
    well past its raw length, so the record itself is what gets
    bounded, iteratively)."""
    try:
        text = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):          # not JSON-safe at all
        return {"logged": False,
                "reason": "result_not_json_safe"}
    if len(text) <= limit:
        return json.loads(text)
    preview = text[:limit]
    while len(preview) > limit // 2:
        digest = {"logged": True, "truncated": True,
                  "chars": len(text), "preview": preview}
        if len(json.dumps(digest, ensure_ascii=False)) <= limit:
            return digest
        preview = preview[:max(0, len(preview) - 256)]
    return {"logged": True, "truncated": True, "chars": len(text),
            "preview": text[:limit // 2]}


class IntentRouter:
    """The deterministic utterance -> tool matcher.

    An ORDERED rule table: the first rule whose keyword set matches
    the text wins. Rules are specific-before-generic (paper before
    engine, demo before paper, audit before state). An utterance no
    rule matches gets a helpful refusal listing the tools - the
    router never guesses. Keywords are matched on lowercased text
    (substring, word-boundary-insensitive - a keyword like "demo"
    matching "demoted" is harmless: the worst case is a refusal that
    lists the tools).
    """

    # (keywords: all-lowercase, tool name) - order is the contract
    RULES = (
        (("audit", "audit trail"), "paper.audit"),
        (("paper",), "paper.state"),
        (("demo", "live demo", "live-demo"), "live_demo.state"),
        (("health", "healthy", "degraded", "critical"), "engine.health"),
        (("validate", "check this strategy", "valid?"), "strategy.validate"),
        (("compile",), "strategy.compile"),
        (("research", "replay", "backtest this strategy"), "strategy.research"),
        (("state", "status", "snapshot", "engine"), "engine.state"),
    )

    @classmethod
    def match(cls, text, registry):
        """Return (tool_name, reason) where reason documents WHICH
        rule matched (audit evidence), or (None, None) when nothing
        matched. Unknown-to-the-registry names are impossible - the
        table's tool names are validated at match time against the
        SAME registry the assistant dispatches through."""
        lowered = " ".join(str(text).lower().split())
        for keywords, tool_name in cls.RULES:
            for kw in keywords:
                if kw in lowered:
                    if tool_name not in registry.names():
                        # a rule pointing outside the closed registry
                        # is a configuration bug - refuse loudly
                        return None, f"rule_mismatch:{tool_name}"
                    return tool_name, f"rule:{kw!r}"
        return None, None

    @classmethod
    def help(cls, registry):
        """The deterministic help answer: the tool list with one
        example each. This is the refusal payload for unmatched
        utterances - helpful without being creative."""
        return {"tools": registry.list(),
                "hint": ("ask about: the engine state or health, the "
                         "paper account or its audit trail, the demo "
                         "adapter, or validate/compile/research a "
                         "strategy (pass the document in the "
                         "'strategy' argument)")}


class TradingAssistant:
    """One assistant over one engine, one paper broker, one demo
    adapter: a closed registry, a granted scope subset and an
    append-only operation log."""

    def __init__(self, engine, paper=None, live_demo=None,
                 *, grants=DEFAULT_GRANTS, log_path=None):
        self.engine = engine
        self.paper = paper
        self.live_demo = live_demo
        self.grants = validate_grants(grants)
        self.registry = build_default_registry(
            engine, paper, live_demo, config=engine.config)
        self.log_path = log_path
        self._log_lock = threading.Lock()
        self.operations_logged = 0

    # ------------------------------------------------------------ log
    def _log(self, record):
        """Append one operation record to the JSONL log. Never
        raises: a broken log path degrades AUDITING, it must never
        degrade answering (the failure is counted and visible in
        ``self.log_errors``). The MCP server calls this same method
        for its own protocol events."""
        rec = dict(record)
        rec.setdefault("ts", _now_iso())
        rec.setdefault("session_id", "assistant")
        rec.setdefault("input_kind", "text")
        rec.setdefault("text", "")
        rec.setdefault("intent", "")
        rec.setdefault("outcome", "unknown")
        line = json.dumps(rec, default=str, ensure_ascii=False)
        try:
            with self._log_lock:
                if self.log_path:
                    parent = os.path.dirname(self.log_path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(self.log_path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                self.operations_logged += 1
        except OSError:
            self.log_errors = getattr(self, "log_errors", 0) + 1
        return rec

    def read_log(self, last=None):
        """Read back the operation log (newest last). The log is the
        assistant's own record of what it did - reading it back is
        how the audit is verified."""
        if not self.log_path or not os.path.exists(self.log_path):
            return []
        with self._log_lock:
            with open(self.log_path, "r", encoding="utf-8") as fh:
                lines = [ln for ln in fh.read().splitlines() if ln.strip()]
        records = []
        for ln in lines:
            try:
                records.append(json.loads(ln))
            except ValueError:
                continue          # a corrupt line never breaks the read
        if last is not None:
            records = records[-int(last):]
        return records

    # --------------------------------------------------------- handle
    def handle(self, text, arguments=None, session_id=None):
        """Route one utterance. Returns a JSON-safe record:

            {"ok": True,  "tool": ..., "result": ...}
            {"ok": False, "tool": ..., "refusal": {...}}

        Refusals are RESULTS here (the assistant's whole job is to
        say no clearly): unknown intent, ungranted scope, refused
        arguments, a failed tool. Only a caller-side bug (non-string
        text, oversized text) raises ValueError."""
        if not isinstance(text, str):
            raise ValueError("the utterance must be a string")
        if not text.strip():
            raise ValueError("the utterance must not be empty")
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(
                f"the utterance exceeds {MAX_TEXT_CHARS} chars - pass "
                "structured data in 'arguments', not in the text")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("arguments must be an object or null")
        session = session_id or ("s-" + uuid.uuid4().hex[:12])

        tool_name, reason = IntentRouter.match(text, self.registry)
        if tool_name is None:
            refusal = {"code": "unknown_intent",
                       "message": ("no tool matches this utterance - "
                                   "here is what I can do"),
                       "help": IntentRouter.help(self.registry)}
            self._log({"session_id": session, "text": text,
                       "intent": "none", "outcome": "unknown_intent"})
            return {"ok": False, "tool": None, "refusal": refusal}

        try:
            tool = self.registry.get(tool_name)
        except ToolError as exc:               # closed-registry mismatch
            self._log({"session_id": session, "text": text,
                       "intent": tool_name, "outcome": "unknown_tool"})
            return {"ok": False, "tool": tool_name,
                    "refusal": {"code": "unknown_tool",
                                "message": str(exc)}}

        try:
            check_scopes(tool.scopes, self.grants)
        except PermissionDenied as exc:
            self._log({"session_id": session, "text": text,
                       "intent": tool_name, "outcome": "scope_denied",
                       "missing": list(exc.missing)})
            return {"ok": False, "tool": tool_name,
                    "refusal": {"code": "scope_denied",
                                "message": str(exc),
                                "missing": list(exc.missing),
                                "granted": list(self.grants)}}

        try:
            result = tool.handler(dict(arguments or {}))
        except ToolError as exc:
            self._log({"session_id": session, "text": text,
                       "intent": tool_name, "outcome": "tool_refused",
                       "error": str(exc)})
            refusal = {"code": "tool_refused", "message": str(exc)}
            if exc.details:
                refusal["details"] = exc.details
            return {"ok": False, "tool": tool_name, "refusal": refusal}

        self._log({"session_id": session, "text": text,
                   "intent": tool_name, "outcome": "ok",
                   "routed_by": reason,
                   "result_digest": _bounded(result)})
        return {"ok": True, "tool": tool_name, "result": result,
                "routed_by": reason}
