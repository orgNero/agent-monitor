#!/usr/bin/env python3
"""Read-only OpenCode SQLite watcher that feeds `board pulse` automatically.

Zero agent tokens, zero OpenCode plugin coupling, zero prompt changes.
Polls active (non-terminal) lanes in a workspace's .team-status/ directory,
inspects matching child sessions in ~/.local/share/opencode/opencode.db
(strictly read-only), and emits concise, secret-free activity milestones via
the session-locked `board pulse` CLI.

Usage:
  opencode_watcher.py start  [--board PATH] [--db PATH] [--interval SEC]
  opencode_watcher.py stop   [--board PATH]
  opencode_watcher.py status [--board PATH]
  opencode_watcher.py run    [--once] [--board PATH] [--db PATH] [--interval SEC]
"""
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = pathlib.Path.home() / ".local/share/opencode/opencode.db"
TERMINAL_STATES = frozenset({"d", "e", "x"})
STALE_MS = 12 * 3600 * 1000
RECENT_DONE_MS = 10 * 60 * 1000
RELAUNCH_GRACE_MS = 60_000
HEARTBEAT_REFRESH_SEC = 30.0
CACHE_DROP_RATIO = 0.7
BLOCKED_DIRS = frozenset({"briefs", "worktrees", "__pycache__"})

SHELL_PATTERNS = (
    (re.compile(r"\b(pytest|unittest|vitest|jest|cargo\s+test|go\s+test)\b"), "running tests"),
    (re.compile(r"\b(ruff|ratchet|lint-imports|gitleaks|mypy|flake8|eslint|pre-commit)\b"), "running lint gate"),
    (re.compile(r"\bgit\b[^\n]*\bcommit\b"), "committing changes"),
    (re.compile(r"\bgit\b[^\n]*\bmerge\b"), "merging branch"),
    (re.compile(r"\bgit\b[^\n]*\b(diff|log|status|show|rev-parse)\b"), "inspecting git"),
    (re.compile(r"\bregister_locate\b"), "locating issue notes"),
)


def die(msg):
    print(f"opencode-watcher: {msg}", file=sys.stderr)
    sys.exit(2)


def resolve_board_and_state(board_arg=None):
    if board_arg:
        board_bin = pathlib.Path(board_arg).expanduser()
    elif os.environ.get("AGENT_BOARD_DIR") or os.environ.get("BOARD_DIR"):
        state = pathlib.Path(os.environ.get("AGENT_BOARD_DIR") or os.environ["BOARD_DIR"]).expanduser().resolve()
        cand = state / "board"
        board_bin = cand if cand.exists() else (pathlib.Path(__file__).resolve().parent.parent / "board")
        return board_bin, state
    else:
        cwd = pathlib.Path.cwd()
        found = None
        for base in (cwd, *cwd.parents):
            cand = base / ".team-status" / "board"
            if cand.exists():
                found = cand
                break
        if found is None:
            die("could not locate .team-status/board; pass --board /path/to/.team-status/board")
        board_bin = found
    state = pathlib.Path(os.path.abspath(str(board_bin))).parent
    if not board_bin.exists():
        die(f"board binary not found at {board_bin}")
    return board_bin, state


def _pid_file(state_dir):
    return state_dir / ".opencode-watcher.pid"


def _is_watcher_pid(pid):
    proc_cmd = pathlib.Path(f"/proc/{pid}/cmdline")
    if proc_cmd.exists():
        try:
            cmdline = proc_cmd.read_bytes().decode("utf-8", "ignore")
        except OSError:
            return False
    else:
        try:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                               capture_output=True, text=True, timeout=2)
            if r.returncode != 0:
                return False
            cmdline = r.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    return "opencode_watcher" in cmdline and "run" in cmdline


def _basename(path_val):
    if not path_val or not isinstance(path_val, str):
        return ""
    name = pathlib.PurePosixPath(path_val.replace("\\", "/")).name
    return name[:48] if name else ""


def classify_tool(tool_name, tool_input, tool_status=""):
    tool = (tool_name or "").lower()
    inp = tool_input if isinstance(tool_input, dict) else {}

    if tool in ("edit", "write", "patch", "apply_patch"):
        target = _basename(inp.get("filePath") or inp.get("path") or inp.get("file"))
        label = f"editing {target}" if target else "editing files"
    elif tool in ("read", "view"):
        target = _basename(inp.get("filePath") or inp.get("path") or inp.get("file"))
        label = f"reading {target}" if target else "reading files"
    elif tool in ("grep", "glob", "search", "find"):
        label = "searching codebase"
    elif tool == "skill":
        label = "loading skill"
    elif tool in ("subagent", "task"):
        label = "delegating subagent"
    elif tool == "question":
        label = "waiting on question"
    elif tool == "execute":
        label = "running script"
    elif tool in ("shell", "bash"):
        cmd = str(inp.get("command") or "")
        label = "running shell"
        for pat, desc in SHELL_PATTERNS:
            if pat.search(cmd):
                label = desc
                break
    elif tool:
        label = f"running {tool}"
    else:
        label = "working"

    if tool_status == "error":
        label += " (error)"
    return label


def classify_session(sess_row, part_row):
    """Return (activity_label, is_running_tool, time_updated)."""
    time_busy = sess_row["time_busy"] or 0
    time_idle = sess_row["time_idle"] or 0
    time_upd = sess_row["time_updated"] or 0
    outcome = (sess_row["idle_outcome"] or "").lower()

    if time_idle and time_idle >= time_busy:
        if outcome in ("failed", "error"):
            return "session error", False, time_upd
        if outcome in ("aborted", "cancelled", "canceled"):
            return "session aborted", False, time_upd
        if outcome == "succeeded":
            return "finished turn (awaiting lead)", False, time_upd
        return "idle", False, time_upd

    if part_row is None:
        return "starting", False, time_upd

    ptype = part_row["type"] or ""
    part_upd = part_row["time_updated"] or time_upd
    try:
        pdata = json.loads(part_row["data"]) if part_row["data"] else {}
    except ValueError:
        pdata = {}

    if ptype == "tool":
        tname = pdata.get("tool") or pdata.get("name") or ""
        tstate = pdata.get("state") if isinstance(pdata.get("state"), dict) else {}
        tstatus = (tstate.get("status") or "").lower()
        tinp = tstate.get("input", pdata.get("input"))
        label = classify_tool(tname, tinp, tstatus)
        return label, tstatus in ("running", "pending"), max(time_upd, part_upd)
    if ptype == "reasoning":
        return "thinking", False, max(time_upd, part_upd)
    if ptype == "text":
        return "writing response", False, max(time_upd, part_upd)
    return "working", False, max(time_upd, part_upd)


def _load_sessions_map(state_dir):
    try:
        raw = json.loads((state_dir / "sessions.json").read_text())
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _last_state_transition_ms(lane):
    """Return the newest board state transition for a lane (0 if it never reopened).

    Only events carrying `from` are transitions; init and pulse/decision events do not.
    """
    last = 0
    for ev in lane.get("history") or []:
        if not isinstance(ev, dict) or not ev.get("from"):
            continue
        try:
            at = int(ev.get("at") or 0)
        except (TypeError, ValueError):
            continue
        last = max(last, at)
    return last


def collect_targets(state_dir):
    """Return (pulse_targets, usage_targets, existing_usage, batch_meta) across active & recently done runs."""
    now_ms = int(time.time() * 1000)
    sess_by_batch = {}
    for sid, bid in _load_sessions_map(state_dir).items():
        sess_by_batch.setdefault(bid, []).append(sid)

    pulse_targets = []
    usage_targets = []
    existing_usage = {}
    batch_meta = {}
    try:
        entries = list(state_dir.iterdir())
    except OSError:
        return pulse_targets, usage_targets, existing_usage, batch_meta

    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in BLOCKED_DIRS:
            continue
        sp = entry / "status.json"
        if not sp.is_file():
            continue
        try:
            doc = json.loads(sp.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        ts = doc.get("ts") or 0
        done = bool(doc.get("done"))
        is_live = (not done) and ((now_ms - ts) < STALE_MS)
        is_recent_done = done and ((now_ms - ts) < RECENT_DONE_MS)
        if not is_live and not is_recent_done:
            continue

        bid = doc.get("batch") or entry.name
        lead_sids = list(sess_by_batch.get(bid, []))
        smap = {}
        for lsid in lead_sids:
            smap[lsid] = "LEAD"
        for lane in doc.get("lanes") or []:
            lid = lane.get("id", "")
            for ev in lane.get("history") or []:
                ch = ev.get("changes")
                if isinstance(ch, dict) and ch.get("session"):
                    smap[ch["session"]] = lid
            sid = (lane.get("session") or "").strip()
            if sid:
                smap[sid] = lid
                if is_live and lane.get("state") not in TERMINAL_STATES:
                    pulse_targets.append((bid, lid, sid, _last_state_transition_ms(lane)))
        for sid, lid in smap.items():
            usage_targets.append((bid, lid, sid))
        batch_meta[bid] = {"leads": lead_sids, "recorded": set(smap.keys())}
        usage_doc = doc.get("usage")
        if isinstance(usage_doc, dict):
            for sid, rec in usage_doc.items():
                if isinstance(rec, dict):
                    existing_usage[(bid, sid)] = (
                        int(rec.get("in") or 0),
                        int(rec.get("out") or 0),
                        int(rec.get("cache") or 0),
                        int(rec.get("reasoning") or 0),
                    )
    return pulse_targets, usage_targets, existing_usage, batch_meta


def query_sessions(db_path, session_ids, part_sids=None):
    """Read-only SQLite lookup of session_v2 (+ latest session_part for part_sids)."""
    if not session_ids or not db_path.is_file():
        return {}
    want_parts = set(part_sids) if part_sids is not None else set(session_ids)
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        out = {}
        for sid in session_ids:
            sess = cur.execute(
                "SELECT id, time_busy, time_idle, idle_outcome, time_updated, "
                "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read "
                "FROM session_v2 WHERE id = ?",
                (sid,),
            ).fetchone()
            if not sess:
                continue
            part = None
            if sid in want_parts:
                part = cur.execute(
                    "SELECT type, time_updated, data FROM session_part "
                    "WHERE session_id = ? ORDER BY time_updated DESC, ordinal DESC LIMIT 1",
                    (sid,),
                ).fetchone()
            out[sid] = (sess, part)
        return out
    finally:
        conn.close()


def find_relaunched_session(db_path, lead_sids, after_ms, excluded_sids):
    """Return the single unrecorded child of a lead launched after `after_ms`.

    Read-only and optimistic: returns None on zero or multiple candidates, on
    any sqlite error, or when there is nothing to query.
    """
    if not lead_sids or not db_path.is_file():
        return None
    excluded = {sid for sid in excluded_sids or () if sid}
    leads = [sid for sid in lead_sids if sid]
    if not leads:
        return None
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    except sqlite3.Error:
        return None
    try:
        placeholders = ", ".join("?" for _ in leads)
        rows = conn.execute(
            "SELECT id FROM session_v2 WHERE parent_id IN (" + placeholders + ") "
            "AND COALESCE(time_busy, time_updated, 0) > ?",
            (*leads, int(after_ms or 0)),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    candidates = [row[0] for row in rows if row[0] and row[0] not in excluded
                  and row[0] not in leads]
    if len(candidates) == 1:
        return candidates[0]
    return None


def query_step_metrics(db_path, session_ids):
    """Derive per-session cache-health metrics from assistant step rows.

    OpenCode keeps only cumulative token totals on session_v2, so a prompt-cache
    eviction is invisible there; per-step `tokens.cache.read` lives on
    session_message. Returns {sid: {"peak_ctx", "cache_drops", "cold_in",
    "steps"}} and omits any session with no assistant row carrying tokens, so
    absence stays distinguishable from a real zero-drop session.

    `cold_in` estimates the tokens a warm cache would have served on a step
    whose cache read collapsed below CACHE_DROP_RATIO of the previous step's
    context: `max(0, min(prev_ctx, ctx) - cr)` where `ctx = input + cache.read`
    is the current prompt context and `prev_ctx` the previous one. Bounding by
    both contexts keeps the estimate within the current step's uncached input
    and within the previous step's actual context.

    Known limitation: this only runs for sessions whose cumulative totals
    changed in the same poll, so a session already at rest is not backfilled
    with metrics until its next step.
    """
    if not session_ids or not db_path.is_file():
        return {}
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    except sqlite3.Error:
        return {}
    try:
        cur = conn.cursor()
        out = {}
        for sid in session_ids:
            peak_ctx = cache_drops = cold_in = steps = 0
            prev_ctx = 0
            rows = cur.execute(
                "SELECT data FROM session_message "
                "WHERE session_id = ? AND type = 'assistant' ORDER BY seq",
                (sid,),
            )
            for (data,) in rows:
                try:
                    payload = json.loads(data) if data else {}
                except ValueError:
                    continue
                tokens = payload.get("tokens") if isinstance(payload, dict) else None
                if not isinstance(tokens, dict):
                    continue
                try:
                    cache = tokens.get("cache")
                    cache = cache if isinstance(cache, dict) else {}
                    inp = int(tokens.get("input") or 0)
                    cr = int(cache.get("read") or 0)
                except (ValueError, TypeError, AttributeError):
                    continue
                ctx = inp + cr
                peak_ctx = max(peak_ctx, ctx)
                steps += 1
                if prev_ctx > 0 and cr < CACHE_DROP_RATIO * prev_ctx:
                    cache_drops += 1
                    cold_in += max(0, min(prev_ctx, ctx) - cr)
                prev_ctx = ctx
            if steps:
                out[sid] = {
                    "peak_ctx": peak_ctx,
                    "cache_drops": cache_drops,
                    "cold_in": cold_in,
                    "steps": steps,
                }
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _clean_env(state_dir):
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("AGENT_BOARD_SESSION_ID", "OPENCODE_SESSION_ID",
                     "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "BOARD_BATCH")
    }
    env["AGENT_BOARD_DIR"] = str(state_dir)
    return env


def send_pulse(board_bin, state_dir, batch, lane, sid, activity):
    subprocess.run(
        [sys.executable, str(board_bin), "pulse",
         "--batch", batch, "--lane", lane, "--session", sid, activity],
        env=_clean_env(state_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )


def rekey_session(board_bin, state_dir, batch, lane, sid):
    """Ask the board CLI to repoint a lane at a relaunched child (atomic under the board lock)."""
    try:
        r = subprocess.run(
            [sys.executable, str(board_bin), "--batch", batch, "--session", lane, sid],
            env=_clean_env(state_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def send_usage(board_bin, state_dir, batch, lane, sid, tok_in, tok_out, tok_cache, tok_reasoning,
               metrics=None):
    cmd = [
        sys.executable, str(board_bin), "usage",
        "--batch", batch, "--lane", lane, "--session", sid,
        "--in", str(tok_in), "--out", str(tok_out),
        "--cache", str(tok_cache), "--reasoning", str(tok_reasoning),
    ]
    if metrics:
        for name in ("peak_ctx", "cache_drops", "cold_in", "steps"):
            val = metrics.get(name)
            if val is not None:
                cmd.extend(["--" + name.replace("_", "-"), str(val)])
    subprocess.run(
        cmd,
        env=_clean_env(state_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )


def poll_once(board_bin, state_dir, db_path, cache, usage_cache=None):
    if usage_cache is None:
        usage_cache = {}
    pulse_targets, usage_targets, existing_usage, batch_meta = collect_targets(state_dir)
    if not pulse_targets and not usage_targets:
        cache.clear()
        usage_cache.clear()
        return 0

    pulse_sids = {sid for _, _, sid, _ in pulse_targets}
    all_sids = sorted(pulse_sids | {sid for _, _, sid in usage_targets})
    try:
        snap = query_sessions(db_path, all_sids, part_sids=pulse_sids)
    except sqlite3.Error:
        return 0

    now_mono = time.monotonic()
    sent = 0
    active_keys = set()
    claimed = set()
    for bid, lid, sid, transition_ms in pulse_targets:
        row_pair = snap.get(sid)
        if not row_pair:
            continue
        sess_row = row_pair[0]
        time_busy = sess_row["time_busy"] or 0
        time_idle = sess_row["time_idle"] or 0
        time_upd = sess_row["time_updated"] or 0
        if bool(time_idle) and time_idle >= time_busy and transition_ms > time_upd:
            # The lane was reopened after its recorded child went idle: that child
            # is finished, so look for the replacement launched by the lead.
            meta = batch_meta.get(bid) or {}
            excluded = set(meta.get("recorded") or ()) | {sid}
            alt = find_relaunched_session(
                db_path,
                meta.get("leads") or [],
                max(time_upd, transition_ms - RELAUNCH_GRACE_MS),
                excluded,
            )
            alt_pair = None
            if alt and alt not in claimed and alt not in excluded:
                try:
                    alt_pair = query_sessions(db_path, [alt], part_sids={alt}).get(alt)
                except sqlite3.Error:
                    alt_pair = None
            if alt_pair and rekey_session(board_bin, state_dir, bid, lid, alt):
                claimed.add(alt)
                snap[alt] = alt_pair
                usage_targets.append((bid, lid, alt))
                sid, row_pair = alt, alt_pair
            else:
                # Ambiguous or unfixable relaunch: never pulse the finished child.
                continue
        key = (bid, lid, sid)
        active_keys.add(key)
        activity, is_running, db_upd = classify_session(*row_pair)
        prev = cache.get(key)
        should_send = False
        if prev is None:
            should_send = True
        else:
            prev_act, prev_upd, prev_mono = prev
            if activity != prev_act:
                should_send = True
            elif (now_mono - prev_mono) >= HEARTBEAT_REFRESH_SEC and (db_upd > prev_upd or is_running):
                should_send = True
        if should_send:
            send_pulse(board_bin, state_dir, bid, lid, sid, activity)
            cache[key] = (activity, db_upd, now_mono)
            sent += 1

    active_usage_keys = set()
    pending = []
    for bid, lid, sid in usage_targets:
        ukey = (bid, sid)
        active_usage_keys.add(ukey)
        row_pair = snap.get(sid)
        if not row_pair:
            continue
        sess_row = row_pair[0]
        tup = (
            int(sess_row["tokens_input"] or 0),
            int(sess_row["tokens_output"] or 0),
            int(sess_row["tokens_cache_read"] or 0),
            int(sess_row["tokens_reasoning"] or 0),
        )
        if tup == (0, 0, 0, 0):
            continue
        known = usage_cache.get(ukey) or existing_usage.get(ukey)
        if tup != known:
            pending.append((bid, lid, sid, ukey, tup))
        elif ukey not in usage_cache:
            usage_cache[ukey] = tup

    if pending:
        try:
            metrics = query_step_metrics(db_path, [sid for _, _, sid, _, _ in pending])
        except sqlite3.Error:
            metrics = {}
        for bid, lid, sid, ukey, tup in pending:
            send_usage(board_bin, state_dir, bid, lid, sid, *tup, metrics.get(sid))
            usage_cache[ukey] = tup
            sent += 1

    for stale_key in list(cache.keys()):
        if stale_key not in active_keys:
            del cache[stale_key]
    for stale_ukey in list(usage_cache.keys()):
        if stale_ukey not in active_usage_keys:
            del usage_cache[stale_ukey]
    return sent


def parse_common(args):
    opts = {"board": None, "db": str(DEFAULT_DB), "interval": 2.0, "once": False}
    i = 0
    while i < len(args):
        if args[i] == "--once":
            opts["once"] = True
            i += 1
        elif args[i] == "--board" and i + 1 < len(args):
            opts["board"] = args[i + 1]
            i += 2
        elif args[i] == "--db" and i + 1 < len(args):
            opts["db"] = args[i + 1]
            i += 2
        elif args[i] == "--interval" and i + 1 < len(args):
            opts["interval"] = max(0.5, float(args[i + 1]))
            i += 2
        else:
            die(f"unknown argument {args[i]!r}")
    return opts


def cmd_run(args):
    opts = parse_common(args)
    board_bin, state_dir = resolve_board_and_state(opts["board"])
    db_path = pathlib.Path(opts["db"]).expanduser()
    cache = {}
    usage_cache = {}
    if opts["once"]:
        n = poll_once(board_bin, state_dir, db_path, cache, usage_cache)
        print(f"updated {n} item(s)")
        return

    pid_file = _pid_file(state_dir)
    pid_file.write_text(f"{os.getpid()}\n")

    def _stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while True:
            poll_once(board_bin, state_dir, db_path, cache, usage_cache)
            time.sleep(opts["interval"])
    finally:
        try:
            if pid_file.exists() and pid_file.read_text().strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


def cmd_start(args):
    opts = parse_common(args)
    board_bin, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                print(f"opencode-watcher already running (pid {pid})")
                return
        except ValueError:
            pass
    proc = subprocess.Popen(
        [sys.executable, str(pathlib.Path(__file__).resolve()), "run",
         "--board", str(board_bin), "--db", opts["db"], "--interval", str(opts["interval"])],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    for _ in range(20):
        if pid_file.exists() and pid_file.read_text().strip() == str(proc.pid):
            break
        time.sleep(0.05)
    print(f"started opencode-watcher (pid {proc.pid})")


def cmd_stop(args):
    opts = parse_common(args)
    _, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    stopped = False
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                os.kill(pid, signal.SIGTERM)
                for _ in range(30):
                    if not _is_watcher_pid(pid):
                        break
                    time.sleep(0.05)
                stopped = True
        except (ValueError, OSError):
            pass
        try:
            pid_file.unlink()
        except OSError:
            pass
    print("stopped opencode-watcher" if stopped else "no opencode-watcher running")


def cmd_status(args):
    opts = parse_common(args)
    _, state_dir = resolve_board_and_state(opts["board"])
    pid_file = _pid_file(state_dir)
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            if _is_watcher_pid(pid):
                print(f"running (pid {pid})")
                return
        except ValueError:
            pass
    print("stopped")


def main(argv):
    if not argv:
        die(__doc__)
    sub = argv[0]
    if sub == "start":
        return cmd_start(argv[1:])
    if sub == "stop":
        return cmd_stop(argv[1:])
    if sub == "status":
        return cmd_status(argv[1:])
    if sub == "run":
        return cmd_run(argv[1:])
    die(f"unknown subcommand {sub!r}; use start | stop | status | run")


if __name__ == "__main__":
    main(sys.argv[1:])
