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

# A running watcher whose last poll is older than this is treated as wedged.
COLLECTOR_STALE_MS = 60_000
# Lane states that produce activity; a running lane with no recorded session is
# invisible to every session-keyed watcher. Reviewing (`a`) lanes are live too.
RUNNING_LANE_STATES = frozenset({"r", "a", "v"})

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


def collector_status(watchers=None):
    """Synthesize the collector verdict shared by `board health`, serve, and the UI.

    Path-free and never raises: every part degrades to a neutral value. `state`
    is `idle` (nobody needed), `off` (no watcher runs), `stale` (a watcher runs
    but has not polled recently), or `on`. `unbound` names running lanes that no
    watcher can see because they recorded no session ID.
    """
    out = {
        "state": "off",
        "running": [],
        "last_poll_ms": None,
        "live_batches": 0,
        "live_lanes": 0,
        "unbound": [],
        "unbound_count": 0,
        "fix": "",
    }
    try:
        if watchers is None:
            watchers = _watchers_section()
        running = [w for w in watchers if w.get("running")]
        out["running"] = [w.get("name") or "watcher" for w in running]
        polls = [w.get("last_poll_ms") for w in running if w.get("last_poll_ms")]
        if polls:
            out["last_poll_ms"] = max(polls)
    except Exception:
        pass
    try:
        now_ms = int(time.time() * 1000)
        live_batches = [
            (bid, doc) for bid, doc in state.iter_batches() if state.is_live_batch(doc, now_ms)
        ]
        out["live_batches"] = len(live_batches)
        lanes = 0
        unbound = []
        unbound_count = 0
        for bid, doc in live_batches:
            for lane in doc.get("lanes") or []:
                if not isinstance(lane, dict):
                    continue
                if lane.get("state") in state.TERMINAL_STATES:
                    continue
                lanes += 1
                if lane.get("state") not in RUNNING_LANE_STATES:
                    continue
                if lane.get("session"):
                    continue
                if any(
                    isinstance(ev, dict)
                    and isinstance(ev.get("changes"), dict)
                    and ev["changes"].get("session")
                    for ev in lane.get("history") or []
                ):
                    continue
                unbound_count += 1
                if len(unbound) < 8:
                    unbound.append({"batch": bid, "lane": lane.get("id") or "?"})
        out["live_lanes"] = lanes
        out["unbound"] = unbound
        out["unbound_count"] = unbound_count
    except Exception:
        pass
    try:
        running = bool(out["running"])
        if not running and out["live_batches"] == 0:
            out["state"] = "idle"
        elif not running:
            out["state"] = "off"
        elif out["last_poll_ms"] is not None and (
            int(time.time() * 1000) - out["last_poll_ms"] > COLLECTOR_STALE_MS
        ):
            out["state"] = "stale"
        else:
            out["state"] = "on"
        if out["state"] == "off":
            out["fix"] = "adapters/opencode_watcher.py start --board .team-status/board"
        elif out["state"] == "stale":
            out["fix"] = (
                "adapters/opencode_watcher.py stop --board .team-status/board && "
                "adapters/opencode_watcher.py start --board .team-status/board"
            )
        elif out["unbound_count"] > 0:
            first = out["unbound"][0]
            out["fix"] = (
                f"board --batch {first['batch']} --session {first['lane']} <child-session-id>"
            )
    except Exception:
        pass
    return out


def collect():
    """Synthesize the full health payload; never raises (each section degrades)."""
    watchers = _watchers_section()
    return {
        "ts": int(time.time() * 1000),
        "server": _server_section(),
        "watchers": watchers,
        "collector": collector_status(watchers),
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
    col = h.get("collector") or {}
    cstate = str(col.get("state") or "unknown").upper()
    detail = []
    running = col.get("running") or []
    if running:
        detail.append(", ".join(str(name) for name in running))
        if col.get("last_poll_ms") is not None:
            detail.append("last poll " + _fmt_age(col["last_poll_ms"], h["ts"]))
    else:
        live = col.get("live_batches") or 0
        if live:
            noun = "batch" if live == 1 else "batches"
            detail.append(f"no harness watcher running, {live} live {noun} will not update")
        else:
            detail.append("no harness watcher running")
    lines.append(f"collector: {cstate}" + (f" ({'; '.join(detail)})" if detail else ""))
    fix = col.get("fix") or ""
    if fix:
        unbound = col.get("unbound") or []
        extra = ""
        if unbound:
            pairs = ", ".join(f"{u.get('batch')}/{u.get('lane')}" for u in unbound)
            hidden = (col.get("unbound_count") or 0) - len(unbound)
            more = f" (+{hidden} more)" if hidden > 0 else ""
            extra = f"unbound lane(s): {pairs}{more} — "
        lines.append(f"  ACTION: {extra}{fix}")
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
