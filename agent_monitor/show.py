"""`board show`: compact human summary, markdown table, or one-line JSON."""
import json
import time

from . import modes, state, telemetry


def _payload(d):
    repos = state._effective_repos(d)
    states = {}
    for lane in d["lanes"]:
        st = lane.get("state", "q")
        states[st] = states.get(st, 0) + 1
    out = {
        "schema_version": modes.SCHEMA_VERSION, "command": "show",
        "batch": d["batch"], "kind": d.get("kind") or "team", "title": d.get("title", ""),
        "done": bool(d.get("done")), "repo": d.get("repo", ""), "base": d.get("base", ""),
        "repos": repos, "ts": d.get("ts") or 0, "updated": d.get("updated", ""),
        "now": int(time.time() * 1000), "lanes": d["lanes"],
        "decisions": d.get("decisions") or [], "notes": d.get("notes") or [],
        "stats": {
            "lanes": len(d["lanes"]), "states": states,
            "items": sorted(state.batch_item_map(d)), "repos": len(repos),
        },
    }
    for key in ("budget", "budget_cost"):
        val = d.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = val
    for key in ("budget_state", "usage"):
        if isinstance(d.get(key), dict):
            out[key] = d[key]
    return out


def cmd_show(a, batch):
    unknown = [x for x in a if x != "--md"]
    if unknown:
        state.die(f"unknown show flag {unknown[0]!r}; use [--md] [--json]")
    if "--md" in a and modes.json_mode():
        state.die("show --md and --json are mutually exclusive")
    _p, d = state.load(batch)
    if modes.json_mode():
        print(json.dumps(_payload(d), sort_keys=True))
        return
    repos = state._effective_repos(d)
    multi = len(repos) > 1 or any(l.get("repo") for l in d["lanes"])
    if "--md" in a:
        if multi:
            print("| # | Repo | Items | State | Brief | Branch | Evidence | Note |")
            print("|---|---|---|---|---|---|---|---|")
            for l in d["lanes"]:
                print(
                    f"| {l['id']} | {l.get('repo') or '—'} | {l['items']} | "
                    f"{state.LABELS.get(l['state'], l['state'])} | "
                    f"{l['brief'] or '—'} | {l['branch'] or '—'} | {l['evidence'] or '—'} | "
                    f"{l['note'] or '—'} |"
                )
            return
        print("| # | Items | State | Brief | Branch | Evidence | Note |")
        print("|---|---|---|---|---|---|---|")
        for l in d["lanes"]:
            print(
                f"| {l['id']} | {l['items']} | {state.LABELS.get(l['state'], l['state'])} | "
                f"{l['brief'] or '—'} | {l['branch'] or '—'} | {l['evidence'] or '—'} | "
                f"{l['note'] or '—'} |"
            )
        return
    if len(repos) > 1:
        hdr = " | ".join(f"{r} @ {b}" if b else r for r, b in repos.items())
    else:
        hdr = f"{d.get('repo','')} @ {d.get('base','')}"
    print(f"{d['batch']} {hdr} updated {d.get('updated','')}")
    for l in d["lanes"]:
        age = state.age_of(l, d)
        rtag = f"[{l['repo']}] " if (multi and l.get("repo")) else ""
        print(f"  {l['id']:<4} {l['state']} {age:>4}  {rtag}{l['items']:<28} {l['evidence']} {l['note']}")
    for x in d.get("decisions", []):
        print(f"  [{x['t']}] {x.get('lane','')}: {x['text']}")
    for line in telemetry.budget_lines(d): print(line)
