"""`board stats`: read-only cycle-time analytics over recorded lane history.

Aggregates closed state intervals into mean/median/p90 per state, reports lane
throughput, stuck lanes/intervals at the shared threshold, and a separate
`elapsed so far` bucket for unfinished lanes. The command only reads through
`state.iter_batches` / `state._batch_doc`; it never locks, saves, binds,
indexes, or creates directories.
"""
import json
import os
import time

from . import analytics, modes, state

USAGE = "[--since V] [--until V] [--json]"
DAY_MS = 86_400_000
TRANSITIONS = ("transition", "init", "retry")


def _fmt_ts(ms):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ms) / 1000))


def _latest_at(lane, code, since, until):
    """Newest transition into `code` inside the window, or `None`."""
    latest = None
    for ev in lane.get("history") or []:
        if not isinstance(ev, dict) or ev.get("state") != code:
            continue
        if analytics.event_type(ev) not in TRANSITIONS:
            continue
        at = ev.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            continue
        if since is not None and at < since:
            continue
        if until is not None and at > until:
            continue
        if latest is None or at > latest:
            latest = at
    return latest


def _batch_stats(bid, doc, now, since, until, threshold):
    lanes = sorted((lane for lane in doc.get("lanes") or [] if isinstance(lane, dict)),
                   key=lambda lane: lane.get("id", ""))
    intervals = []
    elapsed = {}
    open_stuck = 0
    completed = failed = 0
    for lane in lanes:
        lid = lane.get("id", "")
        intervals.extend(analytics.state_intervals(lane.get("history") or [], now, since, until))
        flow = analytics.lane_flow(lane, now)
        if not flow["terminal"]:
            elapsed[f"{bid}/{lid}"] = {"state": flow["state"],
                                       "entered_at": flow["since"],
                                       "elapsed_ms": flow["elapsed_ms"]}
            if flow["elapsed_ms"] >= threshold:
                open_stuck += 1
        if _latest_at(lane, "d", since, until) is not None:
            completed += 1
        if _latest_at(lane, "x", since, until) is not None:
            failed += 1
    row = {
        "batch": bid, "kind": doc.get("kind") or "team", "done": bool(doc.get("done")),
        "lanes": len(lanes), "states": analytics.summarize(intervals),
        "stuck": {
            "open": open_stuck,
            "intervals": sum(1 for iv in intervals
                             if iv["closed"] and not iv["terminal"] and iv["ms"] >= threshold),
        },
    }
    return row, intervals, elapsed, completed, failed


def _collect(batch_filter):
    """Selected batches, sorted by id; `BOARD_BATCH` pins exactly one."""
    if batch_filter:
        doc = state._batch_doc(batch_filter)
        if doc is None:
            state.die(f"unknown batch {batch_filter!r}; run `board check` to list batches")
        return [(batch_filter, doc)]
    return sorted(state.iter_batches(), key=lambda pair: pair[0])


def _earliest(doc):
    """First recorded timestamp in a batch: its `ts` floored by history events.

    `ts` is bumped on every save, so the earliest history row (not the last-save
    stamp) marks the real batch start for the default `all` window.
    """
    stamps = []
    ts = doc.get("ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        stamps.append(ts)
    for lane in doc.get("lanes") or []:
        if not isinstance(lane, dict):
            continue
        for ev in lane.get("history") or []:
            at = ev.get("at") if isinstance(ev, dict) else None
            if isinstance(at, (int, float)) and not isinstance(at, bool):
                stamps.append(at)
    return min(stamps) if stamps else 0


def _since_floor(pairs):
    return min((_earliest(doc) for _bid, doc in pairs), default=0)


def _model(pairs, now, since, until, since_arg, until_arg, batch_filter):
    """Full stats payload; pure given `pairs` and the clock parts."""
    if since is None:
        since = _since_floor(pairs)
    window = max(0, until - since)
    threshold = int(state.THRESHOLDS["stuck_ms"])
    rows, intervals, elapsed = [], [], {}
    completed = failed = lanes_total = 0
    for bid, doc in pairs:
        row, batch_intervals, flows, done, broke = _batch_stats(
            bid, doc, now, since, until, threshold)
        rows.append(row)
        intervals.extend(batch_intervals)
        elapsed.update(flows)
        completed += done
        failed += broke
        lanes_total += row["lanes"]
    closed = [iv for iv in intervals if iv["closed"] and not iv["terminal"]]
    days = max(window, DAY_MS) / DAY_MS
    return {
        "schema_version": modes.SCHEMA_VERSION, "command": "stats", "now": now,
        "since": since, "until": until, "since_arg": since_arg, "until_arg": until_arg,
        "window_ms": window, "batch_filter": batch_filter,
        "counts": {
            "batches": len(pairs), "lanes": lanes_total,
            "closed_intervals": len(closed), "open_intervals": len(elapsed),
            "completed": completed, "failed": failed,
        },
        "states": analytics.summarize(closed),
        "elapsed_so_far": elapsed,
        "throughput": {"completed": completed, "failed": failed, "days": days,
                       "per_day": round(completed / days, 2)},
        "stuck": {"threshold_ms": threshold,
                  "open": sum(row["stuck"]["open"] for row in rows),
                  "intervals": sum(1 for iv in closed if iv["ms"] >= threshold)},
        "batches": rows,
    }


def _render(payload):
    print(f"# Cycle-Time Analytics {_fmt_ts(payload['since'])} -> {_fmt_ts(payload['until'])} "
          f"({analytics.fmt_duration(payload['window_ms'])} window)")
    print()
    print("## Per-state (closed intervals)")
    states = payload["states"]
    if not states:
        print("_No completed state intervals in this window._")
    else:
        print("state | n | total | mean | median | p90")
        for code, row in states.items():
            print(f"{state.LABELS.get(code, code)} | {row['count']} | "
                  f"{analytics.fmt_duration(row['total_ms'])} | "
                  f"{analytics.fmt_duration(row['mean_ms'])} | "
                  f"{analytics.fmt_duration(row['median_ms'])} | "
                  f"{analytics.fmt_duration(row['p90_ms'])}")
    print()
    throughput = payload["throughput"]
    print("## Throughput")
    print(f"completed {throughput['completed']} | failed {throughput['failed']} | "
          f"{throughput['days']:.2f} day(s) | {throughput['per_day']} completed/day")
    print()
    stuck = payload["stuck"]
    print(f"## Stuck (>= {analytics.fmt_duration(stuck['threshold_ms'])})")
    print(f"open {stuck['open']} lane(s) | {stuck['intervals']} closed interval(s)")
    print()
    print("## Elapsed so far (unfinished)")
    elapsed = payload["elapsed_so_far"]
    if not elapsed:
        print("_No unfinished lanes._")
    else:
        for key, row in elapsed.items():
            print(f"{key} | {state.LABELS.get(row['state'], row['state'])} | "
                  f"{analytics.fmt_duration(row['elapsed_ms'])}")


def cmd_stats(a):
    """Render a windowed cycle-time report; `--json` is stripped by `modes.extract`."""
    since_arg, until_arg = "all", ""
    i = 0
    while i < len(a):
        tok = a[i]
        if tok in ("--since", "--until"):
            if i + 1 >= len(a):
                state.die(f"{tok} needs a value")
            if tok == "--since":
                since_arg = a[i + 1]
            else:
                until_arg = a[i + 1]
            i += 2
        else:
            state.die(f"unknown stats flag {tok!r}; use {USAGE}")

    now = int(time.time() * 1000)
    since = analytics.parse_when(since_arg, "--since", now) if since_arg.strip() else None
    if until_arg:
        until = analytics.parse_when(until_arg, "--until", now)
        if until is None:
            state.die("--until needs a duration (24h, 90m, 7d) or an ISO timestamp, got 'all'")
    else:
        until = now
    batch_filter = os.environ.get("BOARD_BATCH", "")
    pairs = _collect(batch_filter)
    if since is None:
        since = _since_floor(pairs)
    if until <= since:
        state.die("--until must be after --since")

    payload = _model(pairs, now, since, until, since_arg, until_arg, batch_filter)
    if modes.json_mode():
        print(json.dumps(payload, sort_keys=True))
        return
    _render(payload)
