"""`board compare`: strictly read-only side-by-side diff of two batches.

Prints kind/title/base pins, per-lane state counts, completed/failed totals,
token rollups, elapsed time, decisions, evidence SHAs, and the repos/items both
runs share. Shared entries are flagged (`*`) and counted once. The command only
reads through `state._batch_doc`; it never locks, saves, binds, indexes, or
creates directories.
"""
import json
import time

from . import analytics, modes, state

USAGE = "compare <batchA> <batchB> [--md] [--json]"


def _column(bid, doc, now):
    """One comparison column from a batch document."""
    lanes = sorted((lane for lane in doc.get("lanes") or [] if isinstance(lane, dict)),
                   key=lambda lane: lane.get("id", ""))
    states = {}
    evidence = {}
    rows = []
    for lane in lanes:
        code = lane.get("state", "q")
        states[code] = states.get(code, 0) + 1
        flow = analytics.lane_flow(lane, now)
        rows.append({"id": lane.get("id", ""), "state": flow["state"],
                     "items": lane.get("items", ""), "flow": flow})
        if lane.get("evidence"):
            evidence[lane.get("id", "")] = lane["evidence"]
    return {
        "batch": bid,
        "kind": doc.get("kind") or "team",
        "title": doc.get("title") or "",
        "done": bool(doc.get("done")),
        "live": state.is_live_batch(doc, now),
        "repos": state._effective_repos(doc),
        "base": doc.get("base") or "",
        "ts": doc.get("ts") or 0,
        "updated": doc.get("updated") or "",
        "lane_count": len(lanes),
        "states": dict(sorted(states.items())),
        "completed": sum(1 for lane in lanes if lane.get("state") in ("d", "e")),
        "failed": sum(1 for lane in lanes if lane.get("state") == "x"),
        "tokens": analytics.usage_totals(doc),
        "elapsed_ms": analytics.elapsed_ms(doc, now),
        "decisions": doc.get("decisions") or [],
        "evidence": evidence,
        "lanes": rows,
    }


def _shared(columns, docs):
    """Shared repos (with base conflicts) and shared item IDs, deduplicated."""
    first, second = columns
    repos_a, repos_b = first["repos"], second["repos"]
    shared_repos = sorted(set(repos_a) & set(repos_b))
    conflicts = [
        {"repo": name, "a": repos_a.get(name, ""), "b": repos_b.get(name, "")}
        for name in shared_repos if repos_a.get(name) != repos_b.get(name)
    ]
    items_a = set(state.batch_item_map(docs[0]))
    items_b = set(state.batch_item_map(docs[1]))
    return {
        "repos": shared_repos,
        "items": sorted(items_a & items_b),
        "base_conflicts": conflicts,
    }


def _state_text(states):
    return " ".join(f"{code}={count}" for code, count in sorted(states.items())) or "—"


def _token_text(tokens):
    if not tokens:
        return "—"
    parts = [f"in {tokens.get('in', 0)}", f"out {tokens.get('out', 0)}"]
    for key in ("cache", "reasoning"):
        if tokens.get(key):
            parts.append(f"{key} {tokens[key]}")
    if tokens.get("cache_pct") is not None:
        parts.append(f"cache% {tokens['cache_pct']}")
    if tokens.get("cost") is not None:
        parts.append(f"cost {tokens['cost']}")
    return " ".join(parts)


def _repo_text(repos, shared):
    if not repos:
        return "—"
    parts = []
    for name in sorted(repos):
        marker = "*" if name in shared else ""
        base = repos.get(name) or ""
        parts.append(f"{name}{marker}" + (f" ({base})" if base else ""))
    return ", ".join(parts)


def _evidence_text(evidence):
    return ", ".join(f"{lid}={sha}" for lid, sha in sorted(evidence.items())) or "—"


def _table_rows(a, b, shared):
    return [
        ("batch", a["batch"], b["batch"]),
        ("kind", a["kind"], b["kind"]),
        ("title", a["title"] or "—", b["title"] or "—"),
        ("done", "yes" if a["done"] else "no", "yes" if b["done"] else "no"),
        ("live", "yes" if a["live"] else "no", "yes" if b["live"] else "no"),
        ("repos", _repo_text(a["repos"], shared["repos"]),
         _repo_text(b["repos"], shared["repos"])),
        ("base", a["base"] or "—", b["base"] or "—"),
        ("updated", a["updated"] or "—", b["updated"] or "—"),
        ("lanes", str(a["lane_count"]), str(b["lane_count"])),
        ("states", _state_text(a["states"]), _state_text(b["states"])),
        ("completed", str(a["completed"]), str(b["completed"])),
        ("failed", str(a["failed"]), str(b["failed"])),
        ("tokens", _token_text(a["tokens"]), _token_text(b["tokens"])),
        ("elapsed", analytics.fmt_duration(a["elapsed_ms"]),
         analytics.fmt_duration(b["elapsed_ms"])),
        ("decisions", str(len(a["decisions"])), str(len(b["decisions"]))),
        ("evidence", _evidence_text(a["evidence"]), _evidence_text(b["evidence"])),
    ]


def _shared_lines(shared):
    lines = []
    count = f"{len(shared['repos'])} repo(s), {len(shared['items'])} item(s)"
    lines.append(f"shared (*): {count}" if shared["repos"] or shared["items"] else "shared (*): none")
    for name in shared["repos"]:
        conflict = next((row for row in shared["base_conflicts"] if row["repo"] == name), None)
        suffix = f" (base differs: {conflict['a']} != {conflict['b']})" if conflict else ""
        lines.append(f"  repo {name}{suffix}")
    for item_id in shared["items"]:
        lines.append(f"  item {item_id}")
    return lines


def _cell(value):
    return str(value).replace("|", "\\|")


def _render_text(a, b, shared):
    rows = _table_rows(a, b, shared)
    width = max(len("Metric"), *(len(label) for label, _x, _y in rows))
    left = max(len(a["batch"]), *(len(_cell(x)) for _label, x, _y in rows))
    print(f"{a['batch']} vs {b['batch']}")
    print(f"{'Metric'.ljust(width)} | {a['batch'].ljust(left)} | {b['batch']}")
    print(f"{'-' * width}-+-{'-' * left}-+-{'-' * len(b['batch'])}")
    for label, left_value, right_value in rows:
        print(f"{label.ljust(width)} | {_cell(left_value).ljust(left)} | {_cell(right_value)}")
    print()
    for batch in (a, b):
        if batch["decisions"]:
            print(f"decisions {batch['batch']}:")
            for decision in batch["decisions"]:
                stamp = decision.get("t", "?")
                lane = f" {decision['lane']}" if decision.get("lane") else ""
                print(f"  [{stamp}]{lane}: {decision.get('text', '')}")
    for line in _shared_lines(shared):
        print(line)


def _render_md(a, b, shared):
    print(f"| Metric | {_cell(a['batch'])} | {_cell(b['batch'])} |")
    print("|---|---|---|")
    for label, left_value, right_value in _table_rows(a, b, shared):
        print(f"| {_cell(label)} | {_cell(left_value)} | {_cell(right_value)} |")
    for line in _shared_lines(shared):
        print(f"- {line}")


def cmd_compare(a):
    """Render two batches side by side; `--json` is stripped by `modes.extract`."""
    markdown = False
    positionals = []
    for tok in a:
        if tok == "--md":
            markdown = True
        elif tok.startswith("-"):
            state.die(f"unknown compare flag {tok!r}; use {USAGE}")
        else:
            positionals.append(tok)
    if markdown and modes.json_mode():
        state.die("compare --md and --json are mutually exclusive")
    if len(positionals) != 2:
        state.die(f"compare needs two batch ids; use {USAGE}")

    now = int(time.time() * 1000)
    columns, docs = [], []
    for bid in positionals:
        doc = state._batch_doc(bid)
        if doc is None:
            state.die(f"unknown batch {bid!r}; run `board check` to list batches")
        docs.append(doc)
        columns.append(_column(bid, doc, now))
    first, second = columns
    shared = _shared(columns, docs)

    if modes.json_mode():
        payload = {
            "schema_version": modes.SCHEMA_VERSION, "command": "compare", "now": now,
            "batches": {first["batch"]: first, second["batch"]: second},
            "shared": shared,
        }
        print(json.dumps(payload, sort_keys=True))
        return
    if markdown:
        _render_md(first, second, shared)
        return
    _render_text(first, second, shared)
