"""Canonical lane state codes, aliases, labels, and the shared usage string.

Kept dependency-free so both `state` and the CLI/command layers can resolve
states without importing the board's I/O surface. `state` re-exports these
names for backward compatibility.
"""

TERMINAL_STATES = frozenset({"d", "e", "x"})

STATES = {
    "q": "q", "queued": "q",
    "b": "b", "briefing": "b",
    "w": "w", "ready": "w", "brief-ready": "w", "waiting": "w",
    "r": "r", "running": "r", "impl": "r", "implementing": "r",
    "a": "a", "audit": "a", "auditing": "a", "review": "a", "reviewing": "a",
    "v": "v", "revising": "v", "rev": "v",
    "d": "d", "done": "d",
    "x": "x", "failed": "x", "fail": "x",
    "e": "e", "merged": "e",
}

LABELS = {
    "q": "queued", "b": "briefing", "w": "brief-ready", "r": "implementing",
    "a": "reviewing", "v": "revising", "d": "done", "x": "failed", "e": "merged",
}

STATE_CODES = ("q", "b", "w", "r", "a", "v", "d", "x", "e")
STATE_USAGE = " ".join(STATE_CODES)


def resolve(raw):
    """Return the canonical code for an alias, or None when unknown."""
    if not isinstance(raw, str):
        return None
    return STATES.get(raw.lower())
