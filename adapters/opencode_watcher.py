#!/usr/bin/env python3
"""Read-only OpenCode SQLite watcher that feeds `board pulse` automatically.

Zero agent tokens, zero OpenCode plugin coupling, zero prompt changes.
Polls active (non-terminal) lanes in a workspace's .team-status/ directory,
inspects matching child sessions in ~/.local/share/opencode/opencode.db
(strictly read-only), and emits concise, secret-free activity milestones via
the session-locked `board pulse` CLI.

Usage:
  opencode_watcher.py start  [--board PATH]... [--db PATH] [--interval SEC]
                             [--idle-exit-after SEC] [--until-empty]
  opencode_watcher.py stop   [--board PATH]...
  opencode_watcher.py status [--board PATH]...
  opencode_watcher.py run    [--once] [--board PATH]... [--db PATH] [--interval SEC]
                             [--idle-exit-after SEC] [--until-empty]
"""
import json
import pathlib
import sqlite3
import sys
import time

_ADAPTERS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)

import _common  # noqa: E402
import drift  # noqa: E402
from _common import (  # noqa: E402
    BLOCKED_DIRS,
    CACHE_DROP_RATIO,
    HEARTBEAT_REFRESH_SEC,
    RECENT_DONE_MS,
    SHELL_PATTERNS,
    STALE_MS,
    TERMINAL_STATES,
    _basename,
    _last_state_transition_ms,
    _load_sessions_map,
    classify_tool,
    clean_env as _clean_env,
    collect_targets,
    compute_step_metrics,
    rekey_session,
    send_pulse,
    send_usage,
    should_emit_pulse,
)

PROG = "opencode-watcher"
PID_NAME = ".opencode-watcher.pid"
SCRIPT_MARKER = "opencode_watcher"
DEFAULT_DB = pathlib.Path.home() / ".local/share/opencode/opencode.db"
RELAUNCH_GRACE_MS = 60_000
REQUIRED_TABLES = {
    "session_v2": (
        "id", "parent_id", "agent", "time_busy", "time_idle", "idle_outcome",
        "time_updated", "tokens_input", "tokens_output", "tokens_reasoning",
        "tokens_cache_read", "model",
    ),
    "session_part": ("session_id", "ordinal", "type", "time_updated", "data"),
    "session_message": ("session_id", "type", "seq", "data"),
}


def die(msg):
    _common.die(msg, prog=PROG)


def resolve_board_and_state(board_arg=None):
    return _common.resolve_board_and_state(board_arg, prog=PROG)


def _pid_file(state_dir):
    return _common.pid_file(state_dir, PID_NAME)


def _is_watcher_pid(pid):
    return _common.is_adapter_pid(pid, SCRIPT_MARKER, subcommand="run")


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


def _row_get(row, key, default=None):
    """sqlite3.Row raises IndexError on unknown keys; plain dicts raise KeyError."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def session_model(row):
    """Normalize session_v2.model to a stable string key, or None.

    OpenCode stores `{"id": "...", "providerID": "..."}` JSON; other shapes
    (plain strings, NULL) pass through or drop. Never raises.
    """
    raw = _row_get(row, "model")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if isinstance(data, dict):
            pid = data.get("providerID") or data.get("provider")
            mid = data.get("id") or data.get("modelID")
            if pid and mid:
                return f"{pid}/{mid}"
            if mid:
                return str(mid)
        return None
    return raw


def check_schema(db_path):
    """Return a drift detail when the documented read-subset is missing, else None."""
    return drift.schema_drift_detail(db_path, REQUIRED_TABLES)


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
                "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, model "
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
            step_pairs = []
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
                step_pairs.append((inp, cr))
            metrics = compute_step_metrics(step_pairs)
            if metrics:
                out[sid] = metrics
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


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
    reporter = drift.for_state(state_dir, PID_NAME, PROG)
    reported = False
    if not db_path.is_file():
        reporter.report("source-missing", f"database not found: {db_path}")
        reported = True
    else:
        problem = check_schema(db_path)
        if problem:
            reporter.report("sqlite-schema", problem)
            reported = True
    try:
        snap = query_sessions(db_path, all_sids, part_sids=pulse_sids)
    except sqlite3.Error as exc:
        if drift.is_transient_sqlite_error(exc) or reported:
            return 0
        reporter.report("sqlite-schema", f"query failed: {exc}")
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
        if should_emit_pulse(cache.get(key), activity, db_upd, is_running, now_mono):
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
        model = session_model(sess_row)
        known = usage_cache.get(ukey)
        if known is None:
            ex = existing_usage.get(ukey)
            known = (ex, None) if ex else None
        if known is None or tup != known[0] or model != known[1]:
            pending.append((bid, lid, sid, ukey, tup, model))
        elif ukey not in usage_cache:
            usage_cache[ukey] = (tup, model)

    if pending:
        try:
            metrics = query_step_metrics(db_path, [sid for _, _, sid, _, _, _ in pending])
        except sqlite3.Error:
            metrics = {}
        for bid, lid, sid, ukey, tup, model in pending:
            send_usage(board_bin, state_dir, bid, lid, sid, *tup, metrics.get(sid), model=model)
            usage_cache[ukey] = (tup, model)
            sent += 1

    for stale_key in list(cache.keys()):
        if stale_key not in active_keys:
            del cache[stale_key]
    for stale_ukey in list(usage_cache.keys()):
        if stale_ukey not in active_usage_keys:
            del usage_cache[stale_ukey]
    if not reported:
        reporter.ok()
    return sent


def parse_common(args):
    opts = _common.parse_watcher_args(
        args, source_flag="--db", source_default=DEFAULT_DB, prog=PROG
    )
    opts["db"] = opts.pop("source")
    return opts


def _resolve_pairs(opts):
    pairs, warnings = _common.resolve_boards_and_state(opts["boards"], prog=PROG)
    for warning in warnings:
        print(warning, file=sys.stderr)
    return pairs


def _idle_window(opts):
    return opts["idle_exit_after"] or (120.0 if opts["until_empty"] else 0.0)


def cmd_run(args):
    opts = parse_common(args)
    pairs = _resolve_pairs(opts)
    db_path = pathlib.Path(opts["db"]).expanduser()
    window = _idle_window(opts)
    caches = {str(state_dir): ({}, {}) for _, state_dir in pairs}

    def step_fn():
        counts = {}
        for board_bin, state_dir in pairs:
            cache, usage_cache = caches[str(state_dir)]
            counts[str(state_dir)] = poll_once(
                board_bin, state_dir, db_path, cache, usage_cache)
        return counts

    if opts["once"]:
        print(f"updated {sum(step_fn().values())} item(s)")
        return
    _common.run_daemon_loop(
        [state_dir for _, state_dir in pairs], PID_NAME, step_fn, opts["interval"],
        idle_exit_after=window,
        live_fn=lambda: sum(_common.count_live_batches(d) for _, d in pairs),
    )


def cmd_start(args):
    opts = parse_common(args)
    pairs = _resolve_pairs(opts)
    window = _idle_window(opts)
    child_args = []
    for board_bin, _ in pairs:
        child_args.extend(["--board", str(board_bin)])
    child_args.extend(["--db", opts["db"], "--interval", str(opts["interval"])])
    if window > 0:
        child_args.extend(["--idle-exit-after", f"{window:g}"])
    detail = "bound: " + ", ".join(_common.workspace_slug(d) for _, d in pairs)
    _common.start_daemon(
        __file__, [d for _, d in pairs], PID_NAME, SCRIPT_MARKER, PROG,
        child_args, subcommand="run", detail=detail,
    )


def cmd_stop(args):
    opts = parse_common(args)
    pairs = _resolve_pairs(opts)
    _common.stop_daemon(
        [d for _, d in pairs], PID_NAME, SCRIPT_MARKER, PROG, subcommand="run")


def cmd_status(args):
    opts = parse_common(args)
    pairs = _resolve_pairs(opts)
    _common.status_daemon(
        [d for _, d in pairs], PID_NAME, SCRIPT_MARKER, subcommand="run")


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
