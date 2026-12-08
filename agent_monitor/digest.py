"""`board digest`: strictly read-only standup / retro rollup of recorded history.

Renders a time window of batch state, lane history, decisions and notes as
standup or retro markdown, or one JSON line. The command never locks, saves,
binds, indexes, or creates directories: it only reads via `state.iter_batches`,
`state._batch_doc`, and `state.status_path` (the same primitives `show`/`check`
use), so `batches.json` and every `status.json` mtime stay untouched.
"""
import json
import os
import re
import time

from . import modes, state

USAGE = "[--since V] [--until V] [--format standup|retro] [--all] [--json]"
FORMATS = ("standup", "retro")
UNIT_MS = {"s": 1000, "m": 60000, "h": 3600000, "d": 86400000, "w": 604800000}
DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
STAMP_FORMATS = (
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
)


def _fmt_tokens(n):
    n = int(n or 0)
    if n < 1000:
        return str(n)
    return f"{n / 1000:.1f}k" if n < 1000000 else f"{n / 1000000:.1f}M"


def _fmt_age(ms):
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return ""
    m = int(ms) // 60000
    if m < 1:
        return "0m"
    return f"{m}m" if m < 60 else f"{m // 60}h{m % 60:02d}m"


def _fmt_ts(ms):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ms) / 1000))


def _hm(ms):
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return "?"
    return time.strftime("%H:%M", time.localtime(int(ms) / 1000))


def _clean(value):
    return " ".join(str(value or "").split())


def _when(raw, flag, now):
    text = (raw or "").strip()
    match = DURATION_RE.match(text)
    if match:
        return now - int(match.group(1)) * UNIT_MS[match.group(2)]
    for stamp in STAMP_FORMATS:
        try:
            p = time.strptime(text, stamp)
        except ValueError:
            continue
        return int(time.mktime((p.tm_year, p.tm_mon, p.tm_mday, p.tm_hour,
                                p.tm_min, p.tm_sec, 0, 0, -1)) * 1000)
    state.die(f"{flag} needs a duration (24h, 90m, 7d) or an ISO timestamp, got {raw!r}")


def _anchor(t, doc_ts):
    """Anchor a stored `HH:MM[:SS]` to the local date of the batch, with rollover."""
    if not isinstance(t, str):
        return None
    text = t.strip()
    try:
        p = time.strptime(text, "%H:%M:%S" if text.count(":") == 2 else "%H:%M")
    except ValueError:
        return None
    has_ts = isinstance(doc_ts, (int, float)) and not isinstance(doc_ts, bool) and doc_ts
    ref = time.localtime(doc_ts / 1000) if has_ts else time.localtime()
    ms = int(time.mktime((ref.tm_year, ref.tm_mon, ref.tm_mday, p.tm_hour,
                          p.tm_min, p.tm_sec, 0, 0, -1)) * 1000)
    if has_ts and ms < doc_ts - 12 * 3600 * 1000:
        ms += 24 * 3600 * 1000
    return ms


def _delta(rec, since, until):
    """Windowed token delta for one usage record (cumulative samples, else `at`)."""
    out = {"in": 0, "out": 0, "cache": 0, "reasoning": 0}
    if not isinstance(rec, dict):
        return out
    samples = [s for s in rec.get("samples") or []
               if isinstance(s, dict) and isinstance(s.get("at"), (int, float))]
    if samples:
        hi = [s for s in samples if s["at"] <= until]
        if not hi:
            return out
        base = [s for s in samples if s["at"] < since]
        ref = base[-1] if base else {}
        for key in ("in", "out"):
            out[key] = max(0, int(hi[-1].get(key) or 0) - int(ref.get(key) or 0))
        return out
    at = rec.get("at")
    if isinstance(at, (int, float)) and not isinstance(at, bool) and since <= at <= until:
        for key in out:
            out[key] = int(rec.get(key) or 0)
    return out


def _tokens(doc, since, until):
    total = {"in": 0, "out": 0, "cache": 0, "reasoning": 0}
    lanes = {}
    usage = doc.get("usage")
    for rec in (usage or {}).values() if isinstance(usage, dict) else []:
        delta = _delta(rec, since, until)
        for key in total:
            total[key] += delta[key]
        lane = (rec.get("lane") if isinstance(rec, dict) else "") or "LEAD"
        row = lanes.setdefault(lane, {"in": 0, "out": 0})
        row["in"] += delta["in"]
        row["out"] += delta["out"]
    return total, lanes


def _events(hist, since, until, now):
    """Stored history rows (newest first) with durations and collapsed pulses."""
    items = [ev for ev in hist or [] if isinstance(ev, dict)]
    rows = []
    for idx, ev in enumerate(items):
        row = dict(ev)
        if row.setdefault("kind", "transition") == "pulse":
            row["duration_ms"] = None
        else:
            dur = ev.get("duration_ms")
            if isinstance(dur, bool) or not isinstance(dur, int):
                at = ev.get("at")
                if not isinstance(at, (int, float)) or isinstance(at, bool):
                    dur = 0
                elif idx + 1 < len(items) and isinstance(items[idx + 1].get("at"), (int, float)):
                    dur = int(items[idx + 1]["at"] - at)
                else:
                    dur = int(now - at)
            row["duration_ms"] = int(dur)
        rows.append(row)
    merged = []
    for row in rows:
        if row.get("kind") == "pulse" and merged and merged[-1].get("kind") == "pulse":
            last = merged[-1]
            last.update(row)
            last.update({"duration_ms": None, "last_at": row.get("at"),
                         "count": last.get("count", 1) + 1})
        elif row.get("kind") == "pulse":
            pulse = dict(row)
            pulse.update({"count": 1, "first_at": row.get("at"),
                          "last_at": row.get("at"), "duration_ms": None})
            merged.append(pulse)
        else:
            merged.append(row)
    kept = [row for row in merged
            if isinstance(row.get("at"), (int, float)) and since <= row["at"] <= until]
    kept.sort(key=lambda row: row["at"], reverse=True)
    return kept


def _entries(entries, doc_ts, since, until):
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        row = dict(entry)
        at = _anchor(entry.get("t"), doc_ts)
        row["at"] = at
        if at is None or since <= at <= until:
            rows.append(row)
    return rows


def _batch_model(bid, doc, now, since, until):
    tokens, lane_tokens = _tokens(doc, since, until)
    done = bool(doc.get("done"))
    lanes = sorted((lane for lane in doc.get("lanes") or [] if isinstance(lane, dict)),
                   key=lambda lane: lane.get("id", ""))
    repos = state._effective_repos(doc)
    multi = len(repos) > 1 or any(lane.get("repo") for lane in lanes)
    out = []
    for lane in lanes:
        at = lane.get("at")
        in_state = max(0, int(now - at)) if isinstance(at, (int, float)) and not isinstance(at, bool) else None
        code = lane.get("state", "q")
        tok = lane_tokens.get(lane.get("id", ""), {"in": 0, "out": 0})
        out.append({
            "id": lane.get("id", ""), "items": lane.get("items", ""),
            "state": code, "label": state.LABELS.get(code, code),
            "repo": lane.get("repo", "") if multi else "",
            "brief": lane.get("brief", ""), "branch": lane.get("branch", ""),
            "worktree": lane.get("worktree", ""), "evidence": lane.get("evidence", ""),
            "note": lane.get("note", ""), "in_state_ms": in_state,
            "tokens": {"in": tok["in"], "out": tok["out"]},
            "events": _events(lane.get("history") or [], since, until, now),
        })
    return {
        "batch": bid, "kind": doc.get("kind") or "team", "title": doc.get("title") or "",
        "done": done, "stale": (not done) and not state.is_live_batch(doc, now),
        "repo": doc.get("repo") or "", "base": doc.get("base") or "",
        "repos": repos, "ts": doc.get("ts") or 0, "updated": doc.get("updated") or "",
        "tokens": tokens,
        "decisions": _entries(doc.get("decisions"), doc.get("ts"), since, until),
        "notes": _entries(doc.get("notes"), doc.get("ts"), since, until),
        "lanes": out,
    }


def _collect(now, since, until, batch_filter, include_all):
    pairs = []
    if batch_filter:
        doc = state._batch_doc(batch_filter)
        if doc is None:
            state.die(f"unknown batch {batch_filter!r}; run `board check` to list batches")
        pairs.append((batch_filter, doc))
    else:
        for bid, doc in state.iter_batches():
            if include_all or not doc.get("done"):
                pairs.append((bid, doc))
    return [_batch_model(bid, doc, now, since, until) for bid, doc in pairs]


def _counts(batches):
    tokens = {"in": 0, "out": 0}
    for batch in batches:
        tokens["in"] += batch["tokens"]["in"]
        tokens["out"] += batch["tokens"]["out"]
    return {
        "batches": len(batches),
        "lanes": sum(len(batch["lanes"]) for batch in batches),
        "events": sum(len(lane["events"]) for batch in batches for lane in batch["lanes"]),
        "decisions": sum(len(batch["decisions"]) for batch in batches),
        "notes": sum(len(batch["notes"]) for batch in batches),
        "tokens": tokens,
    }


def _heading(batch):
    status = "done" if batch["done"] else ("stale" if batch["stale"] else "active")
    repos = batch["repos"]
    if len(repos) > 1:
        where = ", ".join(f"{name} @ {base}" if base else name for name, base in repos.items())
    elif batch["repo"]:
        where = f"{batch['repo']} @ {batch['base']}" if batch["base"] else batch["repo"]
    else:
        where = _clean(batch["base"])
    parts = [batch["batch"], batch["kind"]] + ([where] if where else []) + [status]
    return "## " + " | ".join(parts)


def _lane_line(lane):
    parts = [_clean(lane.get("items")),
             f"{lane['label']} {_fmt_age(lane['in_state_ms'])}".strip()]
    parts += [_clean(lane.get(key)) for key in ("repo", "brief", "branch", "evidence", "note")]
    parts = [part for part in parts if part]
    return f"- **{lane['id']}** " + " | ".join(parts)


def _event_line(row, token_text):
    stamp = row.get("t", "")
    kind = row.get("kind", "transition")
    if kind == "pulse":
        line = (f"  - {stamp} pulse x{row.get('count', 1)} "
                f"({_hm(row.get('first_at'))}-{_hm(row.get('last_at'))})")
        return f"{line} | {token_text}" if token_text else line
    if kind == "decision":
        return f"  - {stamp} decision: {_clean(row.get('text'))}"
    if kind == "verify":
        return f"  - {stamp} verify {row.get('result', '')}".rstrip()
    if kind == "retry":
        return f"  - {stamp} retry {row.get('from', '?')} -> {row.get('state', '?')}"
    if kind == "budget":
        return f"  - {stamp} budget: {_clean(row.get('text'))}"
    if kind == "init":
        return f"  - {stamp} init {row.get('state', '')}".rstrip()
    line = f"  - {stamp} {row.get('from') or '?'} -> {row.get('state') or '?'}"
    duration = _fmt_age(row.get("duration_ms"))
    return f"{line} ({duration})" if duration else line


def _standup_batch(batch):
    lines = [_heading(batch)]
    for lane in batch["lanes"]:
        lines.append(_lane_line(lane))
        tok = lane["tokens"]
        token_text = (f"+{_fmt_tokens(tok['in'])} in / +{_fmt_tokens(tok['out'])} out"
                      if tok["in"] or tok["out"] else "")
        for row in lane["events"]:
            lines.append(_event_line(row, token_text))
            if row.get("kind") == "pulse":
                token_text = ""
    for decision in batch["decisions"]:
        head = f"- decision [{decision.get('t', '?')}]"
        if decision.get("lane"):
            head += f" {decision['lane']}"
        lines.append(f"{head}: {_clean(decision.get('text'))}")
    for note in batch["notes"]:
        lines.append(f"- note [{note.get('t', '?')}] {_clean(note.get('text'))}")
    return lines


def _standup(since, until, batches, counts, anchor_ts):
    lines = [f"# Standup {_fmt_ts(anchor_ts)} | {_fmt_ts(since)} -> {_fmt_ts(until)}", ""]
    if not batches:
        return lines + ["_No activity in this window._"]
    summary = [f"{counts['batches']} batches", f"{counts['lanes']} lanes",
               f"{counts['events']} events", f"{counts['decisions']} decisions",
               f"{counts['notes']} notes"]
    tokens = counts["tokens"]
    if tokens["in"] or tokens["out"]:
        summary.append(f"+{_fmt_tokens(tokens['in'])} in / +{_fmt_tokens(tokens['out'])} out")
    lines.extend([" | ".join(summary), ""])
    for index, batch in enumerate(batches):
        if index:
            lines.append("")
        lines.extend(_standup_batch(batch))
    return lines


def _retro(since, until, batches, counts, anchor_ts):
    lines = [f"# Retro {_fmt_ts(anchor_ts)} | {_fmt_ts(since)} -> {_fmt_ts(until)}", "",
             "## Summary"]
    if batches:
        done = sum(1 for batch in batches if batch["done"])
        merged = sum(1 for batch in batches for lane in batch["lanes"] if lane["state"] == "e")
        failed = sum(1 for batch in batches for lane in batch["lanes"] if lane["state"] == "x")
        tokens = counts["tokens"]
        lines.append(f"- {counts['batches']} batches ({done} done) | {counts['lanes']} lanes | "
                     f"{merged} merged | {failed} failed")
        lines.append(f"- +{_fmt_tokens(tokens['in'])} in / +{_fmt_tokens(tokens['out'])} out | "
                     f"{counts['decisions']} decisions | {counts['notes']} notes")
    else:
        lines.append("- no activity in this window")
    sections = {"Shipped": [], "Failed": [], "Decisions": [], "Still open": [], "Notes": []}
    for batch in batches:
        for lane in batch["lanes"]:
            if lane["state"] == "e":
                row = f"- {batch['batch']} | {batch['repo'] or '(none)'} | {lane['id']} {lane['items']} merged"
                sections["Shipped"].append(row + (f" | evidence {lane['evidence']}" if lane["evidence"] else ""))
            elif lane["state"] == "x":
                row = f"- {batch['batch']} | {batch['repo'] or '(none)'} | {lane['id']} {lane['items']} failed"
                sections["Failed"].append(row + (f" | {_clean(lane['note'])}" if lane["note"] else ""))
        for decision in batch["decisions"]:
            when = _fmt_ts(decision["at"]) if decision.get("at") is not None else decision.get("t", "?")
            head = f"- [{when}] {batch['batch']}" + (f" {decision['lane']}" if decision.get("lane") else "")
            sections["Decisions"].append(f"{head}: {_clean(decision.get('text'))}")
        if not batch["done"]:
            parts = [f"- {batch['batch']} | {batch['repo'] or '(none)'}"]
            for lane in batch["lanes"]:
                parts.append(" ".join(
                    f"{lane['id']} {_clean(lane['items'])} {lane['label']} "
                    f"{_fmt_age(lane['in_state_ms'])}".split()))
            sections["Still open"].append(" | ".join(parts))
        for note in batch["notes"]:
            when = _fmt_ts(note["at"]) if note.get("at") is not None else note.get("t", "?")
            sections["Notes"].append(f"- [{when}] {batch['batch']}: {_clean(note.get('text'))}")
    for title, rows in sections.items():
        lines.extend(["", f"## {title}"] + (rows or ["- none"]))
    return lines


def cmd_digest(a):
    """Render the configured window; `--json` is stripped by `modes.extract`."""
    since_arg, until_arg, fmt = "24h", "", "standup"
    include_all = False
    i = 0
    while i < len(a):
        tok = a[i]
        if tok in ("--since", "--until", "--format"):
            if i + 1 >= len(a):
                state.die(f"{tok} needs a value")
            value = a[i + 1]
            if tok == "--format":
                if value not in FORMATS:
                    state.die(f"unknown --format {value!r}; use standup or retro")
                fmt = value
            elif tok == "--since":
                since_arg = value
            else:
                until_arg = value
            i += 2
        elif tok == "--all":
            include_all = True
            i += 1
        else:
            state.die(f"unknown digest flag {tok!r}; use {USAGE}")

    now = int(time.time() * 1000)
    since = _when(since_arg, "--since", now)
    until = _when(until_arg, "--until", now) if until_arg else now
    if until <= since:
        state.die("--until must be after --since")

    batch_filter = os.environ.get("BOARD_BATCH", "")
    batches = _collect(now, since, until, batch_filter, include_all)
    counts = _counts(batches)
    if modes.json_mode():
        print(json.dumps({
            "schema_version": modes.SCHEMA_VERSION, "command": "digest", "format": fmt,
            "now": now, "since": since, "until": until,
            "since_arg": since_arg, "until_arg": until_arg,
            "all": include_all, "batch_filter": batch_filter,
            "counts": counts, "batches": batches,
        }, sort_keys=True))
        return
    anchor_ts = batches[0]["ts"] if batches and batches[0]["ts"] else now
    for line in (_retro if fmt == "retro" else _standup)(since, until, batches, counts, anchor_ts):
        print(line)
