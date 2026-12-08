"""`board check`: active/stale batch listing plus item/repo overlap checks."""
import json
import sys
import time

from . import alerts, modes, state


def cmd_check(a):
    items_arg = ""
    repos_arg = ""
    exclude = ""
    i = 0
    while i < len(a):
        if a[i] == "--items" and i + 1 < len(a):
            items_arg = a[i + 1]
            i += 2
        elif a[i] == "--repo" and i + 1 < len(a):
            repos_arg = a[i + 1]
            i += 2
        elif a[i] == "--exclude" and i + 1 < len(a):
            exclude = a[i + 1]
            i += 2
        else:
            state.die(f"bad check argument {a[i]!r}; use [--items \"...\"] [--repo r1,r2] [--exclude <batch>]")

    now_ms = int(time.time() * 1000)
    rows = []
    for bid, doc in state.iter_batches(exclude=exclude):
        if doc.get("done"):
            continue
        rows.append({
            "batch": bid, "kind": doc.get("kind") or "team",
            "live": state.is_live_batch(doc, now_ms),
            "repos": state._effective_repos(doc),
            "items": sorted(state.batch_item_map(doc).keys()),
            "updated": doc.get("updated", "?"),
        })
    open_live = []
    open_stale = []
    for row in rows:
        rdesc = ", ".join(f"{r}@{b}" if b else r for r, b in row["repos"].items()) or "—"
        line = (f"  [{row['kind']}] {row['batch']}  repos=[{rdesc}]  "
                f"items=[{', '.join(row['items']) or 'none'}]  updated={row['updated']}")
        (open_live if row["live"] else open_stale).append(line)

    want_items = state.extract_item_ids(items_arg) if items_arg else []
    want_repos = [r.strip() for r in repos_arg.split(",") if r.strip()] if repos_arg else []
    live_items, stale_items, live_repos = state.check_overlaps(want_items, want_repos, exclude=exclude)

    if modes.json_mode():
        def _item_hits(hits):
            return [{"batch": bid, "hits": [{"item": item, "lane": lane} for item, lane in pairs]}
                    for bid, pairs in hits]

        print(json.dumps({
            "schema_version": modes.SCHEMA_VERSION, "command": "check", "now": now_ms,
            "ok": not live_items,
            "active": [row for row in rows if row["live"]],
            "stale": [row for row in rows if not row["live"]],
            "requested": {"items": want_items, "repos": want_repos, "exclude": exclude},
            "conflicts": {
                "items": _item_hits(live_items), "stale_items": _item_hits(stale_items),
                "repos": [{"batch": bid, "hits": [{"repo": repo, "base": base} for repo, base in pairs]}
                          for bid, pairs in live_repos],
            },
            "alerts": modes.alerts_snapshot(),
        }, sort_keys=True))
        if live_items:
            sys.exit(1)
        return

    if open_live:
        print(f"ACTIVE BATCHES ({len(open_live)}):")
        for line in open_live:
            print(line)
    else:
        print("ACTIVE BATCHES (0)")
    if open_stale:
        print(f"STALE OPEN BATCHES ({len(open_stale)}, >{state.STALE_MS // 3600000}h):")
        for line in open_stale:
            print(line)

    if stale_items:
        print(f"STALE-OVERLAP: {state._format_item_hits(stale_items)}")
    if live_repos:
        rdesc = "; ".join(
            f"{bid} ({', '.join(f'{r}@{b}' if b else r for r, b in rpairs)})"
            for bid, rpairs in live_repos
        )
        print(f"REPO-OVERLAP: {rdesc}")
    if live_items:
        print(f"CONFLICT: {state._format_item_hits(live_items)}")
        sys.exit(1)
    print("CHECK: OK")
    alerts.print_active(now_ms)
