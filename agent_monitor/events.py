"""Structured lane-history events: one append helper for every writer (EX-IDEA-011).

Dependency-free on purpose: `state`, `commands`, `cli`, `telemetry`, `verify` and
`retry` all import this module, so it must not import any `agent_monitor` module.
"""


def _anchor_at(history):
    """`at` of the last non-pulse event (legacy events carry only `kind`)."""
    for ev in reversed(history or []):
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "pulse" or ev.get("kind") == "pulse":
            continue
        at = ev.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            return at
    return None


def append_event(lane, now, ts_str, *, type, actor="lead", kind=None, **extra):
    """Append one structured event and return it (never mutates earlier events)."""
    ev = {"at": now, "t": ts_str, "type": type, "actor": actor}
    if kind is not None:
        ev["kind"] = kind
    ev["state"] = extra.pop("state", lane.get("state", ""))
    ev.update(extra)
    prev_at = _anchor_at(lane.get("history"))
    if prev_at is not None:
        ev["duration_ms"] = max(0, int(now - prev_at))
    lane.setdefault("history", []).append(ev)
    return ev
