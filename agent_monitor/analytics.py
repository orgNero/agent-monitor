"""Shared read-only analytics helpers for `board compare` (EX-IDEA-020) and
`board stats` (EX-IDEA-021).

Pure functions over batch documents and lane history: event classification,
state intervals, lane flow, token rollups, durations and percentiles. Nothing
here locks, saves, indexes, binds, or creates directories.
"""
import math
import re
import time

from . import pricing, state

UNIT_MS = {"s": 1000, "m": 60000, "h": 3600000, "d": 86400000, "w": 604800000}
DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
STAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
)


def parse_when(raw, flag, now):
    """Epoch-ms for a duration or local ISO stamp; `None` for literal `all`."""
    text = (raw or "").strip()
    if text == "all":
        return None
    match = DURATION_RE.match(text)
    if match:
        return now - int(match.group(1)) * UNIT_MS[match.group(2)]
    for stamp in STAMP_FORMATS:
        try:
            parsed = time.strptime(text, stamp)
        except ValueError:
            continue
        return int(time.mktime((parsed.tm_year, parsed.tm_mon, parsed.tm_mday,
                                parsed.tm_hour, parsed.tm_min, parsed.tm_sec,
                                0, 0, -1)) * 1000)
    state.die(f"{flag} needs a duration (24h, 90m, 7d) or an ISO timestamp, got {raw!r}")


def event_type(ev):
    """`type` (EX-IDEA-011) else `kind` (legacy writers) else `transition`."""
    if not isinstance(ev, dict):
        return "transition"
    return ev.get("type") or ev.get("kind") or "transition"


def is_pulse(ev):
    return event_type(ev) == "pulse"


def _at_value(ev):
    at = ev.get("at")
    return at if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def _ms_value(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def state_intervals(history, now, since=None, until=None):
    """Measured state intervals from lane history; pulses never count.

    Rows are sorted ascending; pulses are dropped before pairing. Duration is
    a non-bool `int` `duration_ms` (next row first, digest convention) or the
    forward `next.at - at` gap. The last row stays open unless terminal, in
    which case it produces no interval.
    """
    rows = []
    for ev in history or []:
        if not isinstance(ev, dict) or _at_value(ev) is None or is_pulse(ev):
            continue
        rows.append(ev)
    rows.sort(key=lambda ev: ev["at"])
    intervals = []
    for idx, row in enumerate(rows):
        raw = row.get("state")
        code = state.STATES.get(raw, raw)
        terminal = code in state.TERMINAL_STATES
        if idx + 1 < len(rows):
            nxt = rows[idx + 1]
            if _ms_value(nxt.get("duration_ms")):
                ms = nxt["duration_ms"]
            elif _ms_value(row.get("duration_ms")):
                ms = row["duration_ms"]
            else:
                ms = max(0, int(nxt["at"] - row["at"]))
            start_at, end_at, closed = row["at"], nxt["at"], True
        else:
            if terminal:
                continue
            start_at, end_at, closed = row["at"], now, False
            ms = max(0, int(now - row["at"]))
        if since is not None and start_at < since:
            continue
        if until is not None and start_at > until:
            continue
        intervals.append({
            "state": code, "start_at": start_at, "end_at": end_at,
            "ms": int(ms), "closed": closed, "terminal": terminal,
        })
    return intervals


def lane_flow(lane, now):
    """Current lane state plus its elapsed time and terminal flag."""
    raw = lane.get("state", "q")
    code = state.STATES.get(raw, raw)
    at = _at_value(lane)
    elapsed = max(0, int(now - at)) if at is not None else 0
    return {
        "state": code, "since": at, "elapsed_ms": elapsed,
        "terminal": code in state.TERMINAL_STATES,
    }


def usage_totals(doc):
    """`pricing.sum_usage` rollup plus `cache_pct`; `None` without usage."""
    totals = pricing.sum_usage(doc)
    if totals is None:
        return None
    payload = dict(totals)
    denom = int(totals.get("in") or 0) + int(totals.get("cache") or 0)
    cache = int(totals.get("cache") or 0)
    payload["cache_pct"] = round(100.0 * cache / denom, 1) if denom else None
    return payload


def elapsed_ms(doc, now):
    """Batch age: `max(last_activity_at, ts) - ts`, `0` without `ts`."""
    ts = doc.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return 0
    last = doc.get("last_activity_at")
    if not isinstance(last, (int, float)) or isinstance(last, bool):
        last = ts
    return max(0, int(max(last, ts) - ts))


def fmt_duration(ms):
    """`45s`, `12m`, `1h05m`; `—` for `None`/bool."""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return "—"
    total = max(0, int(ms)) // 1000
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def percentile(values, p):
    """Nearest-rank percentile; `None` for an empty list."""
    ordered = sorted(values)
    if not ordered:
        return None
    idx = math.ceil(p / 100.0 * len(ordered)) - 1
    return ordered[min(max(idx, 0), len(ordered) - 1)]


def summarize(intervals):
    """Per-state closed-interval summary in `state.LABELS` order."""
    grouped = {}
    for interval in intervals:
        if not interval.get("closed") or interval.get("terminal"):
            continue
        grouped.setdefault(interval.get("state"), []).append(int(interval.get("ms") or 0))
    summary = {}
    for code in state.LABELS:
        values = grouped.get(code)
        if not values:
            continue
        total = sum(values)
        summary[code] = {
            "count": len(values),
            "total_ms": total,
            "mean_ms": int(total / len(values)),
            "median_ms": round(percentile(values, 50), 1),
            "p90_ms": round(percentile(values, 90), 1),
        }
    return summary
