"""Watcher auto-start, board-link, and init close-out helpers (stdlib only).

`serve`/`monitor` supervise exactly one poll watcher for their own state.ROOT.
Harness selection is `AGENT_MONITOR_WATCHER` > the serving process's session env
> the first existing default harness store, in table order.
"""
import os
import pathlib
import re
import subprocess
import sys
import time

from . import health, state

# name, script, pid-file name, cmdline marker, session env var, default store
# (pid names/markers mirror health.WATCHERS; stores match each adapter's default)
WATCHERS = (
    ("opencode", "opencode_watcher.py", ".opencode-watcher.pid", "opencode_watcher",
     "OPENCODE_SESSION_ID", "~/.local/share/opencode/opencode.db"),
    ("claude-code", "claude_code_watcher.py", ".claude-code-watcher.pid", "claude_code_watcher",
     "CLAUDE_SESSION_ID", "~/.claude/projects"),
    ("codex", "codex_watcher.py", ".codex-watcher.pid", "codex_watcher",
     "CODEX_SESSION_ID", "~/.codex/sessions"),
    ("antigravity", "antigravity_watcher.py", ".antigravity-watcher.pid", "antigravity_watcher",
     "ANTIGRAVITY_CONVERSATION_ID", "~/.gemini/antigravity/brain"),
)
# hook_adapter.py is push-based; it has no poll loop to auto-start.

VALID_NAMES = frozenset(entry[0] for entry in WATCHERS)
TRUTHY = frozenset({"1", "true", "yes", "on"})
PID_RE = re.compile(r"pid (\d+)")


def _env(env):
    return os.environ if env is None else env


def _spec(name):
    for entry in WATCHERS:
        if entry[0] == name:
            return entry
    return WATCHERS[0]


def _store(entry):
    return pathlib.Path(entry[5]).expanduser()


def split_no_watcher(args):
    """Return `(rest, opted_out)` after removing every `--no-watcher` flag."""
    rest = [tok for tok in args if tok != "--no-watcher"]
    return rest, len(rest) != len(args)


def disabled(env=None, opted_out=False):
    if opted_out:
        return True
    val = str(_env(env).get("AGENT_MONITOR_NO_WATCHER", "")).strip().lower()
    return val in TRUTHY


def detect(env=None):
    """Return the harness watcher name to start, or None when nothing matches."""
    env = _env(env)
    chosen = str(env.get("AGENT_MONITOR_WATCHER", "") or "").strip().lower()
    if chosen:
        if chosen == "none":
            return None
        if chosen in VALID_NAMES:
            return chosen
        print(f"watcher: unknown AGENT_MONITOR_WATCHER {chosen!r}; detecting instead",
              file=sys.stderr)
    for entry in WATCHERS:
        if str(env.get(entry[4], "") or "").strip():
            return entry[0]
    for entry in WATCHERS:
        if _store(entry).exists():
            return entry[0]
    return None


def _read_pid(pf):
    try:
        return int(pf.read_text().strip())
    except (OSError, ValueError):
        return None


def _proc_output(proc):
    for kwargs in ({"timeout": 5}, {}):
        try:
            out = proc.communicate(**kwargs)
        except TypeError:
            continue
        except Exception:
            return ""
        if isinstance(out, tuple):
            out = out[0] if out else ""
        return out if isinstance(out, str) else ""
    return ""


def ensure_watcher(state_root, *, env=None, popen=None, code_dir=None, window=900):
    """Ensure one poll watcher is running for `state_root`; never raises.

    Returns `{"name", "pid", "action"}` or None. All diagnostics go to stderr.
    """
    try:
        state_root = pathlib.Path(state_root)
        code_dir = pathlib.Path(code_dir) if code_dir else state.CODE_DIR
        if disabled(env=env):
            print("watcher: disabled", file=sys.stderr)
            return None
        chosen = str(_env(env).get("AGENT_MONITOR_WATCHER", "") or "").strip().lower()
        if chosen == "none":
            print("watcher: disabled", file=sys.stderr)
            return None
        entry = _spec(detect(env=env))
        adapter = code_dir / "adapters" / entry[1]
        store = _store(entry)
        board = state_root / "board"
        manual = f"python3 {adapter} start --board {board}"
        if not store.exists():
            print(f"watcher: no {entry[0]} store at {store}; run: {manual}", file=sys.stderr)
            return None
        if not adapter.is_file():
            print(f"watcher: no {entry[0]} adapter at {adapter}; run: {manual}", file=sys.stderr)
            return None
        pid = _read_pid(state_root / entry[2])
        if pid is not None and health._pid_alive(pid, (entry[3], "run")):
            print(f"watcher: already running (pid {pid})", file=sys.stderr)
            return {"name": entry[0], "pid": pid, "action": "already running"}
        spawn = popen or subprocess.Popen
        try:
            proc = spawn(
                [sys.executable, str(adapter), "start", "--board", str(board),
                 "--idle-exit-after", f"{window:g}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            out = _proc_output(proc)
        except Exception:
            print(f"watcher: could not start {entry[0]}; run: {manual}", file=sys.stderr)
            return None
        match = PID_RE.search(out or "")
        if not match:
            print(f"watcher: could not start {entry[0]}; run: {manual}", file=sys.stderr)
            return None
        started = int(match.group(1))
        action = "already running" if "already running" in out else "started"
        if action == "already running":
            print(f"watcher: already running (pid {started})", file=sys.stderr)
        else:
            print(f"watcher: started {entry[0]} (pid {started})", file=sys.stderr)
        return {"name": entry[0], "pid": started, "action": action}
    except Exception:
        return None


def ensure_repo_links(state_root, code_dir=None, out=sys.stderr):
    """Materialize the `board` symlink in the state dir; never touches UI assets."""
    state_root = pathlib.Path(state_root)
    code_dir = pathlib.Path(code_dir) if code_dir else state.CODE_DIR
    src = (code_dir / "board").resolve()
    link = state_root / "board"
    try:
        if link.is_symlink():
            if link.resolve() == src:
                return True
            link.unlink()
        elif link.exists():
            return True
        if not src.is_file():
            raise FileNotFoundError(src)
        link.symlink_to(src)
        return True
    except OSError:
        pass
    print(f"ln -sfn {src} {link}", file=out)
    print(f"board: warning: could not link {link}; run the command above", file=out)
    return False


def finish_init(batch, n_lanes, kind):
    """Print the init summary line and make a later watcher `start` possible."""
    print(f"board {batch}: {n_lanes} lanes ({kind})")
    ensure_repo_links(state.ROOT)


def watcher_summary(state_root):
    """One line mirroring `board health`'s watchers line for the served state."""
    try:
        entries = health._watchers_section()
    except Exception:
        return "watchers: unavailable"
    now_ms = int(time.time() * 1000)
    parts = []
    for entry in entries:
        if entry.get("running"):
            age = health._fmt_age(entry.get("last_poll_ms"), now_ms)
            parts.append(f"{entry['name']} running (pid {entry['pid']}, last poll {age})")
        else:
            parts.append(f"{entry['name']} stopped")
    return "watchers: " + "; ".join(parts)
