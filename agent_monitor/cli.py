"""Workspace-wide agent status board CLI and hardened read-only HTTP server.

Tracks multi-lane /team batches, single-item /ship runs, and loose standalone
agents in one workspace monitor (http://127.0.0.1:<port>/).

  board monitor [--restart] [--port N] [--no-watcher]  # start/reuse server + watcher, print workspace monitor URL
  board serve [--restart] [--port N] [--no-watcher] [batch]  # start/reuse server + watcher, print batch URL
  board stop                                   # stop the board server
  board health [--json]                       # read-only health snapshot (server/watchers/lock/state/links)
  board doctor [--json]                       # read-only state validation (9 checks; exit 1 on errors)
  board check [--items "..."] [--repo R] [--json]  # check active runs & overlaps
  board index [--if-stale]                      # rebuild batches.json index (--if-stale: only when live and stale)
  board gc [--older-than DAYS] [--session SID] [--batch ID] [--dry-run]  # archive old done batches, prune one session binding, or retire one done batch
  board project [--json]                       # read & validate .team-status/project.json
  board verify-base <batch> [--lane L]         # advisory base-SHA check for done lanes (records lane.verify)
  board init --batch B --repo R --base S --lanes "A=TH-022; B=..." [--kind team|ship|agent] [--title T] [--budget N] [--budget-cost X] [--allow-overlap]
  board init --batch B --repos "r1=main@sha1; r2=dev@sha2" --lanes "A=...; B=..."
  board register --kind ship|agent --repo R [--base S] --items "BUG-1" [--title T] [--state b|r] [--id B] [--budget N] [--budget-cost X] [--allow-overlap]
  board agent start --repo R [--base S] [--task T] [--items "..."] [--worktree P] [--state r|b] [--id B] [--allow-overlap]
  board agent update [--batch B] [--state S] [--note T] [--evidence E] [--items "..."] [--repo R] [--branch BR] [--worktree P] [--lane L]
  board agent done [--batch B] [--evidence E] [--note T] [--lane L]
  board agent fail [--batch B] [--note T] [--evidence E] [--lane L]
  board retry LANE [--batch B] [--note T] [--keep-session]  # reset failed (x) lane to queued
  board pulse [--batch B] [--lane L] [--session S] [--model M] [--tokens-in N --tokens-out N] "<activity>"
  board usage [--batch B] [--lane L] [--session S] [--model M] --in N --out N [--cache N] [--reasoning N]
             [--peak-ctx N] [--cache-drops N] [--cold-in N] [--steps N]
  board use <batch>                            # bind an unbound session to a batch
  board --batch <id> ...                       # explicit batch target (safe for subagents)
  board A=r:th-022-029 C=d:81243ff             # lane=state[:evidence[:branch]]
  board A=e B=e                                # mark lanes merged into review
  board --repo A my-repo --repo-base my-repo main@sha1
  board --brief A prompts/TH-022-029-x.md --worktree A <path> --session A ses_...
  board --decision "text" --lane D             # durable decision log
  board --standing "text"                      # batch-wide constraint / note
  board --note C "blocker text"                # note / gate fact on a lane
  board --priority A p1 --tags A "ui,cli" --owner A alice  # optional lane metadata
  board --state INT=d --note INT "4/5 merged"
  board --done                                 # mark the batch/run complete
  board show [--md] [--json]                   # compact summary / markdown table / JSON
  board digest [--since V] [--until V] [--format standup|retro] [--all] [--json]  # read-only standup/retro rollup
  board compare <batchA> <batchB> [--md] [--json]  # read-only side-by-side diff of two runs
  board stats [--since V] [--until V] [--json]  # read-only cycle-time analytics over lane history
  board <mutation> --dry-run                   # validate + preview writes (nothing written)
  board <mutation> --dry-run --json            # one-line machine-readable preview

Environment:
  AGENT_MONITOR_PORTS sets the localhost server port search set: a single port
  (`9000`), comma list (`9000,9100`), or inclusive range (`9000-9010`); default
  `8765-8775`. `serve`/`monitor --port N` must fall inside that set.
"""
import os
import sys
import time

from . import (
    check,
    commands,
    compare,
    digest,
    doctor,
    events,
    gc,
    health,
    lane_meta,
    modes,
    profile,
    retry,
    server,
    show,
    state,
    stats,
    telemetry,
    verify,
)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    argv = modes.extract(argv)
    if not argv:
        state.die(__doc__)
    if argv[0] == "_httpd":
        return server.cmd_httpd(argv[1:])
    if argv[0] == "stop":
        return server.cmd_stop(argv[1:])
    if argv[0] == "serve":
        return server.cmd_serve(argv[1:])
    if argv[0] == "monitor":
        return server.cmd_monitor(argv[1:])
    if argv[0] == "health":
        return health.cmd_health(argv[1:])
    if argv[0] == "doctor":
        return doctor.cmd_doctor(argv[1:])
    if argv[0] == "init":
        return commands.cmd_init(argv[1:])
    if argv[0] == "register":
        return commands.cmd_register(argv[1:])
    if argv[0] == "agent":
        return commands.cmd_agent(argv[1:])
    if argv[0] == "retry":
        return retry.cmd_retry(argv[1:])
    if argv[0] == "pulse":
        return telemetry.cmd_pulse(argv[1:])
    if argv[0] == "usage":
        return telemetry.cmd_usage(argv[1:])
    if argv[0] == "use":
        return commands.cmd_use(argv[1:])
    if argv[0] == "check":
        return check.cmd_check(argv[1:])
    if argv[0] == "index":
        return commands.cmd_index(argv[1:])
    if argv[0] == "gc":
        return gc.cmd_gc(argv[1:])
    if argv[0] == "project":
        return commands.cmd_project(argv[1:])
    if argv[0] == "verify-base":
        return verify.cmd_verify_base(argv[1:])
    if "--batch" in argv:
        i = argv.index("--batch")
        if i + 1 >= len(argv):
            state.die("--batch needs a batch id")
        os.environ["BOARD_BATCH"] = argv[i + 1]
        del argv[i:i + 2]

    if not argv:
        state.die("nothing to do")
    if argv[0] == "digest":
        return digest.cmd_digest(argv[1:])
    if argv[0] == "compare":
        return compare.cmd_compare(argv[1:])
    if argv[0] == "stats":
        return stats.cmd_stats(argv[1:])
    if argv[0] == "show":
        return show.cmd_show(argv[1:], state.current_batch(for_write=False))

    allow_overlap = False
    if "--allow-overlap" in argv:
        allow_overlap = True
        argv = [x for x in argv if x != "--allow-overlap"]

    batch = state.current_batch(for_write=True)
    sid = state.session_id()
    if sid:
        owned = state.bindings().get(sid)
        if owned and owned != batch:
            state.die(f"session {sid} owns batch {owned!r}; refusing to mutate {batch!r}")
    state.lock()
    p, d = state.load(batch)

    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    before = {l["id"]: {k: l.get(k, "") for k in state.TRACKED_FIELDS} for l in d["lanes"]}
    lane_decisions = []

    i = 0
    touched = []
    changed = False
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--"):
            key = tok[2:]
            if key == "budget" or key == "budget_cost":
                if i + 1 >= len(argv):
                    state.die(f"--{key} needs a value")
                val = argv[i + 1]
                if key == "budget":
                    try:
                        n = int(val)
                    except ValueError:
                        state.die(f"--budget needs a positive integer, got {val!r}")
                    if n <= 0:
                        state.die(f"--budget must be > 0, got {n}")
                    d["budget"] = n
                else:
                    try:
                        x = float(val)
                    except ValueError:
                        state.die(f"--budget-cost needs a positive number, got {val!r}")
                    if not x > 0:
                        state.die(f"--budget-cost must be positive, got {x}")
                    d["budget_cost"] = x
                # re-arm crossing state so new thresholds can fire again
                d.pop("budget_state", None)
                changed = True
                i += 2
                continue
            if key == "done":
                d["done"] = True
                changed = True
                i += 1
                continue
            if key == "add":
                # --add ID "items"
                if i + 2 >= len(argv):
                    state.die("--add needs <ID> <items>")
                lid, items = argv[i + 1], argv[i + 2]
                add_ids = state.extract_item_ids(items)
                if add_ids:
                    live_items, stale_items, _ = state.check_overlaps(add_ids, exclude=batch)
                    if stale_items:
                        print(
                            f"board: warning: stale open batch(es) also list items: "
                            f"{state._format_item_hits(stale_items)}",
                            file=sys.stderr,
                        )
                    if live_items:
                        msg = f"item overlap with active batch(es): {state._format_item_hits(live_items)}"
                        if allow_overlap:
                            print(f"board: warning: {msg} (--allow-overlap)", file=sys.stderr)
                        else:
                            state.die(f"{msg}; exclude overlapping items or pass --allow-overlap")
                lane = state._new_lane(lid, items, now, ts_str)
                d["lanes"].append(lane)
                before[lid] = {k: lane.get(k, "") for k in state.TRACKED_FIELDS}
                touched.append(lid)
                i += 3
                continue
            if key == "repo-base":
                if i + 2 >= len(argv):
                    state.die("--repo-base needs <repo> <branch@sha>")
                rname, rbase = argv[i + 1], argv[i + 2]
                repos = d.setdefault("repos", {})
                if not repos and d.get("repo"):
                    repos[d["repo"]] = d.get("base", "")
                repos[rname] = rbase
                state.sync_legacy_repo_fields(d)
                changed = True
                i += 3
                continue
            if key.replace("-", "_") in lane_meta.META_FIELDS:
                if i + 2 >= len(argv):
                    state.die(f"--{key} needs <lane> <value>")
                lid = argv[i + 1]
                lane = state.lane_or_die(d, lid)
                try:
                    lane_meta.apply(lane, {key.replace("-", "_"): argv[i + 2]})
                except ValueError as e:
                    state.die(str(e))
                touched.append(lid)
                i += 3
                continue
            if key in ("decision", "standing", "note", "brief", "evidence", "branch",
                       "worktree", "session", "state", "items", "repo"):
                if key in ("decision", "standing"):
                    if i + 1 >= len(argv):
                        state.die(f"--{key} needs text")
                    text = argv[i + 1]
                    lane = ""
                    j = i + 2
                    if j + 1 < len(argv) and argv[j] == "--lane":
                        lane = argv[j + 1]
                        state.lane_or_die(d, lane)
                        j += 2
                    if key == "standing":
                        d.setdefault("notes", []).append({"t": time.strftime("%H:%M"), "text": text})
                    else:
                        d.setdefault("decisions", []).append(
                            {"t": time.strftime("%H:%M"), "lane": lane, "text": text}
                        )
                        if lane:
                            lane_decisions.append((lane, text))
                    changed = True
                    i = j
                    continue
                if i + 2 >= len(argv):
                    state.die(f"--{key} needs <lane> <value>")
                lid = argv[i + 1]
                val = argv[i + 2]
                lane = state.lane_or_die(d, lid)
                if key == "state":
                    lane["state"] = state.coerce_state(val)
                elif key == "worktree" and val:
                    lane[key] = profile._normalize_worktree(val)
                else:
                    lane[key] = val
                touched.append(lid)
                i += 3
                continue
            state.die(f"unknown flag {tok!r}")
        state.apply_update(d, tok)
        touched.append(tok.split("=", 1)[0])
        i += 1

    if not touched and not changed:
        state.die("nothing to update")
    if touched:
        ids = set(touched)
        for lane in d["lanes"]:
            lid = lane["id"]
            if lid not in ids:
                continue
            lane["at"] = now
            prev = before.get(lid, {})
            prev_state = prev.get("state", "")
            new_state = lane["state"]
            state_changed = new_state != prev_state
            session_changed = lane.get("session", "") != prev.get("session", "")
            if state_changed or session_changed:
                lane.pop("activity", None)
                lane.pop("heartbeat_at", None)
            diff = {
                k: lane.get(k, "") for k in state.TRACKED_FIELDS
                if k != "state" and lane.get(k, "") != prev.get(k, "")
            }
            if state_changed or diff:
                extra = {"changes": diff} if diff else {}
                if state_changed and prev_state:
                    extra["from"] = prev_state
                events.append_event(lane, now, ts_str, type="transition",
                                    actor=state.session_id() or "lead", **extra)
    for lid, text in lane_decisions:
        lane = state.lane_or_die(d, lid)
        events.append_event(lane, now, ts_str, type="decision", kind="decision",
                            actor=state.session_id() or "lead", text=text)
    state.save(p, d)
    modes.finish(
        "update",
        " ".join(f"{l['id']}={l['state']}" for l in d["lanes"] if l["id"] in touched),
        {"batch": batch, "lanes": [{"id": l["id"], "state": l["state"]} for l in d["lanes"]],
         "done": bool(d.get("done")), "decisions": []},
    )
