"""CLI subcommands: init, register, agent, project, use, index, and gc."""
import gzip
import json
import os
import shutil
import time

from . import events, lane_meta, modes, profile, state, telemetry, watcher_ctl

INIT_FLAGS = frozenset({"batch", "repo", "base", "repos", "lanes", "kind", "title", "budget", "budget_cost",
                        "priority", "estimate", "tags", "owner", "merge_status"})
INIT_USAGE = ('[--batch B] [--repo R] [--base S] [--repos "r=br@sha"] [--lanes "..."] '
              '[--kind team|ship|agent] [--title T] [--budget N] [--budget-cost X] '
              '[--priority p0-p3] [--estimate E] [--tags "a,b"] [--owner O] '
              '[--merge-status pending|verified|merged] [--allow-overlap] [--force]')
REGISTER_FLAGS = frozenset({
    "kind", "id", "batch", "state", "repos", "repo", "base", "items", "task", "title",
    "note", "brief", "branch", "worktree", "session", "budget", "budget_cost",
    "priority", "estimate", "tags", "owner", "merge_status"})
REGISTER_USAGE = (
    '[--kind ship|agent] [--repo R] [--base S] [--items "..."] [--title T] [--state S] [--id B] '
    '[--note T] [--brief P] [--branch BR] [--worktree P] [--session S] [--repos "r=br@sha"] '
    '[--batch B] [--task T] [--budget N] [--budget-cost X] [--priority p0-p3] [--estimate E] '
    '[--tags "a,b"] [--owner O] [--merge-status pending|verified|merged] [--allow-overlap]'
)
AGENT_START_FLAGS = REGISTER_FLAGS - {"kind"}
AGENT_START_USAGE = (
    '[--repo R] [--base S] [--task T] [--items "..."] [--worktree P] '
    '[--state r|b] [--id B] [--note T] [--brief P] [--branch BR] '
    '[--session S] [--repos "r=br@sha"] [--batch B] [--priority p0-p3] [--estimate E] '
    '[--tags "a,b"] [--owner O] [--merge-status pending|verified|merged] [--allow-overlap]'
)
AGENT_UPDATE_FLAGS = frozenset({
    "batch", "state", "items", "title", "note", "evidence",
    "branch", "repo", "base", "worktree", "lane",
    "priority", "estimate", "tags", "owner", "merge_status",
})
AGENT_UPDATE_USAGE = (
    '[--batch B] [--state S] [--note T] [--evidence E] [--items "..."] '
    '[--title T] [--repo R] [--base S] [--branch BR] [--worktree P] '
    '[--priority p0-p3] [--estimate E] [--tags "a,b"] [--owner O] '
    '[--merge-status pending|verified|merged] [--lane L] [--allow-overlap]'
)
GC_USAGE = '[--older-than DAYS] [--dry-run]'


def _parse_flags(args, allowed, command, usage, boolean_flags=(), defaults=None):
    """Strict flag parser: unknown flags and bare tokens are fatal (exit 2)."""
    opts = dict(defaults or {})
    booleans = set(boolean_flags)
    i = 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("--"):
            state.die(f"bad {command} argument {tok!r}")
        key = tok[2:].replace("-", "_")
        if key in booleans:
            opts[key] = True
            i += 1
        elif key in allowed:
            if i + 1 >= len(args):
                state.die(f"{tok} needs a value")
            opts[key] = args[i + 1]
            i += 2
        else:
            state.die(f"unknown {command} flag {tok!r}; use {usage}")
    return opts


def cmd_init(a):
    state.lock()
    opts = _parse_flags(
        a, INIT_FLAGS, "init", INIT_USAGE,
        boolean_flags=("force", "allow_overlap"),
        defaults={
            "batch": None, "repo": "", "base": "", "repos": "", "lanes": "",
            "kind": "team", "title": "", "force": False, "allow_overlap": False, "budget": None, "budget_cost": None,
        },
    )
    if not opts["batch"]:
        state.die("init needs --batch")
    kind = state.KINDS.get((opts["kind"] or "team").lower())
    if kind is None:
        state.die(f"unknown --kind {opts['kind']!r}; use team, ship, or agent")
    batch = opts["batch"]
    p = state.status_path(batch)
    if p.exists():
        if not opts["force"]:
            state.die(f"{p} already exists; choose a distinct --batch id (or use --force on your own batch)")
        try:
            existing = json.loads(p.read_text())
        except (OSError, ValueError):
            existing = {}
        sid = state.session_id()
        owners = state.batch_owners(batch)
        other_owners = [o for o in owners if not sid or o != sid]
        if existing and state.is_live_batch(existing) and other_owners:
            state.die(
                f"refusing --force on active batch {batch!r} owned by another session "
                f"({', '.join(other_owners)})"
            )
    repos = {}
    if opts["repos"]:
        repos.update(state.parse_repos_spec(opts["repos"]))
    if opts["repo"]:
        repos[opts["repo"]] = opts["base"]
    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    lanes = []
    for chunk in opts["lanes"].split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            state.die(f"lane spec {chunk!r} must be ID=items")
        lid, items = chunk.split("=", 1)
        lanes.append(state._new_lane(lid.strip(), items.strip(), now, ts_str))
    if not lanes:
        state.die("init needs --lanes")
    try:
        lane_meta.apply(lanes, opts)
    except ValueError as e:
        state.die(str(e))

    new_items = sorted({iid for l in lanes for iid in state.extract_item_ids(l["items"])})
    state._check_and_warn_overlaps(batch, new_items, repos.keys(), allow_overlap=opts["allow_overlap"])

    modes.ensure_dir(p.parent)
    doc = {
        "batch": batch, "kind": kind, "title": opts["title"],
        "repo": opts["repo"], "base": opts["base"], "repos": repos,
        "done": False, "lanes": lanes, "decisions": [], "notes": [],
    }
    telemetry.budget_fields(opts, doc)
    state.sync_legacy_repo_fields(doc)
    state.save(p, doc)
    state.bind(batch)
    # save() already refreshed the row; rebind so its lead_sessions reflects bindings()
    state.rebuild_index()
    plan = {
        "batch": batch, "kind": kind, "title": opts["title"], "repo": opts["repo"],
        "base": opts["base"], "repos": repos, "items": new_items,
        "lanes": [{"id": l["id"], "items": l["items"], "state": l["state"]} for l in lanes],
    }
    if modes.dry():
        # preview only: report the plan, skip the watcher/repo-link writes
        modes.finish("init", f"board {batch}: {len(lanes)} lanes ({kind})", plan)
    else:
        watcher_ctl.finish_init(batch, len(lanes), kind)


def _register_single_lane(kind, opts, command):
    state.lock()
    batch = opts.get("id") or opts.get("batch") or state._next_batch_id(kind)
    p = state.status_path(batch)
    if p.exists():
        state.die(f"{p} already exists; pass a distinct --id")
    default_state = "b" if kind == "ship" else ("r" if kind == "agent" else "q")
    raw_state = opts.get("state") or default_state
    lane_state = state.STATES.get(raw_state.lower())
    if lane_state is None:
        state.die(f"unknown state {raw_state!r}; use q b w r v d x e")
    repos = {}
    if opts.get("repos"):
        repos.update(state.parse_repos_spec(opts["repos"]))
    if opts.get("repo"):
        repos[opts["repo"]] = opts.get("base") or ""
    items_text = opts.get("items") or opts.get("task") or opts.get("title") or ("ad-hoc" if kind == "agent" else "")
    if not items_text:
        state.die(f"{kind} registration needs --items or --task")
    title = opts.get("title") or opts.get("task") or ""

    new_items = state.extract_item_ids(items_text)
    state._check_and_warn_overlaps(batch, new_items, repos.keys(), allow_overlap=opts.get("allow_overlap", False))

    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    sid = opts.get("session") or state.session_id()
    lane = state._new_lane("A", items_text, now, ts_str, state=lane_state, actor=sid or "lead")
    if opts.get("repo"):
        lane["repo"] = opts["repo"]
    if opts.get("note") or opts.get("task"):
        lane["note"] = opts.get("note") or opts.get("task")
    if opts.get("brief"):
        lane["brief"] = opts["brief"]
    if opts.get("branch"):
        lane["branch"] = opts["branch"]
    if opts.get("worktree"):
        lane["worktree"] = profile._normalize_worktree(opts["worktree"])
    if sid:
        lane["session"] = sid
    try:
        lane_meta.apply(lane, opts)
    except ValueError as e:
        state.die(str(e))
    init_changes = {k: lane[k] for k in ("repo", "brief", "branch", "worktree", "session", "note",
                                        *lane_meta.META_FIELDS) if lane.get(k)}
    if init_changes:
        lane["history"][0]["changes"] = init_changes

    modes.ensure_dir(p.parent)
    doc = {
        "batch": batch, "kind": kind, "title": title,
        "repo": opts.get("repo", ""), "base": opts.get("base", ""), "repos": repos,
        "done": False, "lanes": [lane], "decisions": [], "notes": [],
    }
    telemetry.budget_fields(opts, doc)
    state.sync_legacy_repo_fields(doc)
    state.save(p, doc)
    state.bind(batch)
    # save() already refreshed the row; rebind so its lead_sessions reflects bindings()
    state.rebuild_index()
    plan = {"batch": batch, "kind": kind,
            "lane": {"id": lane["id"], "items": lane["items"], "state": lane["state"],
                     "repo": lane.get("repo", ""), "session": lane.get("session", "")}}
    modes.finish(command, f"board {batch}: A={lane_state} ({kind})", plan)


def cmd_register(a):
    opts = _parse_flags(
        a, REGISTER_FLAGS, "register", REGISTER_USAGE,
        boolean_flags=("allow_overlap",),
        defaults={"kind": "ship", "allow_overlap": False},
    )
    kind = state.KINDS.get((opts.get("kind") or "ship").lower())
    if kind is None:
        state.die(f"unknown --kind {opts.get('kind')!r}; use team, ship, or agent")
    _register_single_lane(kind, opts, "register")


def cmd_agent(a):
    if not a:
        state.die("agent needs subcommand: start | update | done | fail")
    sub = a[0]
    rest = a[1:]
    if sub == "start":
        opts = _parse_flags(
            rest, AGENT_START_FLAGS, "agent start", AGENT_START_USAGE,
            boolean_flags=("allow_overlap",),
            defaults={"allow_overlap": False},
        )
        _register_single_lane("agent", opts, "agent start")
        return

    if sub not in ("update", "done", "fail"):
        state.die(f"unknown agent subcommand {sub!r}; use start, update, done, or fail")

    opts = _parse_flags(
        rest, AGENT_UPDATE_FLAGS, f"agent {sub}", AGENT_UPDATE_USAGE,
        boolean_flags=("allow_overlap",),
        defaults={"allow_overlap": False},
    )

    if opts.get("batch"):
        os.environ["BOARD_BATCH"] = opts["batch"]
    batch = state.current_batch(for_write=True)
    sid = state.session_id()
    if sid:
        owned = state.bindings().get(sid)
        if owned and owned != batch:
            state.die(f"session {sid} owns batch {owned!r}; refusing to mutate {batch!r}")

    state.lock()
    p, d = state.load(batch)
    lane_id = opts.get("lane") or "A"
    lane = state.lane_or_die(d, lane_id)
    if sid:
        owner = lane.get("session") or ""
        if owner and owner != sid:
            state.die(
                f"agent {sub} rejected: session {sid!r} does not own lane "
                f"{lane['id']!r} in {batch!r} (owner: {owner!r})"
            )
    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    prev = {k: lane.get(k, "") for k in state.TRACKED_FIELDS}

    if sub == "done":
        lane["state"] = "d"
        d["done"] = True
    elif sub == "fail":
        lane["state"] = "x"
        d["done"] = True
    elif opts.get("state"):
        st = state.STATES.get(opts["state"].lower())
        if st is None:
            state.die(f"unknown state {opts['state']!r}; use q b w r v d x e")
        lane["state"] = st

    if "items" in opts:
        new_ids = state.extract_item_ids(opts["items"])
        if new_ids:
            state._check_and_warn_overlaps(batch, new_ids, None, allow_overlap=opts["allow_overlap"])
        lane["items"] = opts["items"]
    if "title" in opts:
        d["title"] = opts["title"]
    if "note" in opts:
        lane["note"] = opts["note"]
    if "evidence" in opts:
        lane["evidence"] = opts["evidence"]
    if "branch" in opts:
        lane["branch"] = opts["branch"]
    if "repo" in opts:
        lane["repo"] = opts["repo"]
        repos = d.setdefault("repos", {})
        if opts["repo"] not in repos:
            repos[opts["repo"]] = opts.get("base", "")
            state.sync_legacy_repo_fields(d)
    if "worktree" in opts:
        lane["worktree"] = profile._normalize_worktree(opts["worktree"]) if opts["worktree"] else ""
    try:
        lane_meta.apply(lane, opts)
    except ValueError as e:
        state.die(str(e))

    lane["at"] = now
    state_changed = lane["state"] != prev["state"]
    if state_changed:
        lane.pop("activity", None)
        lane.pop("heartbeat_at", None)
    diff = {
        k: lane.get(k, "") for k in state.TRACKED_FIELDS
        if k != "state" and lane.get(k, "") != prev.get(k, "")
    }
    ev = {}
    if state_changed or diff:
        extra = {"changes": diff} if diff else {}
        if state_changed and prev["state"]:
            extra["from"] = prev["state"]
        ev = events.append_event(lane, now, ts_str, type="transition",
                                 actor=sid or "lead", **extra)

    state.save(p, d)
    suffix = " (done)" if d.get("done") else ""
    modes.finish(
        f"agent {sub}", f"{batch} {lane['id']}={lane['state']}{suffix}",
        {"batch": batch, "lane": lane["id"], "event": ev},
    )


def cmd_project(a):
    opts = _parse_flags(a, frozenset(), "project", profile.PROJECT_USAGE, boolean_flags=("json",))
    prof = profile.load_project_profile()
    if opts.get("json"):
        print(json.dumps(prof, indent=2))
        return
    repos = ", ".join(f"{name}={base}" if base else name for name, base in prof["repos"].items())
    rows = [
        ("project", prof["project"]),
        ("profile", prof["profile"]),
        ("workspace", prof["workspace_root"]),
        ("board", prof["board"]["root"]),
        ("worktrees", prof["worktrees"]["root"]),
        ("issues", f"{prof['issues']['adapter']} ({prof['issues']['layout']}) {prof['issues']['root']}"),
        ("briefs", prof["briefs"]["dir"]),
        ("archive", prof["briefs"]["archive_dir"]),
        ("closeout", prof["closeout"]["adapter"]),
        ("repos", repos or "(none)"),
    ]
    width = max(len(key) for key, _ in rows)
    for key, value in rows:
        print(f"{key:<{width}}  {value}")


def cmd_use(a):
    state.lock()
    if not a:
        state.die("use needs a batch id")
    batch = a[0]
    if not state.status_path(batch).exists():
        state.die(f"no board at {state.status_path(batch)}")
    sid = state.session_id()
    if sid:
        owned = state.bindings().get(sid)
        if owned and owned != batch and state.status_path(owned).exists():
            try:
                owned_doc = json.loads(state.status_path(owned).read_text())
            except (OSError, ValueError):
                owned_doc = {}
            if owned_doc and state.is_live_batch(owned_doc):
                state.die(
                    f"session {sid} already owns active batch {owned!r}; "
                    f"pass --batch {batch} for one-off read access"
                )
    state.bind(batch, update_current=not bool(sid))
    state.rebuild_index()
    modes.finish("use", f"bound to {batch}", {"batch": batch})

def cmd_index(a):
    if a not in ([], ["--if-stale"]):
        state.die(f"bad index argument {' '.join(a)}; use [--if-stale]")
    if a:
        payload = state.refresh_index_if_stale()
        if payload is None:
            modes.finish("index", "index fresh or no live batch — nothing written", {"batches": 0})
            return
    else:
        state.lock()
        payload = state.rebuild_index()
    modes.finish("index", f"indexed {len(payload['batches'])} batches -> {state.INDEX_FILE}",
                 {"batches": len(payload["batches"])})

def cmd_gc(a):
    opts = _parse_flags(a, {"older_than"}, "gc", GC_USAGE, defaults={"older_than": "7"})
    try: days = float(opts["older_than"])
    except ValueError: days = 0
    if not days > 0: state.die(f"--older-than must be positive days, got {opts['older_than']!r}")
    state.lock()
    now_ms = int(time.time() * 1000)
    owned = set(state.bindings().values())
    cands = sorted((name, doc) for name, doc in state.iter_batches()
                   if doc.get("done") and name not in owned and not state.is_live_batch(doc, now_ms)
                   and now_ms - (doc.get("ts") or 0) > days * 86400 * 1000)
    if modes.dry():
        sess = state.bindings()
        cur = state.CUR.read_text().strip() if state.CUR.exists() else ""
        if modes.json_mode():
            for name, _doc in cands:
                modes.suppress(state.ROOT / "archive" / f"{name}.json.gz")
            plan = {
                "count": len(cands),
                "prune_sessions": sorted(sid for sid, b in sess.items() if b in dict(cands)),
                "clear_current": cur if cur in dict(cands) else "",
                "candidates": [
                    {"batch": name,
                     "age_days": round((now_ms - (doc.get("ts") or 0)) / 86400000, 1),
                     "sessions": sorted(sid for sid, b in sess.items() if b == name),
                     "clears_current": name == cur}
                    for name, doc in cands
                ],
            }
            modes.finish("gc", "", plan)
            return
        for name, doc in cands:
            print(f"would archive {name} (done, {(now_ms - (doc.get('ts') or 0)) / 86400000:.1f}d)")
        drop = sorted(sid for sid, b in sess.items() if b in dict(cands))
        if drop: print(f"would prune session bindings: {', '.join(drop)}")
        if cur in dict(cands): print(f"would clear current ({cur})")
        print(f"{len(cands)} batch(es) would be archived; nothing written")
        return
    archived, adir = [], state.ROOT / "archive"
    for name, _doc in cands:
        adir.mkdir(exist_ok=True)
        gz = adir / f"{name}.json.gz"
        with gzip.open(gz, "wb") as fh:
            fh.write(state.status_path(name).read_bytes())
        if not gz.is_file(): state.die(f"failed to archive {name}")
        shutil.rmtree(state.ROOT / name)
        archived.append(name)
    sess = state.bindings()
    pruned = {sid: b for sid, b in sess.items() if b not in archived}
    if len(pruned) != len(sess): state.save(state.SESS, pruned)
    cur = state.CUR.read_text().strip() if state.CUR.exists() else ""
    if cur in archived:
        state.CUR.unlink()
    state.rebuild_index()
    modes.finish("gc", f"archived {len(archived)} batch(es) -> {adir}" if archived else "nothing to archive")
