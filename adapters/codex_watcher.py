#!/usr/bin/env python3
"""Read-only Codex CLI JSONL watcher that feeds `board pulse` and `board usage`.

Zero agent tokens, stdlib-only, zero prompt changes. Polls active (non-terminal)
lanes in a workspace's .team-status/ directory, reads matching session rollout
JSONL logs under ~/.codex/sessions/ (strictly read-only), and emits concise,
secret-free activity milestones and token/cache-health metrics via the
session-locked `board pulse` and `board usage` CLIs.

Usage:
  codex_watcher.py start  [--board PATH] [--sessions PATH] [--interval SEC]
  codex_watcher.py stop   [--board PATH]
  codex_watcher.py status [--board PATH]
  codex_watcher.py run    [--once] [--board PATH] [--sessions PATH] [--interval SEC]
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

PROG = "codex-watcher"
PID_NAME = ".codex-watcher.pid"
SCRIPT_MARKER = "codex_watcher"
DEFAULT_SESSIONS_DIR = pathlib.Path.home() / ".codex" / "sessions"
MAX_META_SCAN = 200


def _safe_session_id(sid):
    return bool(sid) and "/" not in sid and "\\" not in sid and ".." not in sid


def _session_meta_matches(path, sid):
    """Read-only header check for a Codex rollout file's session_meta id."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                if idx >= 5:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "session_meta":
                    payload = obj.get("payload")
                    if isinstance(payload, dict) and payload.get("id") == sid:
                        return True
                if obj.get("id") == sid:
                    return True
    except OSError:
        return False
    return False


def find_session_file(sessions_dir, sid, path_cache=None):
    """Locate a Codex rollout JSONL file read-only by filename or session_meta."""
    if not _safe_session_id(sid) or not sessions_dir.is_dir():
        return None
    if path_cache is not None:
        cached = path_cache.get(sid)
        if cached is not None and cached.is_file():
            return cached

    best = None
    best_mtime = -1
    all_files = []
    try:
        for cand in sessions_dir.rglob("*.jsonl"):
            if not cand.is_file():
                continue
            try:
                mtime = cand.stat().st_mtime_ns
            except OSError:
                continue
            if sid in cand.name:
                if mtime > best_mtime:
                    best_mtime = mtime
                    best = cand
            else:
                all_files.append((mtime, cand))
    except OSError:
        return None

    if best is None and all_files:
        all_files.sort(key=lambda pair: pair[0], reverse=True)
        for _, cand in all_files[:MAX_META_SCAN]:
            if _session_meta_matches(cand, sid):
                best = cand
                break

    if best is not None and path_cache is not None:
        path_cache[sid] = best
    return best


def _output_indicates_error(payload):
    if payload.get("is_error"):
        return True
    out = payload.get("output")
    if isinstance(out, str):
        stripped = out.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False
            if isinstance(parsed, dict):
                meta = parsed.get("metadata")
                if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
                    return True
                if parsed.get("exit_code") not in (None, 0):
                    return True
    elif isinstance(out, dict):
        meta = out.get("metadata")
        if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
            return True
        if out.get("exit_code") not in (None, 0):
            return True
    return False


def parse_rollout(path):
    """Parse a Codex CLI rollout JSONL file read-only into activity + usage snapshot."""
    try:
        st = path.stat()
    except OSError:
        return None
    mtime_ms = int(st.st_mtime * 1000)

    activity = "starting"
    is_running = False
    updated_ms = mtime_ms
    pending_calls = {}
    total_usage = None
    step_pairs = []
    last_token_sig = None
    records = {"total": 0, "recognized": 0}

    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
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
                payload = entry.get("payload")
                if not isinstance(payload, dict):
                    payload = {}

                if etype == "response_item":
                    records["recognized"] += 1
                    ptype = (payload.get("type") or "").lower()
                    if ptype in ("function_call", "custom_tool_call"):
                        tname = payload.get("name") or ""
                        targs = (
                            payload.get("arguments")
                            if "arguments" in payload
                            else payload.get("input")
                        )
                        cid = payload.get("call_id")
                        if cid:
                            pending_calls[cid] = (tname, targs)
                        activity = classify_tool(tname, targs, "running")
                        is_running = True
                    elif ptype in ("function_call_output", "custom_tool_call_output"):
                        cid = payload.get("call_id")
                        popped = pending_calls.pop(cid, None) if cid else None
                        is_err = _output_indicates_error(payload)
                        if popped:
                            activity = classify_tool(
                                popped[0], popped[1], "error" if is_err else ""
                            )
                            is_running = bool(pending_calls)
                        elif is_err:
                            activity = "tool error"
                            is_running = False
                    elif ptype == "reasoning":
                        activity = "thinking"
                        is_running = False
                    elif ptype == "message" and (payload.get("role") or "").lower() == "assistant":
                        activity = "writing response"
                        is_running = False

                elif etype == "event_msg":
                    records["recognized"] += 1
                    ptype = (payload.get("type") or "").lower()
                    if ptype == "token_count":
                        info = payload.get("info")
                        if isinstance(info, dict):
                            tot = extract_usage_tokens(info.get("total_token_usage"))
                            last = extract_usage_tokens(info.get("last_token_usage"))
                            if tot is not None:
                                total_usage = tot
                            sig = (tot, last)
                            if last is not None and sig != last_token_sig:
                                step_pairs.append((last[0], last[2]))
                                last_token_sig = sig
                    elif ptype == "agent_reasoning":
                        activity = "thinking"
                        is_running = False
                    elif ptype in ("task_complete", "turn_complete"):
                        pending_calls.clear()
                        activity = "finished turn (awaiting lead)"
                        is_running = False
                    elif ptype == "turn_aborted":
                        pending_calls.clear()
                        activity = "session aborted"
                        is_running = False
                    elif ptype == "error":
                        activity = "session error"
                        is_running = False

                elif etype == "session_meta":
                    records["recognized"] += 1
    except OSError:
        return None

    return {
        "activity": activity,
        "is_running": is_running,
        "updated_ms": updated_ms,
        "usage": total_usage or (0, 0, 0, 0),
        "metrics": compute_step_metrics(step_pairs),
        "records": records,
    }


def _load_snapshot(sessions_dir, sid, path_cache, file_cache):
    path = find_session_file(sessions_dir, sid, path_cache=path_cache)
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
    snap = parse_rollout(path)
    if snap is not None:
        file_cache[sid] = (path, sig, snap)
    return snap


def poll_once(board_bin, state_dir, sessions_dir, cache, usage_cache=None, file_cache=None):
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
        snap = _load_snapshot(sessions_dir, sid, path_cache, file_cache)
        if snap is not None:
            snaps[sid] = snap

    reporter = drift.for_state(state_dir, PID_NAME, PROG)
    reported = False
    if not sessions_dir.is_dir():
        reporter.report("source-missing", f"store not found: {sessions_dir}")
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
        source_flag="--sessions",
        source_default=DEFAULT_SESSIONS_DIR,
        poll_fn=lambda b, s, src, c, uc: poll_once(b, s, src, c, uc, file_cache),
    )


if __name__ == "__main__":
    main(sys.argv[1:])
