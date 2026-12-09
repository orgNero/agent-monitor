#!/usr/bin/env python3
"""Read-only Claude Code JSONL watcher that feeds `board pulse` and `board usage`.

Zero agent tokens, stdlib-only, zero prompt changes. Polls active (non-terminal)
lanes in a workspace's .team-status/ directory, reads matching session JSONL
transcripts under ~/.claude/projects/ (strictly read-only), and emits concise,
secret-free activity milestones and deduplicated token/cache-health metrics via
the session-locked `board pulse` and `board usage` CLIs.

Usage:
  claude_code_watcher.py start  [--board PATH] [--projects PATH] [--interval SEC]
  claude_code_watcher.py stop   [--board PATH]
  claude_code_watcher.py status [--board PATH]
  claude_code_watcher.py run    [--once] [--board PATH] [--projects PATH] [--interval SEC]
"""
import json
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

PROG = "claude-code-watcher"
PID_NAME = ".claude-code-watcher.pid"
SCRIPT_MARKER = "claude_code_watcher"
DEFAULT_PROJECTS_DIR = pathlib.Path.home() / ".claude" / "projects"


def _safe_session_id(sid):
    return bool(sid) and "/" not in sid and "\\" not in sid and ".." not in sid


def find_session_file(projects_dir, sid, path_cache=None):
    """Locate `<sid>.jsonl` read-only under `projects_dir`."""
    if not _safe_session_id(sid) or not projects_dir.is_dir():
        return None
    if path_cache is not None:
        cached = path_cache.get(sid)
        if cached is not None and cached.is_file():
            return cached

    direct = projects_dir / f"{sid}.jsonl"
    if direct.is_file():
        if path_cache is not None:
            path_cache[sid] = direct
        return direct

    best = None
    best_mtime = -1
    try:
        for cand in projects_dir.rglob(f"{sid}.jsonl"):
            if not cand.is_file():
                continue
            try:
                mtime = cand.stat().st_mtime_ns
            except OSError:
                continue
            if mtime > best_mtime:
                best_mtime = mtime
                best = cand
    except OSError:
        return None

    if best is not None and path_cache is not None:
        path_cache[sid] = best
    return best


def _merge_usage(prev, cur):
    if prev is None:
        return cur
    return tuple(max(a, b) for a, b in zip(prev, cur))


def parse_session_transcript(path):
    """Parse a Claude Code JSONL transcript read-only into activity + usage snapshot."""
    try:
        st = path.stat()
    except OSError:
        return None
    mtime_ms = int(st.st_mtime * 1000)

    activity = "starting"
    is_running = False
    updated_ms = mtime_ms
    pending_tools = {}
    usage_by_msg = {}
    msg_order = []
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

                ts_ms = parse_timestamp_ms(entry.get("timestamp"), updated_ms)
                updated_ms = max(updated_ms, ts_ms)
                etype = (entry.get("type") or "").lower()

                if etype == "assistant":
                    records["recognized"] += 1
                    if entry.get("isApiErrorMessage"):
                        activity = "session error"
                        is_running = False
                        continue
                    msg = entry.get("message")
                    if not isinstance(msg, dict):
                        continue
                    u_tup = extract_usage_tokens(msg.get("usage"))
                    if u_tup is not None:
                        mkey = msg.get("id") or entry.get("requestId") or f"line-{line_idx}"
                        if mkey not in usage_by_msg:
                            msg_order.append(mkey)
                        usage_by_msg[mkey] = _merge_usage(usage_by_msg.get(mkey), u_tup)

                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            btype = (block.get("type") or "").lower()
                            if btype == "tool_use":
                                tid = block.get("id")
                                tname = block.get("name") or ""
                                tinp = block.get("input")
                                if tid:
                                    pending_tools[tid] = (tname, tinp)
                                activity = classify_tool(tname, tinp, "running")
                                is_running = True
                            elif btype == "thinking":
                                activity = "thinking"
                                is_running = False
                            elif btype == "text":
                                activity = "writing response"
                                is_running = False

                    stop_reason = (msg.get("stop_reason") or "").lower()
                    if stop_reason == "end_turn" and not pending_tools:
                        activity = "finished turn (awaiting lead)"
                        is_running = False

                elif etype == "user":
                    records["recognized"] += 1
                    msg = entry.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if (block.get("type") or "").lower() != "tool_result":
                                continue
                            tid = block.get("tool_use_id")
                            popped = pending_tools.pop(tid, None) if tid else None
                            is_err = bool(block.get("is_error"))
                            if popped:
                                activity = classify_tool(
                                    popped[0], popped[1], "error" if is_err else ""
                                )
                                is_running = bool(pending_tools)
                            elif is_err:
                                activity = "tool error"
                                is_running = False

                elif etype == "system":
                    records["recognized"] += 1
                    subtype = (entry.get("subtype") or "").lower()
                    level = (entry.get("level") or "").lower()
                    if subtype in ("error", "api_error") or level == "error":
                        activity = "session error"
                        is_running = False

                elif etype == "result":
                    records["recognized"] += 1
                    pending_tools.clear()
                    if entry.get("is_error") or (entry.get("subtype") or "").lower() == "error":
                        activity = "session error"
                    else:
                        activity = "finished turn (awaiting lead)"
                    is_running = False
    except OSError:
        return None

    tot_in = tot_out = tot_cache = tot_reas = 0
    step_pairs = []
    for mkey in msg_order:
        u_in, u_out, u_cache, u_reas = usage_by_msg[mkey]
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


def _load_snapshot(projects_dir, sid, path_cache, file_cache):
    path = find_session_file(projects_dir, sid, path_cache=path_cache)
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
    snap = parse_session_transcript(path)
    if snap is not None:
        file_cache[sid] = (path, sig, snap)
    return snap


def poll_once(board_bin, state_dir, projects_dir, cache, usage_cache=None, file_cache=None):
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
        snap = _load_snapshot(projects_dir, sid, path_cache, file_cache)
        if snap is not None:
            snaps[sid] = snap

    reporter = drift.for_state(state_dir, PID_NAME, PROG)
    reported = False
    if not projects_dir.is_dir():
        reporter.report("source-missing", f"store not found: {projects_dir}")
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
        source_flag="--projects",
        source_default=DEFAULT_PROJECTS_DIR,
        poll_fn=lambda b, s, src, c, uc: poll_once(b, s, src, c, uc, file_cache),
    )


if __name__ == "__main__":
    main(sys.argv[1:])
