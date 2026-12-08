"""Project profile (.team-status/project.json) validation and worktree path helpers."""
import json
import os
import pathlib
import re
import sys

from . import state

PROJECT_LAYOUTS = frozenset({"flat", "nested"})
ID_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*$")
REPO_STRING_KEYS = (
    "path",
    "base",
    "lint_gate",
    "test_gate",
    "test_gate_targeted",
    "count_regex",
)
PROJECT_REQUIRED_KEYS = (
    "schema_version",
    "project",
    "issues.adapter",
    "issues.root",
    "issues.layout",
    "briefs.dir",
    "closeout.adapter",
)
PROJECT_USAGE = "[--json]"


def _expand_path(value, base):
    # Shell semantics: expandvars first (an unresolved $VAR stays literal),
    # then expanduser, then absolutize against base.
    path = pathlib.Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    try:
        return path.resolve()
    except OSError:
        return path


def _worktrees_root():
    """Worktree root: env > profile worktrees.root > ROOT.parent/.worktrees.

    The profile read is tolerant so a malformed profile never stops serve; this
    mirrors the briefs-link resolver rather than load_project_profile().
    """
    env = os.environ.get("AGENT_MONITOR_WORKTREES") or os.environ.get("BOARD_WORKTREES")
    if env:
        return pathlib.Path(env)
    try:
        raw = json.loads((state.ROOT / "project.json").read_text())
        value = raw["worktrees"]["root"]
    except (OSError, ValueError, KeyError, TypeError):
        return state.ROOT.parent / ".worktrees"
    if not isinstance(value, str) or not value.strip():
        return state.ROOT.parent / ".worktrees"
    ws_raw = raw.get("workspace_root")
    ws_base = state.ROOT.parent
    if isinstance(ws_raw, str) and ws_raw.strip():
        ws_base = _expand_path(ws_raw, state.ROOT.parent)
    return _expand_path(value, ws_base)


def _normalize_worktree(val):
    wt_root = _worktrees_root()
    norm = val[2:] if val.startswith("./") else val
    if norm.startswith(".worktrees/"):
        norm = str(wt_root / norm[len(".worktrees/"):])
    if not pathlib.Path(norm).is_dir():
        print(
            f"board: warning: worktree {norm!r} does not exist on disk "
            "(did `git -C <repo> worktree add` receive a relative path?)",
            file=sys.stderr,
        )
    return norm


def _profile_get(raw, dotted):
    node = raw
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _validate_id_prefixes(raw, path):
    """Normalize ``issues.id_prefixes`` (mirrors register_locate.py's grammar)."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        state.die(f"invalid project profile at {path}: issues.id_prefixes must be a list")
    out = []
    for entry in raw:
        if isinstance(entry, str):
            for item in entry.split(","):
                item = item.strip()
                if not item:
                    continue
                prefix, sep, floor_raw = item.partition(":")
                prefix = prefix.strip().upper()
                if not ID_PREFIX_RE.fullmatch(prefix):
                    state.die(
                        f"invalid project profile at {path}: "
                        f"issues.id_prefixes prefix {prefix!r} is invalid"
                    )
                floor = 0
                if sep:
                    floor_raw = floor_raw.strip()
                    if not floor_raw.isdigit():
                        state.die(
                            f"invalid project profile at {path}: "
                            f"issues.id_prefixes floor {floor_raw!r} must be a non-negative integer"
                        )
                    floor = int(floor_raw)
                out.append({"prefix": prefix, "floor": floor})
        elif isinstance(entry, dict) and isinstance(entry.get("prefix"), str):
            floor = entry.get("floor", 0)
            if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
                state.die(
                    f"invalid project profile at {path}: issues.id_prefixes floor must be a non-negative integer"
                )
            prefix = entry["prefix"].strip().upper()
            if not ID_PREFIX_RE.fullmatch(prefix):
                state.die(
                    f"invalid project profile at {path}: "
                    f"issues.id_prefixes prefix {entry['prefix']!r} is invalid"
                )
            out.append({"prefix": prefix, "floor": floor})
        else:
            state.die(
                f"invalid project profile at {path}: issues.id_prefixes entries must be strings or objects"
            )
    return out


def _validate_str_list(raw, path, key):
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(s, str) and s.strip() for s in raw):
        state.die(f"invalid project profile at {path}: {key} must be a list of non-empty strings")
    return [s.strip() for s in raw]


def _validate_bool(raw, path, key):
    if raw is None:
        return None
    if not isinstance(raw, bool):
        state.die(f"invalid project profile at {path}: {key} must be a boolean")
    return raw


def _validate_repos(repos, path):
    """Type-check repo entries; the legacy string form ``"main@sha"`` stays valid."""
    for name, entry in repos.items():
        if isinstance(entry, str):
            continue
        if not isinstance(entry, dict):
            state.die(
                f"invalid project profile at {path}: repos.{name} must be an object or a legacy string"
            )
        for key in REPO_STRING_KEYS:
            value = entry.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                state.die(
                    f"invalid project profile at {path}: "
                    f"repos.{name}.{key} must be a non-empty string or null"
                )
        min_tests = entry.get("min_tests")
        if min_tests is not None and (
            isinstance(min_tests, bool) or not isinstance(min_tests, int) or min_tests < 0
        ):
            state.die(
                f"invalid project profile at {path}: repos.{name}.min_tests must be a non-negative integer"
            )
        _validate_bool(entry.get("allow_unknown_count"), path, f"repos.{name}.allow_unknown_count")
        _validate_bool(entry.get("readonly"), path, f"repos.{name}.readonly")
        link_env = entry.get("link_env")
        if link_env is not None and (
            not isinstance(link_env, list)
            or not all(isinstance(s, str) and s.strip() for s in link_env)
        ):
            state.die(
                f"invalid project profile at {path}: "
                f"repos.{name}.link_env must be a list of non-empty strings"
            )


def load_project_profile():
    """Read and validate ROOT/project.json, the workspace machine contract."""
    path = state.ROOT / "project.json"
    if not path.exists():
        state.die(f"no project profile at {path}")
    try:
        raw = json.loads(path.read_text())
    except OSError as exc:
        state.die(f"cannot read project profile at {path}: {exc}")
    except ValueError as exc:
        state.die(f"invalid project profile at {path}: {exc}")
    if not isinstance(raw, dict):
        state.die(f"invalid project profile at {path}: top level must be an object")

    missing = [key for key in PROJECT_REQUIRED_KEYS if _profile_get(raw, key) is None]
    if missing:
        state.die(f"invalid project profile at {path}: missing required key(s): {', '.join(missing)}")

    schema_version = _profile_get(raw, "schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
        state.die(f"invalid project profile at {path}: schema_version must be the integer 1")
    project = _profile_get(raw, "project")
    if not isinstance(project, str) or not project.strip():
        state.die(f"invalid project profile at {path}: project must be a non-empty string")
    for key in ("issues.adapter", "issues.root", "briefs.dir", "closeout.adapter"):
        value = _profile_get(raw, key)
        if not isinstance(value, str) or not value.strip():
            state.die(f"invalid project profile at {path}: {key} must be a non-empty string")
    layout = _profile_get(raw, "issues.layout")
    if not isinstance(layout, str) or layout not in PROJECT_LAYOUTS:
        state.die(
            f"invalid project profile at {path}: issues.layout must be one of "
            f"{', '.join(sorted(PROJECT_LAYOUTS))}, got {layout!r}"
        )

    workspace_raw = raw.get("workspace_root")
    if workspace_raw is None:
        workspace_root = state.ROOT.parent
    elif not isinstance(workspace_raw, str) or not workspace_raw.strip():
        state.die(f"invalid project profile at {path}: workspace_root must be a non-empty string")
    else:
        workspace_root = _expand_path(workspace_raw, state.ROOT.parent)

    board_raw = _profile_get(raw, "board.root")
    if board_raw is None:
        board_root = state.ROOT
    elif not isinstance(board_raw, str) or not board_raw.strip():
        state.die(f"invalid project profile at {path}: board.root must be a non-empty string")
    else:
        board_root = _expand_path(board_raw, workspace_root)

    worktrees_raw = _profile_get(raw, "worktrees.root")
    if worktrees_raw is None:
        worktrees_root = state.ROOT.parent / ".worktrees"
    elif not isinstance(worktrees_raw, str) or not worktrees_raw.strip():
        state.die(f"invalid project profile at {path}: worktrees.root must be a non-empty string")
    else:
        worktrees_root = _expand_path(worktrees_raw, workspace_root)

    state_field = _profile_get(raw, "issues.state_field") or "state"
    if not isinstance(state_field, str) or not state_field.strip():
        state.die(f"invalid project profile at {path}: issues.state_field must be a non-empty string")
    open_states_raw = _profile_get(raw, "issues.open_states")
    if open_states_raw is None:
        open_states = ["open", "in-progress"]
    elif isinstance(open_states_raw, str):
        open_states = [s.strip() for s in open_states_raw.split(",") if s.strip()]
    elif isinstance(open_states_raw, list) and all(isinstance(s, str) for s in open_states_raw):
        open_states = [s for s in open_states_raw if s]
    else:
        state.die(f"invalid project profile at {path}: issues.open_states must be a string or list")

    index_raw = _profile_get(raw, "issues.index")
    if index_raw is None:
        index = None
    elif not isinstance(index_raw, str) or not index_raw.strip():
        state.die(f"invalid project profile at {path}: issues.index must be a non-empty string")
    else:
        index = str(_expand_path(index_raw, workspace_root))

    id_regex = _profile_get(raw, "issues.id_regex")
    if id_regex is not None and (not isinstance(id_regex, str) or not id_regex.strip()):
        state.die(f"invalid project profile at {path}: issues.id_regex must be a non-empty string")

    id_prefixes = _validate_id_prefixes(_profile_get(raw, "issues.id_prefixes"), path)
    legacy_archives = _validate_str_list(_profile_get(raw, "issues.legacy_archives"), path, "issues.legacy_archives")
    repo_dirs = _validate_str_list(_profile_get(raw, "issues.repo_dirs"), path, "issues.repo_dirs")
    forbid_wikilinks = _validate_bool(_profile_get(raw, "issues.forbid_wikilinks"), path, "issues.forbid_wikilinks")

    invariants_raw = raw.get("invariants_doc")
    if invariants_raw is None:
        invariants_doc = None
    elif not isinstance(invariants_raw, str) or not invariants_raw.strip():
        state.die(f"invalid project profile at {path}: invariants_doc must be a non-empty string")
    else:
        invariants_doc = str(_expand_path(invariants_raw, workspace_root))

    closeout_doc_raw = _profile_get(raw, "closeout.doc")
    if closeout_doc_raw is None:
        closeout_doc = None
    elif not isinstance(closeout_doc_raw, str) or not closeout_doc_raw.strip():
        state.die(f"invalid project profile at {path}: closeout.doc must be a non-empty string")
    else:
        closeout_doc = str(_expand_path(closeout_doc_raw, workspace_root))

    briefs_dir = _expand_path(_profile_get(raw, "briefs.dir"), workspace_root)
    archive = _profile_get(raw, "briefs.archive_dir")
    if archive is None:
        archive_dir = briefs_dir / "_archive"
    elif not isinstance(archive, str) or not archive.strip():
        state.die(f"invalid project profile at {path}: briefs.archive_dir must be a non-empty string")
    else:
        archive_dir = _expand_path(archive, workspace_root)
    repos = raw.get("repos", {})
    if not isinstance(repos, dict):
        state.die(f"invalid project profile at {path}: repos must be an object")
    _validate_repos(repos, path)

    return {
        "schema_version": 1,
        "project": project,
        "profile": str(path),
        "workspace_root": str(workspace_root),
        "invariants_doc": invariants_doc,
        "board": {"root": str(board_root)},
        "issues": {
            "adapter": _profile_get(raw, "issues.adapter"),
            "root": str(_expand_path(_profile_get(raw, "issues.root"), workspace_root)),
            "layout": layout,
            "state_field": state_field,
            "open_states": open_states,
            "index": index,
            "id_regex": id_regex,
            "id_prefixes": id_prefixes,
            "legacy_archives": legacy_archives,
            "repo_dirs": repo_dirs,
            "forbid_wikilinks": forbid_wikilinks,
        },
        "briefs": {"dir": str(briefs_dir), "archive_dir": str(archive_dir)},
        "closeout": {"adapter": _profile_get(raw, "closeout.adapter"), "doc": closeout_doc},
        "worktrees": {"root": str(worktrees_root)},
        "repos": dict(repos),
    }
