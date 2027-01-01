"""The assistant's permission model (v1.9, feature 4).

Every tool in the registry declares the scopes it REQUIRES; every
assistant instance (and every MCP server built on one) runs with an
explicitly GRANTED subset. A tool whose scopes are not granted is a
LOUD refusal, never a silent skip and never a silent downgrade to a
less privileged variant - the caller learns exactly what is missing.

The scope set is CLOSED and versioned with the registry: an unknown
scope in a config file is a startup refusal (a typo must never look
like a granted permission). Scopes are additive read grants only -
this build has NO write scopes at all: the assistant's toolset is
read-only over the engine's own contracts (state, paper account,
audit trail, demo adapter, strategy validation/compile/research).
Nothing that moves capital - real OR paper - is reachable through
the assistant.
"""
from __future__ import annotations

# The closed scope catalogue. ``read:audit`` is separate from
# ``read:paper`` because the audit trail is the account's history of
# record - reading it is a distinct privilege from reading live state.
KNOWN_SCOPES = (
    "read:state",       # engine snapshot + health
    "read:paper",       # the isolated paper account's live state
    "read:audit",       # the paper account's audit trail
    "read:strategy",    # validate / compile / research (pure, no capital)
    "read:live_demo",   # the demo adapter's state (demo-scoped only)
)

# The conservative default: everything read-only over live state and
# the pure strategy path, but NOT the audit trail and NOT the demo
# adapter (those stay opt-in grants).
DEFAULT_GRANTS = ("read:state", "read:paper", "read:strategy")


class PermissionDenied(Exception):
    """A tool was requested whose scopes are not granted. ``missing``
    is the tuple of required-but-not-granted scopes - the refusal says
    exactly what the operator would have to grant, never more."""

    def __init__(self, missing):
        self.missing = tuple(missing or ())
        if not self.missing:
            raise ValueError(
                "PermissionDenied requires at least one missing scope")
        quoted = ", ".join(repr(s) for s in self.missing)
        super().__init__(
            f"permission denied - required scope(s) not granted: {quoted}")


def validate_grants(grants):
    """Normalise a grants iterable into a de-duplicated tuple. Refuses
    loudly on anything that is not a non-empty string of KNOWN scopes
    - an unknown scope is a config typo wearing a permission's
    clothes, and it must stop the server, not weaken it. ``None``
    means "the conservative default", the same value everywhere
    (the MCP server and the API wiring share this one code path)."""
    if grants is None:
        return DEFAULT_GRANTS
    if isinstance(grants, str) or not hasattr(grants, "__iter__"):
        raise ValueError(
            "grants must be an iterable of scope strings, not "
            f"{type(grants).__name__!r} - e.g. {list(DEFAULT_GRANTS)}")
    out = []
    for g in grants:
        if not isinstance(g, str) or not g.strip():
            raise ValueError(
                "every grant must be a non-empty scope string - "
                f"got {g!r}")
        if g not in KNOWN_SCOPES:
            raise ValueError(
                f"unknown scope {g!r} - known scopes: {list(KNOWN_SCOPES)}")
        if g not in out:               # de-duplicate, keep order
            out.append(g)
    if not out:
        raise ValueError(
            "an empty grant set is not a permission state - grant at "
            f"least one scope (default: {list(DEFAULT_GRANTS)})")
    return tuple(out)


def check_scopes(required, granted):
    """Raise PermissionDenied unless every scope in ``required`` is in
    ``granted``. Pure check - no grant mutation, no partial pass."""
    missing = [s for s in tuple(required or ()) if s not in tuple(granted)]
    if missing:
        raise PermissionDenied(missing)
