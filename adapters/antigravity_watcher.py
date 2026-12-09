#!/usr/bin/env python3
"""Read-only Antigravity transcript watcher that feeds `board pulse` and `board usage`.

Zero agent tokens, stdlib-only, zero prompt changes. Polls active (non-terminal)
lanes in a workspace's .team-status/ directory, reads matching conversation
transcripts under ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl
(strictly read-only), and emits concise, secret-free activity milestones and
token/cache-health metrics via the session-locked `board pulse` and `board usage` CLIs.

Usage:
  antigravity_watcher.py start  [--board PATH] [--brain PATH] [--interval SEC]
  antigravity_watcher.py stop   [--board PATH]
  antigravity_watcher.py status [--board PATH]
  antigravity_watcher.py run    [--once] [--board PATH] [--brain PATH] [--interval SEC]
"""
import json
import os
import pathlib
import sys
import time

_ADAPTERS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)

import _common  # noqa: E402
import drift  # noqa: E402
from _common import (  # noqa: E402
    classify_tool,
    collect_targets,
    compute_step_metrics,
    extract_usage_tokens,
    parse_timestamp_ms,
    send_pulse,
    send_usage,
    should_emit_pulse,
)

PROG = "antigravity-watcher"
PID_NAME = ".antigravity-watcher.pid"
SCRIPT_MARKER = "antigravity_watcher"
_META_TOOLS = frozenset({"update_focus", "update_steps"})


def default_brain_dir():
    app_data = (os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "").strip()
    if app_data:
        return pathlib.Path(app_data).expanduser() / "brain"
    return pathlib.Path.home() / ".gemini" / "antigravity" / "brain"


DEFAULT_BRAIN_DIR = default_brain_dir()


def _safe_session_id(sid):
    return bool(sid) and "/" not in sid and "\\" not in sid and ".." not in sid


def find_session_file(brain_dir, sid, path_cache=None):
    """Locate `<sid>/.system_generated/logs/transcript.jsonl` read-only under `brain_dir`."""
    if not _safe_session_id(sid) or not brain_dir.is_dir():
        return None
    if path_cache is not None:
        cached = path_cache.get(sid)
        if cached is not None and cached.is_file():
            return cached

    candidates = (
        brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl",
        brain_dir / sid / "transcript.jsonl",
    )
    for cand in candidates:
        if cand.is_file():
            if path_cache is not None:
                path_cache[sid] = cand
            return cand
    return None


def _merge_usage(prev, cur):
    if prev is None:
        return cur
    return tuple(max(a, b) for a, b in zip(prev, cur))


def _pick_tool_call(tool_calls):
    """Return `(name, args)` for the most informative tool call in a planner step."""
    valid = [tc for tc in tool_calls if isinstance(tc, dict) and tc.get("name")]
    if not valid:
        return None
    primary = [tc for tc in valid if str(tc.get("name")).strip().lower() not in _META_TOOLS]
    chosen = primary[-1] if primary else valid[-1]
    tname = chosen.get("name") or ""
    targs = chosen.get("args")
    if targs is None:
        targs = chosen.get("arguments")
    if targs is None:
        targs = chosen.get("input")
    return tname, targs


def parse_transcript(path):
    """Parse an Antigravity `transcript.jsonl` file read-only into activity + usage snapshot."""
    try:
        st = path.stat()
    except OSError:
        return None
    mtime_ms = int(st.st_mtime * 1000)

    activity = "starting"
    is_running = False
    updated_ms = mtime_ms
    last_tool = None
    usage_by_step = {}
    step_order = []
    records = {"total": 0, "recognized": 0}

    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line_idx, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    continue
                records["total"] += 1

                ts_ms = parse_timestamp_ms(
                    entry.get("created_at") or entry.get("timestamp"), updated_ms
                )
                updated_ms = max(updated_ms, ts_ms)
                etype = (entry.get("type") or "").upper()
                status = (entry.get("status") or "").upper()

                if etype == "PLANNER_RESPONSE":
                    records["recognized"] += 1
                    u_tup = extract_usage_tokens(entry)
                    if u_tup is not None:
                        skey = entry.get("step_index")
                        if skey is None:
                            skey = f"line-{line_idx}"
                        if skey not in usage_by_step:
                            step_order.append(skey)
                        usage_by_step[skey] = _merge_usage(usage_by_step.get(skey), u_tup)

                    if status in ("ERROR", "FAILED"):
                        activity = "session error"
                        is_running = False
                        last_tool = None
                        continue
                    if status in ("CANCELED", "CANCELLED", "ABORTED"):
                        activity = "session aborted"
                        is_running = False
                        last_tool = None
                        continue

                    tool_calls = entry.get("tool_calls")
                    picked = _pick_tool_call(tool_calls) if isinstance(tool_calls, list) else None
                    if picked:
                        last_tool = picked
                        activity = classify_tool(picked[0], picked[1], "running")
                        is_running = True
                    elif status == "DONE" and entry.get("content"):
                        last_tool = None
                        activity = "finished turn (awaiting lead)"
                        is_running = False
                    elif entry.get("thinking"):
                        activity = "thinking"
                        is_running = status == "RUNNING"
                    else:
                        activity = "working"
                        is_running = status == "RUNNING"

                elif etype == "GENERIC":
                    records["recognized"] += 1
                    if status == "RUNNING":
                        is_running = True
                    elif status in ("ERROR", "FAILED"):
                        if last_tool:
                            activity = classify_tool(last_tool[0], last_tool[1], "error")
                        else:
                            activity = "tool error"
                        is_running = False
                    elif status == "DONE" and last_tool:
                        activity = classify_tool(last_tool[0], last_tool[1], "")
                        is_running = False

                elif etype == "USER_INPUT":
                    records["recognized"] += 1
                    last_tool = None
                    if activity == "finished turn (awaiting lead)":
                        activity = "working"
                    is_running = True
    except OSError:
        return None

    tot_in = tot_out = tot_cache = tot_reas = 0
    step_pairs = []
    for skey in step_order:
        u_in, u_out, u_cache, u_reas = usage_by_step[skey]
        tot_in += u_in
        tot_out += u_out
        tot_cache += u_cache
        tot_reas += u_reas
        step_pairs.append((u_in, u_cache))

    return {
        "activity": activity,
        "is_running": is_running,
        "updated_ms": updated_ms,
        "usage": (tot_in, tot_out, tot_cache, tot_reas),
        "metrics": compute_step_metrics(step_pairs),
        "records": records,
    }


def _load_snapshot(brain_dir, sid, path_cache, file_cache):
    path = find_session_file(brain_dir, sid, path_cache=path_cache)
    if path is None:
        return None
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    cached = file_cache.get(sid)
    if cached is not None and cached[0] == path and cached[1] == sig:
        return cached[2]
    snap = parse_transcript(path)
    if snap is not None:
        file_cache[sid] = (path, sig, snap)
    return snap


def poll_once(board_bin, state_dir, brain_dir, cache, usage_cache=None, file_cache=None):
    if usage_cache is None:
        usage_cache = {}
    if file_cache is None:
        file_cache = {}
    path_cache = {}
    pulse_targets, usage_targets, existing_usage, _ = collect_targets(state_dir)
    if not pulse_targets and not usage_targets:
        cache.clear()
        usage_cache.clear()
        file_cache.clear()
        return 0

    all_sids = sorted(
        {sid for _, _, sid, _ in pulse_targets} | {sid for _, _, sid in usage_targets}
    )
    snaps = {}
    for sid in all_sids:
        snap = _load_snapshot(brain_dir, sid, path_cache, file_cache)
        if snap is not None:
            snaps[sid] = snap

    reporter = drift.for_state(state_dir, PID_NAME, PROG)
    reported = False
    if not brain_dir.is_dir():
        reporter.report("source-missing", f"store not found: {brain_dir}")
        reported = True
    for sid in all_sids:
        snap = snaps.get(sid)
        if snap is None:
            message = reporter.note_missing(sid)
            if message:
                reporter.report("transcript-missing", message)
                reported = True
            continue
        reporter.note_found(sid)
        problem = drift.transcript_drift(snap)
        if problem:
            reporter.report("transcript-shape", problem)
            reported = True
    if not reported:
        reporter.ok()

    now_mono = time.monotonic()
    sent = 0
    active_keys = set()
    for bid, lid, sid, _ in pulse_targets:
        snap = snaps.get(sid)
        if not snap:
            continue
        key = (bid, lid, sid)
        active_keys.add(key)
        activity = snap["activity"]
        is_running = snap["is_running"]
        upd_ms = snap["updated_ms"]
        if should_emit_pulse(cache.get(key), activity, upd_ms, is_running, now_mono):
            if send_pulse(board_bin, state_dir, bid, lid, sid, activity):
                cache[key] = (activity, upd_ms, now_mono)
                sent += 1

    active_usage_keys = set()
    for bid, lid, sid in usage_targets:
        ukey = (bid, sid)
        active_usage_keys.add(ukey)
        snap = snaps.get(sid)
        if not snap:
            continue
        tup = snap["usage"]
        if tup == (0, 0, 0, 0):
            continue
        known = usage_cache.get(ukey) or existing_usage.get(ukey)
        if tup != known:
            if send_usage(board_bin, state_dir, bid, lid, sid, *tup, metrics=snap["metrics"]):
                usage_cache[ukey] = tup
                sent += 1
        elif ukey not in usage_cache:
            usage_cache[ukey] = tup

    for stale_key in list(cache.keys()):
        if stale_key not in active_keys:
            del cache[stale_key]
    for stale_ukey in list(usage_cache.keys()):
        if stale_ukey not in active_usage_keys:
            del usage_cache[stale_ukey]
    for stale_sid in list(file_cache.keys()):
        if stale_sid not in snaps:
            del file_cache[stale_sid]
    return sent


def main(argv):
    file_cache = {}
    _common.dispatch_watcher_cli(
        argv,
        doc=__doc__,
        prog=PROG,
        pid_name=PID_NAME,
        script_path=__file__,
        script_marker=SCRIPT_MARKER,
        source_flag="--brain",
        source_default=default_brain_dir(),
        poll_fn=lambda b, s, src, c, uc: poll_once(b, s, src, c, uc, file_cache),
    )


if __name__ == "__main__":
    main(sys.argv[1:])
