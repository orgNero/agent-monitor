#!/usr/bin/env python3
"""Generic zero-token hook adapter mapping JSON-lines or loopback webhooks to `board`.

Stdlib-only, zero agent tokens. Supports:
1. One-shot stdin or read-only file ingestion (`ingest`) for harness hooks such as
   Claude Code PreToolUse/PostToolUse/Stop or any JSON-lines event stream.
2. Hardened loopback-only HTTP webhook server (`serve` / `start` / `stop` / `status`)
   accepting JSON or JSON-lines POST bodies at `/` or `/hook`.

Never logs payload bodies, file contents, or credentials; delegates session-lock
and lane-ownership checks directly to `board pulse` and `board usage`.

Usage:
  hook_adapter.py ingest [--board PATH] [--batch B] [--lane L] [--session S] [--file PATH] [--reply-json]
  hook_adapter.py serve  [--board PATH] [--host 127.0.0.1] [--port PORT]
  hook_adapter.py start  [--board PATH] [--host 127.0.0.1] [--port PORT]
  hook_adapter.py stop   [--board PATH]
  hook_adapter.py status [--board PATH]
"""
import json
import os
import pathlib
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ADAPTERS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)

import _common  # noqa: E402
from _common import (  # noqa: E402
    SESSION_ENV_VARS,
    classify_tool,
    extract_usage_tokens,
    normalize_activity,
    send_pulse,
    send_usage,
)

PROG = "hook-adapter"
PID_NAME = ".hook-adapter.pid"
SCRIPT_MARKER = "hook_adapter"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 65536
METRIC_KEYS = ("peak_ctx", "cache_drops", "cold_in", "steps")

_LIFECYCLE_LABELS = {
    "thinking": "thinking",
    "reasoning": "thinking",
    "error": "session error",
    "failed": "session error",
    "aborted": "session aborted",
    "cancelled": "session aborted",
    "canceled": "session aborted",
    "done": "finished turn (awaiting lead)",
    "idle": "finished turn (awaiting lead)",
    "stop": "finished turn (awaiting lead)",
    "subagentstop": "finished turn (awaiting lead)",
    "turn_complete": "finished turn (awaiting lead)",
    "task_complete": "finished turn (awaiting lead)",
}


def _env_session_id():
    for var in SESSION_ENV_VARS:
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    return ""


def _extract_metrics(event):
    sources = []
    if isinstance(event.get("metrics"), dict):
        sources.append(event["metrics"])
    for key in ("usage", "tokens"):
        if isinstance(event.get(key), dict):
            sources.append(event[key])
    sources.append(event)

    out = {}
    for src in sources:
        for name in METRIC_KEYS:
            if name in out:
                continue
            val = src.get(name)
            if val is None:
                continue
            try:
                out[name] = max(0, int(val))
            except (TypeError, ValueError):
                continue
    return out or None


def classify_hook_event(event):
    """Map a decoded hook/webhook dict to `(activity, usage_tuple, metrics_dict)`."""
    if not isinstance(event, dict):
        return None, None, None

    hook_name = str(
        event.get("hook_event_name") or event.get("hookEventName") or ""
    ).strip()
    hook_lower = hook_name.lower()

    tool_call = event.get("toolCall") if isinstance(event.get("toolCall"), dict) else {}
    tool_name = event.get("tool_name") or event.get("tool") or tool_call.get("name") or ""

    activity = None
    if tool_name:
        tool_input = event.get("tool_input")
        if tool_input is None:
            tool_input = event.get("input")
        if tool_input is None and "args" in tool_call:
            tool_input = tool_call.get("args")
        status = str(event.get("status") or "").strip().lower()
        if (
            hook_lower == "posttoolusefailure"
            or event.get("is_error") is True
            or bool(event.get("error"))
        ):
            status = "error"
        activity = classify_tool(tool_name, tool_input, status)
    elif hook_lower in ("stop", "subagentstop"):
        term = str(event.get("terminationReason") or "").strip().upper()
        if event.get("error") or term == "ERROR":
            activity = "session error"
        elif term in ("USER_CANCELED", "USER_CANCELLED", "CANCELED", "CANCELLED"):
            activity = "session aborted"
        else:
            activity = "finished turn (awaiting lead)"
    elif event.get("activity") or event.get("milestone"):
        raw_act = event.get("activity") or event.get("milestone")
        activity = normalize_activity(raw_act) or None
    else:
        ev_kind = str(event.get("event") or event.get("type") or hook_lower).strip().lower()
        activity = _LIFECYCLE_LABELS.get(ev_kind)

    usage = None
    for key in ("usage", "tokens"):
        if isinstance(event.get(key), dict):
            usage = extract_usage_tokens(event[key])
            if usage is not None:
                break
    if usage is None:
        usage = extract_usage_tokens(event)

    metrics = _extract_metrics(event)
    return activity, usage, metrics


def parse_payload_text(text):
    """Parse a JSON object, JSON array of objects, or JSON-lines (NDJSON) text."""
    stripped = (text or "").strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
    except RecursionError:
        raise ValueError("payload nesting too deep") from None
    except ValueError:
        events = []
        for raw_line in stripped.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                raise ValueError(f"bad JSON-lines entry: {line[:80]}") from None
            if not isinstance(obj, dict):
                raise ValueError("each JSON-lines entry must be a JSON object") from None
            events.append(obj)
        return events

    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        if not all(isinstance(item, dict) for item in parsed):
            raise ValueError("JSON array payload must contain only objects")
        return parsed
    raise ValueError("payload must be a JSON object, array of objects, or JSON-lines")


def process_event(event, board_bin, state_dir, *, default_batch=None,
                  default_lane=None, default_session=None):
    """Dispatch one hook event to `board pulse` and/or `board usage`."""
    if not isinstance(event, dict):
        return 0, 0
    sid = str(
        event.get("session_id")
        or event.get("conversationId")
        or event.get("session")
        or default_session
        or ""
    ).strip()
    if not sid:
        return 0, 0

    batch = str(event.get("batch") or default_batch or "").strip() or None
    lane = str(event.get("lane") or default_lane or "").strip() or None
    activity, usage, metrics = classify_hook_event(event)

    pulses = 0
    usages = 0
    if activity:
        if send_pulse(board_bin, state_dir, batch, lane, sid, activity):
            pulses += 1
    if usage and usage != (0, 0, 0, 0):
        if send_usage(board_bin, state_dir, batch, lane, sid, *usage, metrics=metrics):
            usages += 1
    return pulses, usages


def ingest_text(text, board_bin, state_dir, *, default_batch=None,
                default_lane=None, default_session=None):
    events = parse_payload_text(text)
    total_pulses = 0
    total_usages = 0
    for ev in events:
        p, u = process_event(
            ev, board_bin, state_dir,
            default_batch=default_batch,
            default_lane=default_lane,
            default_session=default_session,
        )
        total_pulses += p
        total_usages += u
    return total_pulses, total_usages


def make_webhook_server(host, port, board_bin, state_dir):
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"refusing to bind webhook to non-loopback host {host!r}; "
            f"use one of {', '.join(sorted(LOOPBACK_HOSTS))}"
        )

    class _HookHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            # Never log payload details or headers.
            return

        def _send_json(self, code, payload):
            body = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path not in ("/", "/hook"):
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            raw_len = self.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    content_len = int(raw_len)
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid content-length"})
                    return
                if content_len < 0:
                    self._send_json(400, {"ok": False, "error": "invalid content-length"})
                    return
                if content_len > MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "payload too large"})
                    return
                body_bytes = self.rfile.read(content_len)
            else:
                body_bytes = self.rfile.read(MAX_BODY_BYTES + 1)
                if len(body_bytes) > MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "payload too large"})
                    return

            try:
                text = body_bytes.decode("utf-8")
                pulses, usages = ingest_text(text, board_bin, state_dir)
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"ok": False, "error": "invalid json payload"})
                return
            self._send_json(200, {"ok": True, "pulses": pulses, "usages": usages})

        def do_GET(self):
            self._send_json(405, {"ok": False, "error": "method not allowed"})

        def do_PUT(self):
            self._send_json(405, {"ok": False, "error": "method not allowed"})

        def do_DELETE(self):
            self._send_json(405, {"ok": False, "error": "method not allowed"})

    return ThreadingHTTPServer((host, port), _HookHandler)


def _parse_ingest_args(args):
    opts = {
        "board": None, "batch": None, "lane": None,
        "session": None, "file": None, "reply_json": False,
    }
    i = 0
    while i < len(args):
        flag = args[i]
        if flag == "--reply-json":
            opts["reply_json"] = True
            i += 1
        elif flag in ("--board", "--batch", "--lane", "--session", "--file") and i + 1 < len(args):
            opts[flag[2:]] = args[i + 1]
            i += 2
        else:
            _common.die(f"unknown argument {flag!r}", prog=PROG)
    return opts


def _parse_server_args(args):
    opts = {"board": None, "host": DEFAULT_HOST, "port": DEFAULT_PORT}
    i = 0
    while i < len(args):
        flag = args[i]
        if flag == "--board" and i + 1 < len(args):
            opts["board"] = args[i + 1]
            i += 2
        elif flag == "--host" and i + 1 < len(args):
            opts["host"] = args[i + 1]
            i += 2
        elif flag == "--port" and i + 1 < len(args):
            try:
                opts["port"] = int(args[i + 1])
            except ValueError:
                _common.die(f"invalid --port {args[i + 1]!r}", prog=PROG)
            if not (0 <= opts["port"] <= 65535):
                _common.die(f"--port out of range: {opts['port']}", prog=PROG)
            i += 2
        else:
            _common.die(f"unknown argument {flag!r}", prog=PROG)
    if opts["host"] not in LOOPBACK_HOSTS:
        _common.die(
            f"refusing to bind webhook to non-loopback host {opts['host']!r}; "
            f"use one of {', '.join(sorted(LOOPBACK_HOSTS))}",
            prog=PROG,
        )
    return opts


def cmd_ingest(args):
    opts = _parse_ingest_args(args)
    board_bin, state_dir = _common.resolve_board_and_state(opts["board"], prog=PROG)
    default_session = opts["session"] or _env_session_id() or None
    if opts["file"]:
        src = pathlib.Path(opts["file"]).expanduser()
        try:
            with open(src, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            _common.die(f"could not read {src}: {exc}", prog=PROG)
    else:
        text = sys.stdin.read()

    try:
        events = parse_payload_text(text)
    except ValueError as exc:
        _common.die(str(exc), prog=PROG)

    pulses = 0
    usages = 0
    for ev in events:
        p, u = process_event(
            ev, board_bin, state_dir,
            default_batch=opts["batch"],
            default_lane=opts["lane"],
            default_session=default_session,
        )
        pulses += p
        usages += u

    if opts["reply_json"]:
        hook_name = ""
        if len(events) == 1:
            hook_name = str(
                events[0].get("hookEventName") or events[0].get("hook_event_name") or ""
            ).strip().lower()
        reply = {"decision": "allow"} if hook_name == "pretooluse" else {}
        print(json.dumps(reply))
        return
    print(f"ingested {pulses} pulse(s), {usages} usage(s)")


def cmd_serve(args):
    opts = _parse_server_args(args)
    board_bin, state_dir = _common.resolve_board_and_state(opts["board"], prog=PROG)
    try:
        server = make_webhook_server(opts["host"], opts["port"], board_bin, state_dir)
    except (ValueError, OSError) as exc:
        _common.die(str(exc), prog=PROG)

    pf = _common.pid_file(state_dir, PID_NAME)
    pf.write_text(f"{os.getpid()}\n")

    def _stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            if pf.exists() and pf.read_text().strip() == str(os.getpid()):
                pf.unlink()
        except OSError:
            pass


def cmd_start(args):
    opts = _parse_server_args(args)
    board_bin, state_dir = _common.resolve_board_and_state(opts["board"], prog=PROG)
    _common.start_daemon(
        __file__, state_dir, PID_NAME, SCRIPT_MARKER, PROG,
        ["--board", str(board_bin), "--host", opts["host"], "--port", str(opts["port"])],
        subcommand="serve",
    )


def cmd_stop(args):
    opts = _parse_server_args(args)
    _, state_dir = _common.resolve_board_and_state(opts["board"], prog=PROG)
    _common.stop_daemon(state_dir, PID_NAME, SCRIPT_MARKER, PROG, subcommand="serve")


def cmd_status(args):
    opts = _parse_server_args(args)
    _, state_dir = _common.resolve_board_and_state(opts["board"], prog=PROG)
    _common.status_daemon(state_dir, PID_NAME, SCRIPT_MARKER, subcommand="serve")


def main(argv):
    if not argv:
        _common.die(__doc__, prog=PROG)
    sub = argv[0]
    if sub == "ingest":
        return cmd_ingest(argv[1:])
    if sub == "serve":
        return cmd_serve(argv[1:])
    if sub == "start":
        return cmd_start(argv[1:])
    if sub == "stop":
        return cmd_stop(argv[1:])
    if sub == "status":
        return cmd_status(argv[1:])
    _common.die(f"unknown subcommand {sub!r}; use ingest | serve | start | stop | status", prog=PROG)


if __name__ == "__main__":
    main(sys.argv[1:])
