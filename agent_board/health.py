"""Read-only health synthesis for the board server, watchers, lock, state, and links.

`collect()` is the single source of truth shared by `board health [--json]` and
the synthetic `/health.json` endpoint. The payload is path-free: pids, ports,
booleans, counts, and timestamps only — never absolute filesystem targets.
"""
import fcntl
import json
import os
import pathlib
import socket
import subprocess
import time

from . import state

# pid-file name -> (display name, script marker, daemon subcommand)
WATCHERS = (
    (".opencode-watcher.pid", "opencode-watcher", "opencode_watcher", "run"),
    (".claude-code-watcher.pid", "claude-code-watcher", "claude_code_watcher", "run"),
    (".codex-watcher.pid", "codex-watcher", "codex_watcher", "run"),
    (".antigravity-watcher.pid", "antigravity-watcher", "antigravity_watcher", "run"),
    (".hook-adapter.pid", "hook-adapter", "hook_adapter", "serve"),
)

HEALTH_USAGE = "[--json]"


def _pid_alive(pid, markers):
    """True when `pid` exists and its cmdline contains every marker substring."""
    if not pid or pid <= 0:
        return False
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
    return all(m in cmdline for m in markers)


def _server_section():
    out = {"pid": None, "alive": False, "port": None, "listening": False}
    try:
        if state.PID_FILE.exists():
            try:
                pid = int(state.PID_FILE.read_text().strip())
            except ValueError:
                pid = None
            if pid is not None:
                out["pid"] = pid
                from .server import _is_board_pid  # lazy: avoids a circular import
                out["alive"] = _is_board_pid(pid)
        port_file = state.ROOT / "port"
        if port_file.exists():
            try:
                port = int(port_file.read_text().strip())
            except ValueError:
                port = None
            out["port"] = port
            if port:
                with socket.socket() as s:
                    s.settimeout(0.2)
                    out["listening"] = s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        pass
    return out


def _watchers_section():
    out = []
    for pid_name, name, marker, subcommand in WATCHERS:
        entry = {"name": name, "pid": None, "running": False, "last_poll_ms": None}
        try:
            pf = state.ROOT / pid_name
            if pf.exists():
                try:
                    pid = int(pf.read_text().strip())
                except ValueError:
                    pid = None
                if pid is not None:
                    entry["pid"] = pid
                    entry["running"] = _pid_alive(pid, (marker, subcommand))
            lastpoll = state.ROOT / (pid_name + ".lastpoll")
            if lastpoll.exists():
                try:
                    entry["last_poll_ms"] = int(lastpoll.read_text().strip())
                except ValueError:
                    pass
        except Exception:
            pass
        out.append(entry)
    return out


def _lock_section():
    out = {"contended": False}
    try:
        state.ROOT.mkdir(parents=True, exist_ok=True)
        fh = open(state.LOCK, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            out["contended"] = True
        finally:
            fh.close()
    except OSError:
        pass
    return out


def _state_section():
    out = {"bytes": 0, "files": 0, "index_age_ms": None}
    try:
        for dirpath, _dirnames, filenames in os.walk(state.ROOT, followlinks=False):
            for fn in filenames:
                try:
                    st = os.stat(os.path.join(dirpath, fn), follow_symlinks=False)
                except OSError:
                    continue
                out["files"] += 1
                out["bytes"] += st.st_size
        try:
            age = int(time.time() * 1000) - int(state.INDEX_FILE.stat().st_mtime * 1000)
            out["index_age_ms"] = max(0, age)
        except OSError:
            pass
    except Exception:
        pass
    return out


def _links_section():
    out = {}
    for name in ("briefs", "worktrees"):
        info = {"present": False, "broken": False}
        try:
            p = state.ROOT / name
            if p.is_symlink():
                info["present"] = True
                info["broken"] = not p.exists()
            elif p.exists():
                info["present"] = True
        except OSError:
            pass
        out[name] = info
    return out


def collect():
    """Synthesize the full health payload; never raises (each section degrades)."""
    return {
        "ts": int(time.time() * 1000),
        "server": _server_section(),
        "watchers": _watchers_section(),
        "lock": _lock_section(),
        "state": _state_section(),
        "links": _links_section(),
    }


def _fmt_age(ms, now_ms):
    if ms is None:
        return "never"
    s = max(0, (now_ms - ms) // 1000)
    if s < 60:
        return f"{s}s ago"
    m = s // 60
    if m < 60:
        return f"{m}m ago"
    return f"{m // 60}h ago"


def _human_lines(h):
    lines = []
    srv = h["server"]
    if srv["alive"]:
        port = f", port {srv['port']} listening" if srv["listening"] else ""
        lines.append(f"server: pid {srv['pid']} alive{port}")
    elif srv["pid"]:
        lines.append(f"server: stale pid file (pid {srv['pid']}); fix with: board serve --restart")
    else:
        lines.append("server: not running; fix with: board serve --restart")
    parts = []
    for w in h["watchers"]:
        if w["running"]:
            parts.append(f"{w['name']} running (pid {w['pid']}, last poll {_fmt_age(w['last_poll_ms'], h['ts'])})")
        else:
            parts.append(f"{w['name']} stopped")
    lines.append("watchers: " + "; ".join(parts))
    lines.append("lock: " + ("CONTENDED" if h["lock"]["contended"] else "free"))
    st = h["state"]
    idx = f"{st['index_age_ms'] // 1000}s old" if st["index_age_ms"] is not None else "no index"
    lines.append(f"state: {st['files']} files, {st['bytes'] // 1024} KB, index {idx}")
    link_parts = []
    for name in ("briefs", "worktrees"):
        info = h["links"][name]
        if info["broken"]:
            link_parts.append(f"{name} BROKEN")
        elif info["present"]:
            link_parts.append(f"{name} ok")
        else:
            link_parts.append(f"{name} missing")
    lines.append("links: " + ", ".join(link_parts))
    return lines


def cmd_health(a):
    as_json = False
    for tok in a:
        if tok == "--json":
            as_json = True
        else:
            state.die(f"unknown health flag {tok!r}; use board health {HEALTH_USAGE}")
    h = collect()
    if as_json:
        print(json.dumps(h))
        return
    for line in _human_lines(h):
        print(line)
