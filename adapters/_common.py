"""Shared stdlib helpers for zero-token agent-monitor harness adapters.

Provides board/state discovery, active session target collection, secret-free
milestone classification, normalized token/cache-metric extraction, clean-env
`board pulse` / `board usage` invocation, and a common daemon lifecycle
(`start` / `stop` / `status` / `run [--once]`).
"""
from datetime import datetime, timezone
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time

TERMINAL_STATES = frozenset({"d", "e", "x"})
STALE_MS = 12 * 3600 * 1000  # documented fallback; batches.json "thresholds.stale_ms" wins when present
RECENT_DONE_MS = 10 * 60 * 1000
HEARTBEAT_REFRESH_SEC = 30.0
INDEX_TICK_SEC = 30.0  # `board index --if-stale` cadence so queued-only batches still refresh alerts
CACHE_DROP_RATIO = 0.7
BLOCKED_DIRS = frozenset({"briefs", "worktrees", "__pycache__"})
MAX_ACTIVITY_LEN = 160

SESSION_ENV_VARS = (
    "AGENT_MONITOR_SESSION_ID",
    "OPENCODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)

SHELL_PATTERNS = (
    (re.compile(r"\b(pytest|unittest|vitest|jest|cargo\s+test|go\s+test)\b"), "running tests"),
    (re.compile(r"\b(ruff|ratchet|lint-imports|gitleaks|mypy|flake8|eslint|pre-commit)\b"), "running lint gate"),
    (re.compile(r"\bgit\b[^\n]*\bcommit\b"), "committing changes"),
    (re.compile(r"\bgit\b[^\n]*\bmerge\b"), "merging branch"),
    (re.compile(r"\bgit\b[^\n]*\b(diff|log|status|show|rev-parse)\b"), "inspecting git"),
    (re.compile(r"\bregister_locate\b"), "locating issue notes"),
)

_APPLY_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$",
    re.MULTILINE,
)


def die(msg, prog="adapter"):
    print(f"{prog}: {msg}", file=sys.stderr)
    sys.exit(2)


def normalize_activity(text):
    """Collapse whitespace and enforce the 160-char board pulse cap."""
    if text is None:
        return ""
    return " ".join(str(text).split())[:MAX_ACTIVITY_LEN]


def resolve_board_and_state(board_arg=None, prog="adapter"):
    if board_arg:
        board_bin = pathlib.Path(board_arg).expanduser()
    elif os.environ.get("AGENT_MONITOR_DIR") or os.environ.get("BOARD_DIR"):
        state = pathlib.Path(
            os.environ.get("AGENT_MONITOR_DIR") or os.environ["BOARD_DIR"]
        ).expanduser().resolve()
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
            die(
                "could not locate .team-status/board; pass --board /path/to/.team-status/board",
                prog=prog,
            )
        board_bin = found
    state = pathlib.Path(os.path.abspath(str(board_bin))).parent
    if not board_bin.exists():
        die(f"board binary not found at {board_bin}", prog=prog)
    return board_bin, state


def load_thresholds(state_dir):
    """Return the emitted stale_ms threshold from batches.json, else the module fallback."""
    try:
        doc = json.loads((pathlib.Path(state_dir) / "batches.json").read_text())
        val = (doc.get("thresholds") or {}).get("stale_ms")
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return STALE_MS


def _basename(path_val):
    if not path_val or not isinstance(path_val, str):
        return ""
    name = pathlib.PurePosixPath(path_val.replace("\\", "/")).name
    return name[:48] if name else ""


def _apply_patch_basename(raw_text):
    if not raw_text or not isinstance(raw_text, str):
        return ""
    m = _APPLY_PATCH_FILE_RE.search(raw_text)
    if not m:
        return ""
    return _basename(m.group(1).strip())


def _coerce_tool_input(tool_input):
    """Return (input_dict, raw_string) without ever raising."""
    if isinstance(tool_input, dict):
        return tool_input, ""
    if isinstance(tool_input, str):
        stripped = tool_input.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed, tool_input
            except ValueError:
                pass
        return {}, tool_input
    return {}, ""


def _extract_command_text(inp):
    cmd = inp.get("command") or inp.get("cmd") or inp.get("CommandLine") or ""
    if isinstance(cmd, list):
        return " ".join(str(part) for part in cmd if part is not None)
    return str(cmd)


def classify_tool(tool_name, tool_input, tool_status=""):
    """Classify a tool invocation into a short, secret-free milestone string."""
    tool = (tool_name or "").strip().lower()
    inp, raw_str = _coerce_tool_input(tool_input)

    if tool in ("edit", "write", "patch", "apply_patch", "multiedit", "notebookedit", "write_file", "edit_file"):
        target = _basename(
            inp.get("filePath")
            or inp.get("file_path")
            or inp.get("Path")
            or inp.get("path")
            or inp.get("file")
            or inp.get("notebook_path")
        )
        if not target and tool in ("apply_patch", "patch"):
            target = _apply_patch_basename(
                raw_str or inp.get("patch") or inp.get("input") or ""
            )
        label = f"editing {target}" if target else "editing files"
    elif tool in ("read", "view", "read_file", "view_file"):
        target = _basename(
            inp.get("filePath")
            or inp.get("file_path")
            or inp.get("Path")
            or inp.get("path")
            or inp.get("file")
        )
        label = f"reading {target}" if target else "reading files"
    elif tool in ("grep", "glob", "search", "find", "ripgrep", "find_by_name", "grep_search"):
        label = "searching codebase"
    elif tool in ("websearch", "web_search", "search_web"):
        label = "searching web"
    elif tool in ("webfetch", "web_fetch", "fetch_url"):
        label = "fetching web"
    elif tool == "skill":
        label = "loading skill"
    elif tool in ("subagent", "task", "agent", "invoke_subagent"):
        label = "delegating subagent"
    elif tool in ("question", "askuserquestion", "ask_question"):
        label = "waiting on question"
    elif tool in ("update_plan", "update_steps", "todowrite", "todo_write"):
        label = "updating plan"
    elif tool == "send_message":
        label = "messaging agent"
    elif tool == "execute":
        label = "running script"
    elif tool in ("shell", "bash", "exec_command", "shell_command", "run_command"):
        cmd = _extract_command_text(inp)
        label = "running shell"
        for pat, desc in SHELL_PATTERNS:
            if pat.search(cmd):
                label = desc
                break
    elif tool:
        label = f"running {tool}"
    else:
        label = "working"

    if (tool_status or "").strip().lower() == "error":
        label += " (error)"
    return normalize_activity(label)


def _nonneg_int(val):
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def extract_usage_tokens(raw):
    """Normalize token usage dicts from board, OpenCode, Anthropic, or OpenAI/Codex.

    Returns `(in_uncached, out, cache_read, reasoning)` or `None` when `raw`
    carries no recognized token keys. Matching `index.html`'s `cache / (in + cache)`
    formula, `in_uncached` excludes cache reads across all providers.
    """
    if not isinstance(raw, dict):
        return None
    if "in" in raw or "out" in raw:
        return (
            _nonneg_int(raw.get("in")),
            _nonneg_int(raw.get("out")),
            _nonneg_int(raw.get("cache")),
            _nonneg_int(raw.get("reasoning")),
        )
    if "input" in raw or "output" in raw:
        cache_val = raw.get("cache")
        if isinstance(cache_val, dict):
            tok_cache = _nonneg_int(cache_val.get("read"))
        else:
            tok_cache = _nonneg_int(cache_val)
        return (
            _nonneg_int(raw.get("input")),
            _nonneg_int(raw.get("output")),
            tok_cache,
            _nonneg_int(raw.get("reasoning")),
        )
    if "cache_read_input_tokens" in raw or "cache_creation_input_tokens" in raw:
        tok_in = (
            _nonneg_int(raw.get("input_tokens"))
            + _nonneg_int(raw.get("cache_creation_input_tokens"))
        )
        return (
            tok_in,
            _nonneg_int(raw.get("output_tokens")),
            _nonneg_int(raw.get("cache_read_input_tokens")),
            _nonneg_int(raw.get("reasoning_tokens") or raw.get("reasoning_output_tokens")),
        )
    if "cached_input_tokens" in raw or "reasoning_output_tokens" in raw:
        tok_cache = _nonneg_int(raw.get("cached_input_tokens"))
        raw_in = _nonneg_int(raw.get("input_tokens"))
        return (
            max(0, raw_in - tok_cache),
            _nonneg_int(raw.get("output_tokens")),
            tok_cache,
            _nonneg_int(raw.get("reasoning_output_tokens")),
        )
    if "cache_read_tokens" in raw:
        return (
            _nonneg_int(raw.get("input_tokens")),
            _nonneg_int(raw.get("output_tokens")),
            _nonneg_int(raw.get("cache_read_tokens")),
            _nonneg_int(raw.get("reasoning_tokens") or raw.get("thinking_tokens")),
        )
    if "input_tokens" in raw or "output_tokens" in raw:
        return (
            _nonneg_int(raw.get("input_tokens")),
            _nonneg_int(raw.get("output_tokens")),
            0,
            _nonneg_int(raw.get("reasoning_tokens")),
        )
    return None


def compute_step_metrics(step_pairs):
    """Compute per-session cache-health metrics from `(uncached_in, cache_read)` steps.

    Returns `{"peak_ctx", "cache_drops", "cold_in", "steps"}`, or `None` when
    no steps were recorded (so absence remains distinct from a real zero-drop run).
    """
    peak_ctx = cache_drops = cold_in = steps = 0
    prev_ctx = 0
    for inp, cr in step_pairs:
        inp_i = _nonneg_int(inp)
        cr_i = _nonneg_int(cr)
        ctx = inp_i + cr_i
        peak_ctx = max(peak_ctx, ctx)
        steps += 1
        if prev_ctx > 0 and cr_i < CACHE_DROP_RATIO * prev_ctx:
            cache_drops += 1
            cold_in += max(0, min(prev_ctx, ctx) - cr_i)
        prev_ctx = ctx
    if not steps:
        return None
    return {
        "peak_ctx": peak_ctx,
        "cache_drops": cache_drops,
        "cold_in": cold_in,
        "steps": steps,
    }


def parse_timestamp_ms(val, default=0):
    """Parse an ISO-8601 string or epoch int/float into integer milliseconds."""
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        num = float(val)
        if num <= 0:
            return default
        return int(num * 1000) if num < 1e11 else int(num)
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return default
        try:
            num = float(text)
            return int(num * 1000) if num < 1e11 else int(num)
        except ValueError:
            pass
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return default
    return default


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
    stale_ms = load_thresholds(state_dir)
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
        is_live = (not done) and ((now_ms - ts) < stale_ms)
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


def clean_env(state_dir):
    env = {
        k: v for k, v in os.environ.items()
        if k not in SESSION_ENV_VARS and k != "BOARD_BATCH"
    }
    env["AGENT_MONITOR_DIR"] = str(state_dir)
    return env


def tick_board_index(state_dir):
    """Best-effort `board index --if-stale` so a watcher refreshes alerts when no lane writes."""
    state_dir = pathlib.Path(state_dir)
    for name in ("board", "agent-monitor"):
        board_bin = state_dir / name
        if board_bin.is_file() and os.access(board_bin, os.X_OK):
            try:
                subprocess.run(
                    [str(board_bin), "index", "--if-stale"],
                    capture_output=True, timeout=20, env=clean_env(state_dir),
                )
                return True
            except (OSError, subprocess.SubprocessError):
                return False
    return False


def build_pulse_cmd(board_bin, sid, activity, *, batch=None, lane=None, tokens=None):
    """Build argument vector for `board pulse`."""
    text = normalize_activity(activity)
    cmd = [sys.executable, str(board_bin), "pulse"]
    if batch:
        cmd.extend(["--batch", str(batch)])
    if lane:
        cmd.extend(["--lane", str(lane)])
    if sid:
        cmd.extend(["--session", str(sid)])
    if tokens:
        t_in, t_out, t_cache, t_reas = tokens
        cmd.extend(["--tokens-in", str(_nonneg_int(t_in)), "--tokens-out", str(_nonneg_int(t_out))])
        if t_cache:
            cmd.extend(["--tokens-cache", str(_nonneg_int(t_cache))])
        if t_reas:
            cmd.extend(["--tokens-reasoning", str(_nonneg_int(t_reas))])
    cmd.append(text)
    return cmd


def build_usage_cmd(board_bin, sid, tok_in, tok_out, tok_cache=0, tok_reasoning=0,
                    *, batch=None, lane=None, metrics=None, model=None):
    """Build argument vector for `board usage`."""
    cmd = [sys.executable, str(board_bin), "usage"]
    if batch:
        cmd.extend(["--batch", str(batch)])
    if lane:
        cmd.extend(["--lane", str(lane)])
    if sid:
        cmd.extend(["--session", str(sid)])
    if model:
        cmd.extend(["--model", str(model)])
    cmd.extend([
        "--in", str(_nonneg_int(tok_in)),
        "--out", str(_nonneg_int(tok_out)),
        "--cache", str(_nonneg_int(tok_cache)),
        "--reasoning", str(_nonneg_int(tok_reasoning)),
    ])
    if metrics:
        for name in ("peak_ctx", "cache_drops", "cold_in", "steps"):
            val = metrics.get(name)
            if val is not None:
                cmd.extend(["--" + name.replace("_", "-"), str(_nonneg_int(val))])
    return cmd


def send_pulse(board_bin, state_dir, batch, lane, sid, activity, tokens=None):
    text = normalize_activity(activity)
    if not text or not sid:
        return False
    cmd = build_pulse_cmd(board_bin, sid, text, batch=batch, lane=lane, tokens=tokens)
    try:
        r = subprocess.run(
            cmd,
            env=clean_env(state_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def rekey_session(board_bin, state_dir, batch, lane, sid):
    """Ask the board CLI to repoint a lane at a relaunched child (atomic under the board lock)."""
    try:
        r = subprocess.run(
            [sys.executable, str(board_bin), "--batch", batch, "--session", lane, sid],
            env=clean_env(state_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def send_usage(board_bin, state_dir, batch, lane, sid, tok_in, tok_out, tok_cache=0,
               tok_reasoning=0, metrics=None, model=None):
    if not sid:
        return False
    cmd = build_usage_cmd(
        board_bin, sid, tok_in, tok_out, tok_cache, tok_reasoning,
        batch=batch, lane=lane, metrics=metrics, model=model,
    )
    try:
        r = subprocess.run(
            cmd,
            env=clean_env(state_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def should_emit_pulse(prev, activity, updated_ms, is_running, now_mono):
    if prev is None:
        return True
    prev_act, prev_upd, prev_mono = prev
    if activity != prev_act:
        return True
    if (now_mono - prev_mono) >= HEARTBEAT_REFRESH_SEC and (updated_ms > prev_upd or is_running):
        return True
    return False


def pid_file(state_dir, pid_name):
    return state_dir / pid_name


def is_adapter_pid(pid, script_marker, subcommand="run"):
    proc_cmd = pathlib.Path(f"/proc/{pid}/cmdline")
    if proc_cmd.exists():
        try:
            cmdline = proc_cmd.read_bytes().decode("utf-8", "ignore")
        except OSError:
            return False
    else:
        try:
            r = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode != 0:
                return False
            cmdline = r.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    return script_marker in cmdline and subcommand in cmdline


def parse_watcher_args(args, *, source_flag, source_default, prog):
    opts = {"board": None, "source": str(source_default), "interval": 2.0, "once": False}
    i = 0
    while i < len(args):
        if args[i] == "--once":
            opts["once"] = True
            i += 1
        elif args[i] == "--board" and i + 1 < len(args):
            opts["board"] = args[i + 1]
            i += 2
        elif args[i] == source_flag and i + 1 < len(args):
            opts["source"] = args[i + 1]
            i += 2
        elif args[i] == "--interval" and i + 1 < len(args):
            try:
                opts["interval"] = max(0.5, float(args[i + 1]))
            except ValueError:
                die(f"invalid --interval value {args[i + 1]!r}", prog=prog)
            i += 2
        else:
            die(f"unknown argument {args[i]!r}", prog=prog)
    return opts


def run_daemon_loop(state_dir, pid_name, step_fn, interval):
    pf = pid_file(state_dir, pid_name)
    pf.write_text(f"{os.getpid()}\n")

    def _stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    next_tick = 0.0
    try:
        while True:
            step_fn()
            try:
                (state_dir / (pid_name + ".lastpoll")).write_text(str(int(time.time() * 1000)))
            except OSError:
                pass
            now_m = time.monotonic()
            if now_m >= next_tick:
                next_tick = now_m + INDEX_TICK_SEC
                try:
                    tick_board_index(state_dir)
                except Exception:
                    pass
            time.sleep(interval)
    finally:
        try:
            if pf.exists() and pf.read_text().strip() == str(os.getpid()):
                pf.unlink()
        except OSError:
            pass


def start_daemon(script_path, state_dir, pid_name, script_marker, prog, cmd_args, subcommand="run"):
    pf = pid_file(state_dir, pid_name)
    if pf.exists():
        try:
            pid = int(pf.read_text().strip())
            if is_adapter_pid(pid, script_marker, subcommand=subcommand):
                print(f"{prog} already running (pid {pid})")
                return
        except ValueError:
            pass
    proc = subprocess.Popen(
        [sys.executable, str(pathlib.Path(script_path).resolve()), subcommand, *cmd_args],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    for _ in range(20):
        if pf.exists() and pf.read_text().strip() == str(proc.pid):
            break
        time.sleep(0.05)
    print(f"started {prog} (pid {proc.pid})")


def stop_daemon(state_dir, pid_name, script_marker, prog, subcommand="run"):
    pf = pid_file(state_dir, pid_name)
    stopped = False
    if pf.exists():
        try:
            pid = int(pf.read_text().strip())
            if is_adapter_pid(pid, script_marker, subcommand=subcommand):
                os.kill(pid, signal.SIGTERM)
                for _ in range(30):
                    if not is_adapter_pid(pid, script_marker, subcommand=subcommand):
                        break
                    time.sleep(0.05)
                stopped = True
        except (ValueError, OSError):
            pass
        try:
            pf.unlink()
        except OSError:
            pass
    print(f"stopped {prog}" if stopped else f"no {prog} running")


def status_daemon(state_dir, pid_name, script_marker, subcommand="run"):
    pf = pid_file(state_dir, pid_name)
    if pf.exists():
        try:
            pid = int(pf.read_text().strip())
            if is_adapter_pid(pid, script_marker, subcommand=subcommand):
                print(f"running (pid {pid})")
                return
        except ValueError:
            pass
    print("stopped")


def dispatch_watcher_cli(argv, *, doc, prog, pid_name, script_path, script_marker,
                         source_flag, source_default, poll_fn):
    """Standard `start | stop | status | run [--once]` CLI entrypoint for watchers."""
    if not argv:
        die(doc, prog=prog)
    sub = argv[0]
    rest = argv[1:]
    if sub not in ("start", "stop", "status", "run"):
        die(f"unknown subcommand {sub!r}; use start | stop | status | run", prog=prog)
    opts = parse_watcher_args(rest, source_flag=source_flag, source_default=source_default, prog=prog)
    board_bin, state_dir = resolve_board_and_state(opts["board"], prog=prog)
    if sub == "start":
        start_daemon(
            script_path, state_dir, pid_name, script_marker, prog,
            ["--board", str(board_bin), source_flag, opts["source"], "--interval", str(opts["interval"])],
            subcommand="run",
        )
        return
    if sub == "stop":
        stop_daemon(state_dir, pid_name, script_marker, prog, subcommand="run")
        return
    if sub == "status":
        status_daemon(state_dir, pid_name, script_marker, subcommand="run")
        return
    source_path = pathlib.Path(opts["source"]).expanduser()
    cache = {}
    usage_cache = {}
    if opts["once"]:
        n = poll_fn(board_bin, state_dir, source_path, cache, usage_cache)
        print(f"updated {n} item(s)")
        return
    run_daemon_loop(
        state_dir, pid_name,
        lambda: poll_fn(board_bin, state_dir, source_path, cache, usage_cache),
        opts["interval"],
    )
