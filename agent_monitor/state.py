"""Core board state, locking, session binding, overlap checks, and index helpers."""
import fcntl
import json
import os
import pathlib
import re
import sys
import time

from . import events, lane_meta, modes, pricing
from .states import LABELS as LABELS
from .states import STATE_USAGE, resolve
from .states import STATES as STATES
from .states import TERMINAL_STATES as TERMINAL_STATES

CODE_DIR = pathlib.Path(__file__).resolve().parent.parent

STALE_MS = 12 * 3600 * 1000
THRESHOLDS = {"stale_ms": STALE_MS, "heartbeat_warn_ms": 5 * 60 * 1000, "stuck_ms": 15 * 60 * 1000}  # emitted in batches.json for UI/watcher consumption
INDEX_REFRESH_MS = 20_000  # periodic index/alerts refresh window; BOARD_INDEX_REFRESH_MS overrides
MAX_PULSE_HISTORY = 25
DEFAULT_ITEM_RE = r"\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b"
SESSION_ENV_VARS = (
    "AGENT_MONITOR_SESSION_ID",
    "OPENCODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)
KINDS = {"team": "team", "ship": "ship", "agent": "agent", "solo": "agent", "loose": "agent"}
TRACKED_FIELDS = ("state", "repo", "items", "brief", "branch", "worktree", "session", "evidence", "note", "priority", "estimate", "tags", "owner", "merge_status")  # lane_meta.META_FIELDS
BLOCKED_ROOT_NAMES = frozenset({
    "board", "sessions.json", "port", "pid", "current", "briefs-root", "archive", "__pycache__",
})
EXTRA = pricing.EXTRA  # rollup shape lives in pricing (pure); aliased for telemetry
SAMPLES_CAP = pricing.SAMPLES_CAP

_LOCK_FH = None

def _resolve_root(invoked_file=None):
    env = os.environ.get("AGENT_MONITOR_DIR") or os.environ.get("BOARD_DIR")
    if env:
        return pathlib.Path(env).expanduser().resolve()
    invoked_parent = None
    if invoked_file is not None:
        invoked_parent = pathlib.Path(os.path.abspath(str(invoked_file))).parent
        if invoked_parent.resolve() != CODE_DIR:
            return invoked_parent
    elif sys.argv and sys.argv[0]:
        argv_parent = pathlib.Path(os.path.abspath(sys.argv[0])).parent
        if argv_parent.name == ".team-status":
            return argv_parent
    cwd = pathlib.Path.cwd()
    for base in (cwd, *cwd.parents):
        cand = base / ".team-status"
        if cand.is_dir():
            return cand.resolve()
    if invoked_parent is not None:
        return invoked_parent
    return (cwd / ".team-status").resolve()

def configure_paths(invoked_file=None):
    """Bind module-level path globals for the active board state directory."""
    global ROOT, CUR, SESS, INDEX_FILE, LOCK, PID_FILE, ITEM_PREFIX_RE
    ROOT = _resolve_root(invoked_file=invoked_file)
    CUR = ROOT / "current"
    SESS = ROOT / "sessions.json"
    INDEX_FILE = ROOT / "batches.json"
    LOCK = ROOT / ".lock"
    PID_FILE = ROOT / "pid"
    ITEM_PREFIX_RE = re.compile(os.environ.get("AGENT_MONITOR_ITEM_REGEX") or DEFAULT_ITEM_RE)
    return ROOT


configure_paths()

def die(msg): print(f"board: {msg}", file=sys.stderr); sys.exit(2)

def lock():
    """Serialise writers; load->mutate->rename is otherwise last-writer-wins."""
    global _LOCK_FH
    if modes.dry() and not LOCK.exists(): return None
    ROOT.mkdir(parents=True, exist_ok=True)
    _LOCK_FH = open(LOCK, "a+")
    fcntl.flock(_LOCK_FH, fcntl.LOCK_EX)
    return _LOCK_FH

def _try_lock():
    """Non-blocking `lock()`: return the open fd, or None when another writer holds it."""
    try: fh = open(LOCK, "a+")
    except OSError: return None
    try: fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB); return fh
    except OSError: fh.close(); return None

def session_id():
    for key in SESSION_ENV_VARS:
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return ""

def bindings():
    # `sessions.json` is a flat session-id -> batch map, not a status doc: corruption -> {}.
    try: doc = json.loads(SESS.read_text())
    except (OSError, ValueError, RecursionError): return {}
    return doc if isinstance(doc, dict) else {}

def extract_item_ids(text):
    ids = set()
    for m in ITEM_PREFIX_RE.finditer(text or ""):
        prefix = m.group(1).upper()
        ids.add(f"{prefix}-{m.group(2)}")
        for extra in re.findall(r"\d+", m.group(3) or ""):
            ids.add(f"{prefix}-{extra}")
    return sorted(ids)

def _scalar_ts(value): return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
def _sanitize_status_doc(doc):
    """Coerce wrong-typed fields rollups dereference; `None` when not a status doc."""
    if not isinstance(doc, dict): return None
    raw = doc.get("lanes") if isinstance(doc.get("lanes"), list) else []
    doc["lanes"] = lanes = [lane for lane in raw if isinstance(lane, dict)]
    str_keys = ("batch", "kind", "title", "updated", "repo", "base")
    lane_str_keys = ("id", "state", "session", "items", "note", "evidence", "owner", "priority", "merge_status")
    for obj, keys, required in ((doc, str_keys, ("batch",)), *((l, lane_str_keys, ("id",)) for l in lanes)):
        obj.update({key: "" for key in (*keys, *required)
                    if (key in required or key in obj) and not isinstance(obj.get(key), str)})
    if "ts" in doc: doc["ts"] = _scalar_ts(doc["ts"])
    for lane in lanes:
        lane.update({key: _scalar_ts(lane[key]) for key in ("at", "heartbeat_at") if key in lane})
        hist = lane["history"] if isinstance(lane.get("history"), list) else []
        if "history" in lane: lane["history"] = [ev for ev in hist if isinstance(ev, dict)]
    return doc
def _read_status_doc(path):
    """Parse + sanitize one status/index doc; `None` when unreadable or unparsable."""
    try: return _sanitize_status_doc(json.loads(path.read_text()))
    except (OSError, ValueError, RecursionError): return None

def iter_batches(exclude=None):
    found = []
    try:
        entries = list(ROOT.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in BLOCKED_ROOT_NAMES:
            continue
        if exclude and entry.name == exclude:
            continue
        sp = entry / "status.json"
        if not sp.is_file():
            continue
        doc = _read_status_doc(sp)
        if doc is not None:
            found.append((entry.name, doc))
    found.sort(key=lambda pair: (_scalar_ts(pair[1].get("ts")), pair[0]), reverse=True)
    return found

def is_live_batch(doc, now_ms=None):
    if doc.get("done"):
        return False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    ts = _scalar_ts(doc.get("ts"))
    return (now_ms - ts) < STALE_MS

def created_stamp(doc, fallback=None):
    val = doc.get("created") if isinstance(doc, dict) else None
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    return fallback if fallback is not None else int(time.time() * 1000)

def batch_item_map(doc):
    claimed = {}
    for lane in doc.get("lanes") or []:
        lid = lane.get("id", "")
        for item_id in extract_item_ids(lane.get("items", "")):
            claimed.setdefault(item_id, lid)
    return claimed
def batch_owners(batch): return sorted(sid for sid, b in bindings().items() if b == batch)


def _batch_session_lanes(batch, doc):
    """Map every session ID belonging to `batch` -> lane ID (or 'LEAD')."""
    smap = {}
    for sid in batch_owners(batch):
        smap[sid] = "LEAD"
    for lane in doc.get("lanes") or []:
        lid = lane.get("id", "")
        for ev in lane.get("history") or []:
            ch = ev.get("changes")
            if isinstance(ch, dict) and ch.get("session"):
                smap[ch["session"]] = lid
        if lane.get("session"):
            smap[lane["session"]] = lid
    return smap


def rebuild_index():
    """Atomically write workspace-wide .team-status/batches.json (caller holds lock)."""
    now_ms = int(time.time() * 1000)
    sess_map = bindings()
    by_batch = {}
    for sid, b in sess_map.items():
        by_batch.setdefault(b, []).append(sid)

    rows = []
    prices = pricing.load_prices(ROOT)
    for bid, doc in iter_batches():
        lanes = doc.get("lanes") or []
        states = {}
        for l in lanes:
            st = l.get("state", "q")
            states[st] = states.get(st, 0) + 1
        repos = _effective_repos(doc)
        kind = doc.get("kind") or "team"
        title = doc.get("title") or ""
        first_note = lanes[0].get("note", "") if len(lanes) == 1 else ""
        first_ev = lanes[0].get("evidence", "") if len(lanes) == 1 else ""
        row = {
            "batch": doc.get("batch") or bid,
            "kind": kind,
            "title": title,
            "done": bool(doc.get("done")),
            "live": is_live_batch(doc, now_ms),
            "created": created_stamp(doc, 0),
            "ts": doc.get("ts") or 0,
            "updated": doc.get("updated") or "",
            "repo": doc.get("repo") or "",
            "base": doc.get("base") or "",
            "repos": repos,
            "lane_count": len(lanes),
            "states": states,
            "items": sorted(batch_item_map(doc).keys()),
            "note": first_note,
            "evidence": first_ev,
            "lead_sessions": sorted(by_batch.get(bid, [])),
        }
        tok = pricing.sum_usage(doc, prices)
        if tok:
            row["tokens"] = tok
        burn = pricing.burn_rate(doc)
        if burn is not None:
            burn_row = {"rate": burn}
            budget = doc.get("budget")
            if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0 and burn > 0:
                used = int((tok or {}).get("in") or 0) + int((tok or {}).get("out") or 0)
                burn_row["eta_ms"] = max(0, int((budget - used) / burn * 1000))
            row["burn"] = burn_row
        if isinstance(doc.get("budget"), (int, float)) and not isinstance(doc.get("budget"), bool):
            row["budget"] = doc["budget"]
        if isinstance(doc.get("budget_cost"), (int, float)) and not isinstance(doc["budget_cost"], bool):
            row["budget_cost"] = doc["budget_cost"]
        row.update(lane_meta.row_meta(lanes))
        rows.append(row)
    payload = {
        "ts": now_ms,
        "updated": time.strftime("%H:%M"),
        "batches": rows,
        "thresholds": dict(THRESHOLDS),
    }
    if modes.suppress(INDEX_FILE):
        return payload
    from . import alerts  # lazy: alerts imports state (health.py lazy-import precedent)
    payload["alerts"] = alerts.evaluate_and_notify(now_ms)
    tmp = INDEX_FILE.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(INDEX_FILE)
    return payload


def index_refresh_ms(): return int(val) if (val := os.environ.get("BOARD_INDEX_REFRESH_MS") or "").isdigit() and int(val) > 0 else INDEX_REFRESH_MS


def refresh_index_if_stale(max_age_ms=None):
    """Refresh when a live batch exists and batches.json is older than the window; not safe under the board lock."""
    now_ms = int(time.time() * 1000)
    if not any(is_live_batch(doc, now_ms) for _, doc in iter_batches()): return None
    try: ts = int(json.loads(INDEX_FILE.read_text()).get("ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError): ts = 0
    if now_ms - ts < (index_refresh_ms() if max_age_ms is None else max_age_ms): return None
    if (fh := _try_lock()) is None: return None
    try: return rebuild_index()
    finally: fh.close()


def check_overlaps(item_ids, repo_names=None, exclude=None):
    """Return (live_item_conflicts, stale_item_overlaps, live_repo_overlaps)."""
    now_ms = int(time.time() * 1000)
    want_items = set(item_ids or ())
    want_repos = set(repo_names or ())
    live_items = []
    stale_items = []
    live_repos = []
    for bid, doc in iter_batches(exclude=exclude):
        if doc.get("done"):
            continue
        live = is_live_batch(doc, now_ms)
        if want_items:
            claimed = batch_item_map(doc)
            hit = sorted(want_items & set(claimed.keys()))
            if hit:
                entry = (bid, [(x, claimed[x]) for x in hit])
                if live:
                    live_items.append(entry)
                else:
                    stale_items.append(entry)
        if want_repos and live:
            other_repos = _effective_repos(doc)
            rhit = sorted(want_repos & set(other_repos.keys()))
            if rhit:
                live_repos.append((bid, [(r, other_repos.get(r, "")) for r in rhit]))
    return live_items, stale_items, live_repos

def bind(batch, update_current=True):
    """Bind the calling agent session to a batch, so concurrent leads never share one."""
    sid = session_id()
    if modes.dry():
        if update_current: modes.suppress(CUR)
        if sid: modes.suppress(SESS)
        return
    if update_current:
        tmp_cur = CUR.with_suffix(f".tmp.{os.getpid()}")
        tmp_cur.write_text(batch + "\n")
        tmp_cur.replace(CUR)
    if not sid:
        return
    m = bindings()
    m[sid] = batch
    tmp = SESS.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(m, indent=1) + "\n")
    tmp.replace(SESS)

def current_batch(for_write=False):
    env = os.environ.get("BOARD_BATCH")
    if env:
        return env
    sid = session_id()
    if sid:
        b = bindings().get(sid)
        if b:
            return b
        owned = [x for x in bindings().values()]
        die(f"this session ({sid}) owns no batch; pass --batch <batch> or run `board use <batch>` "
            f"(known: {', '.join(sorted(set(owned))) or 'none'})")
    if for_write:
        live = [bid for bid, doc in iter_batches() if is_live_batch(doc)]
        if len(live) > 1:
            die(f"multiple active batches ({', '.join(live)}); pass --batch <id> instead of relying on current")
        try:
            cur = CUR.read_text().strip()
        except OSError:
            cur = ""
        if cur:
            cur_doc = _batch_doc(cur)
            if cur_doc and is_live_batch(cur_doc):
                return cur
            if cur_doc is None:
                die(f"current points at unknown batch {cur!r}; pass --batch <batch>")
            if len(live) == 1:
                print(f"board: warning: current points at inactive batch {cur!r}; "
                      f"writing to the only live batch {live[0]!r} (pass --batch to override)",
                      file=sys.stderr)
                return live[0]
            die(f"current points at inactive batch {cur!r}; pass --batch {cur} to write to it explicitly")
    if CUR.exists():
        b = CUR.read_text().strip()
        if b:
            return b
    die("no batch for this shell; pass --batch <batch>, run `board use <batch>`, or `board init ...`")

def status_path(batch): return ROOT / batch / "status.json"
def _batch_doc(batch): return _read_status_doc(status_path(batch))
def load(batch):
    p = status_path(batch)
    if not p.exists():
        die(f"no board at {p}; run `board init` first")
    doc = _read_status_doc(p)
    if doc is None:
        die(f"batch {batch!r} status file {p} is unreadable or corrupt; inspect it or re-run `board init --batch {batch}`")
    return p, doc

def save(p, d, keep_ts=False):
    if modes.suppress(p):
        return
    if not keep_ts:
        d["ts"] = int(time.time() * 1000)
        d["updated"] = time.strftime("%H:%M")
    tmp = p.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(p)
    rebuild_index()

def find_lane(d, lid):
    for lane in d["lanes"]:
        if lane["id"] == lid:
            return lane
    return None

def lane_or_die(d, lid):
    lane = find_lane(d, lid)
    if lane is None:
        known = ", ".join(x["id"] for x in d["lanes"]) or "none"
        die(f"unknown lane {lid!r} (known: {known}); add it with --add")
    return lane

def parse_repos_spec(spec):
    repos = {}
    for chunk in spec.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            die(f"repo spec {chunk!r} must be repo=branch@sha")
        rname, rbase = chunk.split("=", 1)
        rname, rbase = rname.strip(), rbase.strip()
        if not rname:
            die(f"empty repo name in {chunk!r}")
        repos[rname] = rbase
    return repos

def sync_legacy_repo_fields(d):
    repos = d.get("repos") or {}
    if len(repos) == 1:
        rname, rbase = next(iter(repos.items()))
        d["repo"], d["base"] = rname, rbase
    elif len(repos) > 1:
        d["repo"] = ", ".join(repos.keys())
        d["base"] = ""

def _new_lane(lid, items, now, ts_str, state="q", actor="lead"):
    lane = {
        "id": lid, "repo": "", "items": items, "state": state,
        "brief": "", "branch": "", "worktree": "", "session": "",
        "evidence": "", "note": "", "at": now, "history": [],
    }
    events.append_event(lane, now, ts_str, type="init", actor=actor, kind="init")
    return lane

def _next_batch_id(prefix):
    base = f"{prefix}-{time.strftime('%Y%m%d-%H%M')}"
    if not status_path(base).exists():
        return base
    n = 2
    while status_path(f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"

def _format_item_hits(hits):
    return "; ".join(
        f"{bid} ({', '.join(f'{item}@{lid}' for item, lid in pairs)})"
        for bid, pairs in hits
    )

def _check_and_warn_overlaps(batch, item_ids, repo_names, allow_overlap=False):
    live_items, stale_items, live_repos = check_overlaps(item_ids, repo_names, exclude=batch)
    if stale_items:
        print(f"board: warning: stale open run(s) also list items: {_format_item_hits(stale_items)} "
              "(run `board --batch <old> --done` if abandoned)", file=sys.stderr)
    if live_repos:
        rdesc = "; ".join(
            f"{bid} ({', '.join(f'{r}@{b}' if b else r for r, b in rpairs)})"
            for bid, rpairs in live_repos
        )
        print(f"board: warning: active run(s) also target repo(s): {rdesc} "
              "(keep files disjoint and verify base HEAD before merging/committing)", file=sys.stderr)
    if live_items:
        msg = f"item overlap with active run(s): {_format_item_hits(live_items)}"
        if allow_overlap:
            print(f"board: warning: {msg} (--allow-overlap)", file=sys.stderr)
        else:
            die(f"{msg}; exclude overlapping items or pass --allow-overlap")

def coerce_state(raw):
    """Resolve a state alias, dying with the canonical usage string when unknown."""
    st = resolve(raw)
    if st is None:
        die(f"unknown state {raw!r}; use {STATE_USAGE}")
    return st

def apply_update(d, token):
    m = re.match(r"^([A-Z][A-Za-z0-9_.-]*)=([a-zA-Z-]+)(?::([^:]*))?(?::([^:]*))?$", token)
    if not m:
        die(f"bad lane update {token!r}; want ID=state[:evidence[:branch]]")
    lid, st, evidence, branch = m.groups()
    st = coerce_state(st)
    lane = lane_or_die(d, lid)
    lane["state"] = st
    if evidence is not None and evidence != "":
        lane["evidence"] = evidence
    if branch is not None and branch != "":
        lane["branch"] = branch
    return lid

def age_of(lane, d):
    m = int((time.time() * 1000 - (lane.get("at") or d.get("ts") or 0)) / 60000)
    return "" if m < 1 else f"{m}m"


def _effective_repos(d):
    repos = d.get("repos")
    if isinstance(repos, dict) and repos:
        return repos
    if d.get("repo"):
        return {d["repo"]: d.get("base", "")}
    return {}
