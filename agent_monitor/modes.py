"""Process-global `--json` / `--dry-run` modes for the board CLI (EX-IDEA-019).

`cli.main()` calls `extract(argv)` once, before any command parses its own
flags. Declared read commands accept `--json`; declared mutations accept
`--dry-run`, and `--json` only together with `--dry-run` (a preview). Undeclared
commands keep their existing flag parsing untouched.
"""
import json
import pathlib

SCHEMA_VERSION = 1

_JSON = False
_DRY = False
_PLANNED = []

_READ = frozenset({"show", "check", "digest", "compare", "stats"})
_MUTATIONS = frozenset({
    "init", "register", "agent start", "agent update", "agent done", "agent fail",
    "retry", "pulse", "usage", "use", "index", "gc", "update",
})
_UNCHANGED = frozenset({
    "_httpd", "stop", "serve", "monitor", "health", "doctor", "project", "verify-base",
})
_COMMANDS = _READ | _UNCHANGED | frozenset({
    "init", "register", "agent", "retry", "pulse", "usage", "use", "index", "gc",
    "compare", "stats",
})


def _command(argv):
    """Resolve the effective command name (skips a leading `--batch <id>` pair)."""
    i = 0
    while i + 1 < len(argv) and argv[i] == "--batch":
        i += 2
    if i >= len(argv):
        return "update"
    name = argv[i]
    if name == "agent" and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
        return f"agent {argv[i + 1]}"
    return name if name in _COMMANDS else "update"


def extract(argv):
    """Strip declared mode flags, record the mode, and return the remaining argv."""
    global _JSON, _DRY
    _JSON = _DRY = False
    _PLANNED.clear()
    if not argv:
        return argv
    command = _command(argv)
    if command not in _READ and command not in _MUTATIONS:
        return argv
    _JSON = "--json" in argv
    if command in _READ:
        return [x for x in argv if x != "--json"]
    _DRY = "--dry-run" in argv
    if _JSON and not _DRY:
        from . import state  # lazy: state imports this module (no cycle at import time)
        state.die("--json on a mutating command requires --dry-run")
    return [x for x in argv if x not in ("--json", "--dry-run")]


def json_mode():
    return _JSON


def dry():
    return _DRY


def _labels(path):
    """Planned-write labels for one state path (used by the preview output)."""
    from . import state
    p = pathlib.Path(path)
    try:
        parts = p.relative_to(state.ROOT).parts
    except ValueError:
        return [p.name]
    if p == state.INDEX_FILE:
        return ["batches.json"]
    if p == state.SESS:
        return ["sessions.json"]
    if p == state.CUR:
        return ["current"]
    if len(parts) == 2 and parts[1] == "status.json":
        return [f"status.json:{parts[0]}", "batches.json"]
    if len(parts) == 2 and parts[0] == "archive":
        return [f"archive/{parts[1]}"]
    return [p.name]


def suppress(*paths):
    """Record the write and return True (no-op) only while a dry-run is active."""
    if not _DRY:
        return False
    for path in paths:
        for label in _labels(path):
            if label not in _PLANNED:
                _PLANNED.append(label)
    return True


def ensure_dir(path):
    """Create a directory unless a dry-run is active."""
    if not _DRY:
        pathlib.Path(path).mkdir(parents=True, exist_ok=True)


def finish(command, human, plan=None):
    """Emit the command result for the active mode (JSON / dry-run / normal)."""
    writes = sorted(set(_PLANNED))
    if _JSON:
        payload = {
            "schema_version": SCHEMA_VERSION, "command": command,
            "dry_run": True, "applied": False, "writes": writes,
            "plan": plan or {},
        }
        print(json.dumps(payload, sort_keys=True))
        return
    if _DRY:
        print(f"dry-run: {human or command}")
        if writes:
            print(f"  would write: {', '.join(writes)}")
        if plan:
            print(f"  plan: {json.dumps(plan, sort_keys=True, separators=(',', ':'))}")
        print("dry-run: nothing written")
        return
    if human:
        print(human)


def alerts_snapshot():
    """Alerts recorded in the on-disk index (`[]` when unreadable)."""
    from . import state
    try:
        payload = json.loads(state.INDEX_FILE.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    return [rec for rec in payload.get("alerts") or [] if isinstance(rec, dict)]
