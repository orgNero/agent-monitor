#!/usr/bin/env python3
"""Deterministic workspace CLI: preflight facts, repo gates, and worktrees.

Usage:
    wf preflight [--items "<ids>"] [--repo r1,r2]
    wf gate <repo> [--at <worktree>] [--targeted] [--lint-only|--tests-only]
                   [--min-tests N] [--allow-unknown-count] [--tail N]
    wf worktree add <batch> <repo> <item> <pinned-sha> [--lane L] [--no-link-env]
    wf worktree merge <batch> <repo> <target> <source...> [--message TEXT]
                     [--no-abort|--leave-conflicts]
    wf worktree merge-base <batch> <repo> <base-branch> <pinned-sha> [--source BRANCH]
    wf worktree prune <batch> [--repo R] [--into BRANCH] [--include-review]
    wf closeout --batch <batch> [--dry-run]
    wf audit-diff --at <worktree> [--range <base>..HEAD] [--brief <path>] [--json]
    wf handoff --batch <batch> --lane <lane> [--json]
    wf issue new --kind <bug|drift|idea> --title "<topic>" [--repo R] [--dry-run|--json]

Exit codes: 0 success, 1 runtime/gate/merge failure, 2 usage/profile/config.
Every error prints ``wf: <message>`` on stderr.

The CLI is stdlib-only. It reads the workspace profile at
``<workspace>/.team-status/project.json`` and never writes it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
DEFAULT_LINK_ENV = (".venv", ".env")
DEFAULT_TAIL = 80
DEFAULT_OPEN_STATES = ("open", "in-progress")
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
COUNT_PATTERNS = (
    re.compile(r"^Ran (\d+) tests? in", re.MULTILINE),
    re.compile(r"(\d+) passed"),
    re.compile(r"test result: ok\. (\d+) passed"),
)


class WfError(Exception):
    """A controlled failure with an exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def die(message: str, code: int = 2) -> None:
    raise WfError(message, code)


# ---------------------------------------------------------------------------
# Profile and workspace resolution
# ---------------------------------------------------------------------------


def _abs(value: str | os.PathLike[str], base: Path) -> Path:
    # Shell semantics: expandvars first (an unresolved $VAR stays literal),
    # then expanduser, then absolutize against base.
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def find_workspace() -> tuple[Path, Path]:
    """Return ``(workspace, default_board_root)``."""
    env = os.environ.get("AGENT_MONITOR_DIR") or os.environ.get("BOARD_DIR")
    if env:
        root = Path(env).expanduser().resolve()
        if (root / "project.json").is_file():
            return root.parent, root
        if (root / ".team-status" / "project.json").is_file():
            return root, root / ".team-status"
        return root.parent, root
    cwd = Path.cwd()
    for base in (cwd, *cwd.parents):
        candidate = base / ".team-status" / "project.json"
        if candidate.is_file():
            return base, base / ".team-status"
    die(
        f"no .team-status/project.json found from {cwd}; "
        "set AGENT_MONITOR_DIR or BOARD_DIR"
    )
    raise AssertionError("unreachable")


def _profile_get(raw: object, dotted: str) -> object:
    node = raw
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _validate_id_prefixes(raw: object, path: Path) -> list[dict] | None:
    """Normalize ``issues.id_prefixes`` (mirrors register_locate.py's grammar)."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        die(f"invalid project profile at {path}: issues.id_prefixes must be a list")
    out: list[dict] = []
    for entry in raw:
        if isinstance(entry, str):
            for item in entry.split(","):
                item = item.strip()
                if not item:
                    continue
                prefix, sep, floor_raw = item.partition(":")
                prefix = prefix.strip().upper()
                if not ID_PREFIX_RE.fullmatch(prefix):
                    die(
                        f"invalid project profile at {path}: "
                        f"issues.id_prefixes prefix {prefix!r} is invalid"
                    )
                floor = 0
                if sep:
                    floor_raw = floor_raw.strip()
                    if not floor_raw.isdigit():
                        die(
                            f"invalid project profile at {path}: "
                            f"issues.id_prefixes floor {floor_raw!r} must be a non-negative integer"
                        )
                    floor = int(floor_raw)
                out.append({"prefix": prefix, "floor": floor})
        elif isinstance(entry, dict) and isinstance(entry.get("prefix"), str):
            floor = entry.get("floor", 0)
            if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
                die(
                    f"invalid project profile at {path}: issues.id_prefixes floor must be a non-negative integer"
                )
            prefix = entry["prefix"].strip().upper()
            if not ID_PREFIX_RE.fullmatch(prefix):
                die(
                    f"invalid project profile at {path}: "
                    f"issues.id_prefixes prefix {entry['prefix']!r} is invalid"
                )
            out.append({"prefix": prefix, "floor": floor})
        else:
            die(
                f"invalid project profile at {path}: issues.id_prefixes entries must be strings or objects"
            )
    return out


def _validate_str_list(raw: object, path: Path, key: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(s, str) and s.strip() for s in raw):
        die(f"invalid project profile at {path}: {key} must be a list of non-empty strings")
    return [s.strip() for s in raw]


def _validate_bool(raw: object, path: Path, key: str) -> bool | None:
    if raw is None:
        return None
    if not isinstance(raw, bool):
        die(f"invalid project profile at {path}: {key} must be a boolean")
    return raw


def _validate_repos(repos: dict, path: Path) -> None:
    """Type-check repo entries; the legacy string form ``"main@sha"`` stays valid."""
    for name, entry in repos.items():
        if isinstance(entry, str):
            continue
        if not isinstance(entry, dict):
            die(
                f"invalid project profile at {path}: repos.{name} must be an object or a legacy string"
            )
        for key in REPO_STRING_KEYS:
            value = entry.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                die(
                    f"invalid project profile at {path}: "
                    f"repos.{name}.{key} must be a non-empty string or null"
                )
        min_tests = entry.get("min_tests")
        if min_tests is not None and (
            isinstance(min_tests, bool) or not isinstance(min_tests, int) or min_tests < 0
        ):
            die(
                f"invalid project profile at {path}: repos.{name}.min_tests must be a non-negative integer"
            )
        _validate_bool(entry.get("allow_unknown_count"), path, f"repos.{name}.allow_unknown_count")
        _validate_bool(entry.get("readonly"), path, f"repos.{name}.readonly")
        link_env = entry.get("link_env")
        if link_env is not None and (
            not isinstance(link_env, list)
            or not all(isinstance(s, str) and s.strip() for s in link_env)
        ):
            die(
                f"invalid project profile at {path}: "
                f"repos.{name}.link_env must be a list of non-empty strings"
            )


def load_profile(workspace: Path, default_board_root: Path) -> dict:
    path = default_board_root / "project.json"
    if not path.exists():
        die(f"no project profile at {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        die(f"cannot read project profile at {path}: {exc}")
    except ValueError as exc:
        die(f"invalid project profile at {path}: {exc}")
    if not isinstance(raw, dict):
        die(f"invalid project profile at {path}: top level must be an object")

    missing = [key for key in PROJECT_REQUIRED_KEYS if _profile_get(raw, key) is None]
    if missing:
        die(f"invalid project profile at {path}: missing required key(s): {', '.join(missing)}")
    schema_version = _profile_get(raw, "schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
        die(f"invalid project profile at {path}: schema_version must be the integer 1")
    project = _profile_get(raw, "project")
    if not isinstance(project, str) or not project.strip():
        die(f"invalid project profile at {path}: project must be a non-empty string")
    for key in ("issues.adapter", "issues.root", "briefs.dir", "closeout.adapter"):
        value = _profile_get(raw, key)
        if not isinstance(value, str) or not value.strip():
            die(f"invalid project profile at {path}: {key} must be a non-empty string")
    layout = _profile_get(raw, "issues.layout")
    if not isinstance(layout, str) or layout not in PROJECT_LAYOUTS:
        die(
            f"invalid project profile at {path}: issues.layout must be one of "
            f"{', '.join(sorted(PROJECT_LAYOUTS))}, got {layout!r}"
        )
    repos = raw.get("repos", {})
    if not isinstance(repos, dict):
        die(f"invalid project profile at {path}: repos must be an object")
    _validate_repos(repos, path)

    id_prefixes = _validate_id_prefixes(_profile_get(raw, "issues.id_prefixes"), path)
    legacy_archives = _validate_str_list(_profile_get(raw, "issues.legacy_archives"), path, "issues.legacy_archives")
    repo_dirs = _validate_str_list(_profile_get(raw, "issues.repo_dirs"), path, "issues.repo_dirs")
    forbid_wikilinks = _validate_bool(_profile_get(raw, "issues.forbid_wikilinks"), path, "issues.forbid_wikilinks")

    invariants_raw = raw.get("invariants_doc")
    if invariants_raw is None:
        invariants_doc = None
    elif not isinstance(invariants_raw, str) or not invariants_raw.strip():
        die(f"invalid project profile at {path}: invariants_doc must be a non-empty string")
    else:
        invariants_doc = str(_abs(invariants_raw, workspace))

    closeout_doc_raw = _profile_get(raw, "closeout.doc")
    if closeout_doc_raw is None:
        closeout_doc = None
    elif not isinstance(closeout_doc_raw, str) or not closeout_doc_raw.strip():
        die(f"invalid project profile at {path}: closeout.doc must be a non-empty string")
    else:
        closeout_doc = str(_abs(closeout_doc_raw, workspace))

    state_field = _profile_get(raw, "issues.state_field") or "state"
    open_states_raw = _profile_get(raw, "issues.open_states")
    if open_states_raw is None:
        open_states = list(DEFAULT_OPEN_STATES)
    elif isinstance(open_states_raw, str):
        open_states = [s.strip() for s in open_states_raw.split(",") if s.strip()]
    elif isinstance(open_states_raw, list) and all(isinstance(s, str) for s in open_states_raw):
        open_states = [s for s in open_states_raw if s]
    else:
        die(f"invalid project profile at {path}: issues.open_states must be a string or list")
    if not isinstance(state_field, str) or not state_field.strip():
        die(f"invalid project profile at {path}: issues.state_field must be a non-empty string")

    briefs_dir = _abs(_profile_get(raw, "briefs.dir"), workspace)
    archive_raw = _profile_get(raw, "briefs.archive_dir")
    if archive_raw is None:
        archive_dir = briefs_dir / "_archive"
    elif not isinstance(archive_raw, str) or not archive_raw.strip():
        die(f"invalid project profile at {path}: briefs.archive_dir must be a non-empty string")
    else:
        archive_dir = _abs(archive_raw, workspace)

    worktrees_root: Path | None = None
    worktrees_raw = _profile_get(raw, "worktrees.root")
    if worktrees_raw is not None:
        if not isinstance(worktrees_raw, str) or not worktrees_raw.strip():
            die(f"invalid project profile at {path}: worktrees.root must be a non-empty string")
        worktrees_root = _abs(worktrees_raw, workspace)

    board_root_raw = _profile_get(raw, "board.root")
    if board_root_raw is None:
        board_root = default_board_root
    elif not isinstance(board_root_raw, str) or not board_root_raw.strip():
        die(f"invalid project profile at {path}: board.root must be a non-empty string")
    else:
        board_root = _abs(board_root_raw, workspace)

    return {
        "schema_version": 1,
        "project": project,
        "profile": str(path),
        "workspace": workspace,
        "invariants_doc": invariants_doc,
        "board_root": board_root,
        "board": board_root / "board",
        "issues": {
            "adapter": _profile_get(raw, "issues.adapter"),
            "root": str(_abs(_profile_get(raw, "issues.root"), workspace)),
            "layout": layout,
            "state_field": state_field,
            "open_states": open_states,
            "id_prefixes": id_prefixes,
            "legacy_archives": legacy_archives,
            "repo_dirs": repo_dirs,
            "forbid_wikilinks": forbid_wikilinks,
        },
        "briefs": {"dir": str(briefs_dir), "archive_dir": str(archive_dir)},
        "closeout": {"adapter": _profile_get(raw, "closeout.adapter"), "doc": closeout_doc},
        "worktrees_root": worktrees_root,
        "repos": dict(repos),
    }


def get_profile() -> dict:
    workspace, default_board_root = find_workspace()
    return load_profile(workspace, default_board_root)


def resolve_repo(profile: dict, name: str) -> Path:
    workspace: Path = profile["workspace"]
    raw = profile["repos"].get(name)
    tried: list[Path] = []
    if isinstance(raw, dict):
        rel = raw.get("path")
        if isinstance(rel, str) and rel.strip():
            candidate = _abs(rel, workspace)
            tried.append(candidate)
            if candidate.is_dir():
                return candidate
    candidate = workspace / name
    tried.append(candidate)
    if candidate.is_dir():
        return candidate
    tried.append(workspace)
    if name == profile["project"] or name == workspace.name:
        return workspace
    die(
        f"unknown repo {name!r}; tried: "
        + ", ".join(str(path) for path in dict.fromkeys(tried))
    )
    raise AssertionError("unreachable")


def repo_config(profile: dict, name: str) -> dict:
    raw = profile["repos"].get(name)
    if raw is None:
        die(f"repos.{name} is not configured")
    if not isinstance(raw, dict):
        die(f"repos.{name} must be an object (gate config), got {type(raw).__name__}")
    return raw


def repo_path_from_config(profile: dict, name: str, entry: dict) -> Path:
    rel = entry.get("path")
    if isinstance(rel, str) and rel.strip():
        return _abs(rel, profile["workspace"])
    return resolve_repo(profile, name)


def declared_base(profile: dict, name: str) -> str | None:
    raw = profile["repos"].get(name)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        base = raw.get("base")
        if isinstance(base, str):
            return base
    return None


def _branch_of(base: str | None) -> str | None:
    if not base:
        return None
    return base.rsplit("@", 1)[0]


# ---------------------------------------------------------------------------
# Git and process helpers
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        die(f"cannot run git in {repo}: {exc}", 1)
    raise AssertionError("unreachable")


def run_shell(command: str, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            env=env,
        )
    except OSError as exc:
        die(f"cannot run {command!r} in {cwd}: {exc}", 1)
    raise AssertionError("unreachable")


def _git_ok(repo: Path, *args: str) -> bool:
    return git(repo, *args).returncode == 0


def _short_head(repo: Path) -> str:
    proc = git(repo, "rev-parse", "--short", "HEAD")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _indent(text: str) -> None:
    for line in text.splitlines():
        print(f"  {line}")


def _check_component(kind: str, value: str) -> None:
    if ".." in value or not COMPONENT_RE.match(value):
        die(
            f"invalid {kind} {value!r}; use ^[A-Za-z0-9][A-Za-z0-9._-]*$ and no '..'"
        )


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def _parse_dirty(output: str) -> list[str]:
    files: list[str] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        path = line[3:] if len(line) > 3 else line.strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(path)
    return files


def _repo_facts(name: str, origin: str, path: Path, declared: str | None) -> bool:
    """Print one repo block; return False when it is not a git work tree."""
    print(f"REPO: {name}")
    print(f"ORIGIN: {origin}")
    print(f"PATH: {path}")
    is_git = path.is_dir() and _git_ok(path, "rev-parse", "--is-inside-work-tree")
    if not is_git:
        print("BRANCH: (not a git work tree)")
        print("HEAD: (unknown)")
    else:
        branch_proc = git(path, "rev-parse", "--abbrev-ref", "HEAD")
        branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
        print(f"BRANCH: {branch if branch and branch != 'HEAD' else '(detached)'}")
        print(f"HEAD: {_short_head(path)}")
    if declared:
        print(f"DECLARED: {declared}")
        base_branch = _branch_of(declared)
        declared_sha = declared.rsplit("@", 1)[1] if "@" in declared else ""
        if is_git:
            head_full = git(path, "rev-parse", "HEAD").stdout.strip()
            branch = git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            match = bool(declared_sha) and bool(head_full) and (
                head_full.startswith(declared_sha) or declared_sha.startswith(head_full)
            )
            match = match and (base_branch is None or base_branch == branch)
            print(f"BASE-MATCH: {'yes' if match else 'no'}")
        else:
            print("BASE-MATCH: no")
    else:
        print("DECLARED: (none)")
        print("BASE-MATCH: undeclared")
    if is_git:
        status = git(path, "status", "--porcelain")
        dirty = _parse_dirty(status.stdout)
        print(f"DIRTY: {len(dirty)}")
        for rel in dirty[:20]:
            print(f"DIRTY-FILE: {rel}")
        if len(dirty) > 20:
            print(f"DIRTY-MORE: {len(dirty) - 20}")
    else:
        print("DIRTY: 0")
    return is_git


def cmd_preflight(args: argparse.Namespace) -> int:
    profile = get_profile()
    workspace: Path = profile["workspace"]
    board_root: Path = profile["board_root"]
    board: Path = profile["board"]

    print(f"PROFILE: {profile['profile']}")
    print(f"PROJECT: {profile['project']}")
    print(f"WORKSPACE: {workspace}")
    print(f"BOARD: {board}")
    worktrees_root = profile["worktrees_root"]
    print(f"WORKTREES: {worktrees_root if worktrees_root else '(unset)'}")
    print(f"ISSUES: {profile['issues']['root']} [{profile['issues']['layout']}]")
    print(f"STATE-FIELD: {profile['issues']['state_field']}")
    print(f"OPEN-STATES: {', '.join(profile['issues']['open_states'])}")
    print(f"BRIEFS: {profile['briefs']['dir']}")
    print(f"ARCHIVE: {profile['briefs']['archive_dir']}")
    print(f"CLOSEOUT: {profile['closeout']['adapter']}")
    readonly = sorted(
        name for name, entry in profile["repos"].items()
        if isinstance(entry, dict) and entry.get("readonly") is True
    )
    print(f"READONLY-REPOS: {', '.join(readonly) if readonly else '(none)'}")
    print(f"INVARIANTS: {profile['invariants_doc'] or '(unset)'}")

    failed = False
    names = sorted(profile["repos"])
    for name in names:
        declared = declared_base(profile, name)
        path = resolve_repo(profile, name)
        if not _repo_facts(name, "profile", path, declared):
            failed = True
    if (workspace / ".git").exists() and workspace.name not in profile["repos"]:
        if not _repo_facts(workspace.name, "workspace", workspace, None):
            failed = True

    repo_filter = args.repo or ""
    board_cmd = [sys.executable, str(board), "check"]
    if args.items:
        board_cmd += ["--items", args.items]
    if repo_filter:
        board_cmd += ["--repo", repo_filter]
    board_env = dict(os.environ)
    board_env["AGENT_MONITOR_DIR"] = str(board_root)
    board_env.pop("BOARD_DIR", None)

    print("CLAIMS:")
    if not board.exists():
        print(f"wf: missing board helper at {board}", file=sys.stderr)
        return 1
    claims = run_shell(" ".join(_shquote(part) for part in board_cmd), workspace, board_env)
    claims_text = claims.stdout + (("\n" + claims.stderr) if claims.stderr.strip() else "")
    _indent(claims_text.rstrip("\n"))
    print(f"CLAIMS-EXIT: {claims.returncode}")
    if claims.returncode not in (0, 1):
        print(f"wf: board check crashed (exit {claims.returncode})", file=sys.stderr)
        failed = True

    locate = Path(__file__).resolve().parent / "skills" / "feature-brief" / "scripts" / "register_locate.py"
    print("OPEN-ITEMS:")
    if not locate.is_file():
        print(f"wf: missing {locate}", file=sys.stderr)
        return 1
    locate_cmd = [
        sys.executable, str(locate), "--list-open",
        "--vault-root", profile["issues"]["root"],
        "--layout", profile["issues"]["layout"],
        "--state-field", profile["issues"]["state_field"],
        "--open-states", ",".join(profile["issues"]["open_states"]),
    ]
    if repo_filter and "," not in repo_filter:
        locate_cmd += ["--repo", repo_filter]
    opened = run_shell(" ".join(_shquote(part) for part in locate_cmd), workspace)
    open_text = opened.stdout + (("\n" + opened.stderr) if opened.stderr.strip() else "")
    _indent(open_text.rstrip("\n"))
    if opened.returncode != 0:
        print(f"wf: register_locate.py crashed (exit {opened.returncode})", file=sys.stderr)
        failed = True

    return 1 if failed else 0


def _shquote(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:=,@+-]+", value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# gate
# ---------------------------------------------------------------------------


def _tail(text: str, limit: int) -> tuple[str, int]:
    lines = text.splitlines()
    if limit > 0 and len(lines) > limit:
        return "\n".join(lines[-limit:]), len(lines) - limit
    return "\n".join(lines), 0


def _emit_stream(label: str, text: str, limit: int) -> None:
    print(f"---- {label} ----")
    if not text:
        return
    body, omitted = _tail(text, limit)
    if omitted:
        print(f"... {omitted} earlier lines omitted (rerun with --tail 0)")
    print(body)


def _extract_count(text: str, pattern: str | None) -> int | None:
    if pattern:
        try:
            match = re.search(pattern, text, re.MULTILINE)
        except re.error as exc:
            die(f"invalid count_regex {pattern!r}: {exc}")
        if not match:
            return None
        value = match.group(1) if match.groups() else match.group(0)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    for regex in COUNT_PATTERNS:
        match = regex.search(text)
        if match:
            return int(match.group(1))
    return None


def cmd_gate(args: argparse.Namespace) -> int:
    profile = get_profile()
    name = args.repo
    entry = repo_config(profile, name)
    path = repo_path_from_config(profile, name, entry)
    if args.at:
        path = Path(args.at).expanduser().resolve()
        if not path.is_dir():
            die(f"worktree path does not exist: {path}", 1)
        if not _git_ok(path, "rev-parse", "--is-inside-work-tree"):
            die(f"not a git work tree: {path}")
    if not path.is_dir():
        die(f"repo path does not exist: {path}", 1)

    run_lint = not args.tests_only
    run_tests = not args.lint_only
    lint_cmd = entry.get("lint_gate")
    if run_lint and (not isinstance(lint_cmd, str) or not lint_cmd.strip()):
        die(f"repos.{name}.lint_gate is not configured")

    targeted = bool(args.targeted)
    targeted_note = False
    if run_tests:
        if targeted and isinstance(entry.get("test_gate_targeted"), str) and entry["test_gate_targeted"].strip():
            test_cmd = entry["test_gate_targeted"]
        else:
            test_cmd = entry.get("test_gate")
            if targeted:
                targeted_note = True
        if not isinstance(test_cmd, str) or not test_cmd.strip():
            die(f"repos.{name}.test_gate is not configured")

    print(f"REPO: {name}")
    print(f"PATH: {path}")

    lint_proc = None
    if run_lint:
        print(f"LINT-CMD: {lint_cmd}")
        lint_proc = run_shell(lint_cmd, path)
        print(f"LINT-EXIT: {lint_proc.returncode}")
        _emit_stream("lint stdout", lint_proc.stdout, args.tail)
        _emit_stream("lint stderr", lint_proc.stderr, args.tail)

    test_proc = None
    if run_tests:
        if targeted_note:
            print("TARGETED: (not configured, using test_gate)")
        print(f"TEST-CMD: {test_cmd}")
        test_proc = run_shell(test_cmd, path)
        print(f"TEST-EXIT: {test_proc.returncode}")
        _emit_stream("test stdout", test_proc.stdout, args.tail)
        _emit_stream("test stderr", test_proc.stderr, args.tail)

    default_min = entry.get("min_tests", 1)
    if not isinstance(default_min, int) or isinstance(default_min, bool):
        default_min = 1
    minimum = default_min
    if args.min_tests is not None:
        minimum = max(minimum, args.min_tests)
    allow_unknown = bool(entry.get("allow_unknown_count")) or bool(args.allow_unknown_count)

    ok = True
    if lint_proc is not None and lint_proc.returncode != 0:
        ok = False
    if test_proc is not None and test_proc.returncode != 0:
        ok = False

    if not run_tests:
        print(f"COUNT: skipped   MIN: {minimum}")
    else:
        combined = test_proc.stdout + "\n" + test_proc.stderr
        pattern = entry.get("count_regex")
        if pattern is not None and not isinstance(pattern, str):
            die(f"repos.{name}.count_regex must be a string")
        count = _extract_count(combined, pattern)
        if count is None:
            print(f"COUNT: unknown   MIN: {minimum}")
            if allow_unknown:
                print("COUNT-WARN: unknown test count allowed")
            else:
                print(
                    f"COUNT-UNKNOWN: no test count matched; set "
                    f"repos.{name}.count_regex or pass --allow-unknown-count"
                )
                ok = False
        else:
            print(f"COUNT: {count}   MIN: {minimum}")
            if count == 0:
                print("COUNT-ZERO: 0 tests reported")
                ok = False
            elif count < minimum:
                ok = False

    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# worktree
# ---------------------------------------------------------------------------


def _worktrees_root(profile: dict) -> Path:
    root = profile["worktrees_root"]
    if root is None:
        die("worktrees.root is not configured in the project profile")
    return root


def _link_env_names(profile: dict, name: str) -> list[str]:
    raw = profile["repos"].get(name)
    if isinstance(raw, dict) and isinstance(raw.get("link_env"), list):
        return [item for item in raw["link_env"] if isinstance(item, str)]
    return list(DEFAULT_LINK_ENV)


def _dirty_ignoring_link_env(profile: dict, name: str, output: str) -> list[str]:
    """Parse dirty paths, ignoring the symlinks ``worktree add`` creates."""
    ignores = _link_env_names(profile, name)
    kept: list[str] = []
    for path in _parse_dirty(output):
        if any(
            path == item or path.startswith(item.rstrip("/") + "/")
            for item in ignores
        ):
            continue
        kept.append(path)
    return kept


def _unlink_link_env(profile: dict, name: str, path: Path) -> None:
    """Remove only the ``link_env`` symlinks so ``worktree remove`` is not blocked."""
    for rel in _link_env_names(profile, name):
        dest = path / rel
        if dest.is_symlink():
            try:
                dest.unlink()
            except OSError:
                pass


def _link_env_into_worktree(repo_path: Path, wt_path: Path, rels: list[str]) -> list[str]:
    """Symlink each ``link_env`` rel into the worktree; warn-and-skip on failure.

    Returns the rels that could not be linked (e.g. Windows without Developer
    Mode cannot create symlinks); the worktree bootstrap degrades instead of
    dying so the rest of ``worktree add`` still succeeds.
    """
    skipped: list[str] = []
    for rel in rels:
        src = repo_path / rel
        dest = wt_path / rel
        if not src.exists() or os.path.lexists(dest):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            dest.symlink_to(src, target_is_directory=src.is_dir())
        except OSError as exc:
            print(f"LINK_ENV_SKIP: {rel} ({exc})")
            skipped.append(rel)
            continue
        print(f"LINK_ENV: {rel} -> {src}")
    return skipped


def cmd_worktree_add(args: argparse.Namespace) -> int:
    _check_component("batch", args.batch)
    _check_component("repo", args.repo)
    _check_component("item", args.item)

    profile = get_profile()
    workspace: Path = profile["workspace"]
    root = _worktrees_root(profile)
    repo_path = resolve_repo(profile, args.repo)

    path = root / args.batch / args.repo / args.item
    branch = f"team/{args.batch}/{args.item}"
    if path.resolve().is_relative_to(repo_path.resolve()):
        die(f"worktree path {path} resolves inside repo {repo_path}; configure worktrees.root elsewhere")
    if os.path.lexists(path):
        die(f"worktree path already exists: {path}", 1)
    if _git_ok(repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
        die(f"branch already exists: {branch}", 1)

    resolved = git(repo_path, "rev-parse", "--verify", f"{args.pinned_sha}^{{commit}}")
    if resolved.returncode != 0:
        sys.stderr.write(resolved.stdout + resolved.stderr)
        die(f"cannot resolve {args.pinned_sha!r} in {repo_path}", 1)
    full_sha = resolved.stdout.strip()

    path.parent.mkdir(parents=True, exist_ok=True)
    created = git(repo_path, "worktree", "add", "-b", branch, str(path), full_sha)
    if created.returncode != 0:
        sys.stdout.write(created.stdout)
        sys.stderr.write(created.stderr)
        die(f"git worktree add failed for {branch}", 1)

    if not args.no_link_env:
        _link_env_into_worktree(repo_path, path, _link_env_names(profile, args.repo))

    print(f"WORKTREE: {path}")
    print(f"BRANCH: {branch}")
    print(f"BASE: {full_sha}")

    if args.lane:
        board = profile["board"]
        if not board.exists():
            die(f"missing board helper at {board}", 1)
        board_env = dict(os.environ)
        board_env["AGENT_MONITOR_DIR"] = str(profile["board_root"])
        board_env.pop("BOARD_DIR", None)
        marked = subprocess.run(
            [sys.executable, str(board), "--batch", args.batch, "--worktree", args.lane, str(path)],
            capture_output=True,
            text=True,
            cwd=str(workspace),
            env=board_env,
        )
        if marked.returncode != 0:
            sys.stdout.write(marked.stdout)
            sys.stderr.write(marked.stderr)
            print(f"BOARD: FAILED (rerun board --worktree {args.lane} {path})")
            return 1
    return 0


def cmd_worktree_merge(args: argparse.Namespace) -> int:
    _check_component("batch", args.batch)
    _check_component("repo", args.repo)
    _check_component("target", args.target)
    if args.message and len(args.sources) != 1:
        die("--message is only valid with a single source")

    profile = get_profile()
    root = _worktrees_root(profile)
    path = root / args.batch / args.repo / args.target
    branch = f"team/{args.batch}/{args.target}"
    if not path.is_dir():
        die(f"worktree does not exist: {path}", 1)

    current = git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current != branch:
        die(f"worktree {path} is on {current!r}, expected {branch!r}", 1)
    dirty = _dirty_ignoring_link_env(
        profile, args.repo, git(path, "status", "--porcelain").stdout
    )
    if dirty:
        print("\n".join(dirty))
        die(f"worktree {path} is dirty", 1)

    for source in args.sources:
        if not _git_ok(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{source}"):
            die(f"source branch not found: {source}", 1)

    for source in args.sources:
        message = args.message or f"team({args.batch}): merge {source}"
        merged = git(path, "merge", "--no-ff", "-m", message, source)
        if merged.returncode != 0:
            sys.stdout.write(merged.stdout)
            sys.stderr.write(merged.stderr)
            conflicted = git(path, "diff", "--name-only", "--diff-filter=U")
            paths = [line for line in conflicted.stdout.splitlines() if line.strip()]
            for rel in paths:
                print(f"CONFLICT: {rel}")
            if args.no_abort:
                print(
                    f"MERGE: CONFLICT (left in progress; {len(paths)} conflicting paths)"
                )
                return 1
            git(path, "merge", "--abort")
            print(f"MERGE: FAILED (aborted; {len(paths)} conflicting paths)")
            return 1
        print(f"MERGED: {source} -> {_short_head(path)}")

    print(f"HEAD: {_short_head(path)}")
    return 0


def cmd_worktree_merge_base(args: argparse.Namespace) -> int:
    _check_component("batch", args.batch)
    _check_component("repo", args.repo)
    if args.source is not None and (
        not args.source.strip() or args.source == args.base_branch
    ):
        die("refusing merge-base: --source must name a branch other than the base", 1)

    profile = get_profile()
    repo_path = resolve_repo(profile, args.repo)

    source = args.source or f"team/{args.batch}/review"
    source_ref = f"refs/heads/{source}"
    source_key = "source" if args.source else "review"

    current = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    dirty_raw = git(repo_path, "status", "--porcelain").stdout
    dirty = _parse_dirty(dirty_raw)
    head_full = git(repo_path, "rev-parse", "HEAD").stdout.strip()
    expected_proc = git(repo_path, "rev-parse", "--verify", f"{args.pinned_sha}^{{commit}}")
    expected = expected_proc.stdout.strip()
    has_source = _git_ok(repo_path, "rev-parse", "--verify", "--quiet", source_ref)

    problems = []
    if current != args.base_branch:
        problems.append("branch")
    if dirty:
        problems.append("dirty")
    if not expected or head_full != expected:
        problems.append("head")
    if not has_source:
        problems.append(source_key)
    if problems:
        print(f"BRANCH: {current}")
        print(f"DIRTY: {len(dirty)}")
        print(f"HEAD: {head_full}")
        print(f"EXPECTED: {expected or '(unresolved)'}")
        if not has_source:
            label = "SOURCE" if args.source else "REVIEW"
            print(f"{label}: missing {source_ref}")
        die(
            "refusing merge-base: " + ", ".join(problems) + " mismatch",
            1,
        )

    old = _short_head(repo_path)
    merged = git(repo_path, "merge", "--no-edit", source_ref)
    if merged.returncode != 0:
        sys.stdout.write(merged.stdout)
        sys.stderr.write(merged.stderr)
        conflicted = git(repo_path, "diff", "--name-only", "--diff-filter=U")
        paths = [line for line in conflicted.stdout.splitlines() if line.strip()]
        for rel in paths:
            print(f"CONFLICT: {rel}")
        git(repo_path, "merge", "--abort")
        print(f"MERGE: FAILED (aborted; {len(paths)} conflicting paths)")
        return 1
    new = _short_head(repo_path)
    print(f"BASE: {args.base_branch} {old} -> {new}")
    print(f"MERGED: {source}")
    return 0


def _worktree_blocks(repo_path: Path) -> list[tuple[Path, str | None]]:
    proc = git(repo_path, "worktree", "list", "--porcelain")
    blocks: list[tuple[Path, str | None]] = []
    worktree: Path | None = None
    branch: str | None = None
    for line in proc.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            if worktree is not None:
                blocks.append((worktree, branch))
            worktree = Path(line[len("worktree "):])
            branch = None
        elif line.startswith("branch refs/heads/"):
            branch = line[len("branch refs/heads/"):]
        elif line == "" and worktree is not None:
            blocks.append((worktree, branch))
            worktree = None
            branch = None
    return blocks


def cmd_worktree_prune(args: argparse.Namespace) -> int:
    _check_component("batch", args.batch)

    profile = get_profile()
    root = _worktrees_root(profile)
    batch_root = root / args.batch

    if args.repo:
        names = [args.repo]
    else:
        names = sorted(profile["repos"])
        if not names:
            workspace: Path = profile["workspace"]
            if (workspace / ".git").exists():
                names = [workspace.name]

    if not names:
        die("no repos configured and the workspace is not a git tree")

    failed = False
    removed_total = 0
    deleted_total = 0
    for name in names:
        repo_path = resolve_repo(profile, name)
        into = args.into or _branch_of(declared_base(profile, name))
        if not into:
            branch_proc = git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
            into = branch_proc.stdout.strip()
        print(f"REPO: {name}")
        print(f"INTO: {into or '(detached)'}")
        if not into or into == "HEAD":
            print(f"wf: no target branch for {name}; skipping", file=sys.stderr)
            failed = True
            continue

        repo_batch_root = batch_root / name
        blocks = _worktree_blocks(repo_path)
        for path, branch in blocks:
            try:
                inside = path.resolve().is_relative_to(repo_batch_root.resolve())
            except OSError:
                inside = False
            if not inside or branch is None:
                continue
            if branch == f"team/{args.batch}/review" and not args.include_review:
                continue
            status = git(path, "status", "--porcelain")
            if status.returncode != 0:
                continue
            if _dirty_ignoring_link_env(profile, name, status.stdout):
                continue
            if not _git_ok(repo_path, "merge-base", "--is-ancestor", branch, into):
                continue
            _unlink_link_env(profile, name, path)
            removed = git(repo_path, "worktree", "remove", str(path))
            if removed.returncode != 0:
                sys.stdout.write(removed.stdout)
                sys.stderr.write(removed.stderr)
                failed = True
                continue
            print(f"REMOVE: {path}")
            removed_total += 1

        git(repo_path, "worktree", "prune")

        remaining = {branch for _path, branch in _worktree_blocks(repo_path) if branch}
        refs = git(
            repo_path,
            "for-each-ref",
            "--format=%(refname:short)",
            f"refs/heads/team/{args.batch}/",
        )
        for branch in [line for line in refs.stdout.splitlines() if line.strip()]:
            if branch == f"team/{args.batch}/review" and not args.include_review:
                continue
            if branch in remaining:
                continue
            if not _git_ok(repo_path, "merge-base", "--is-ancestor", branch, into):
                continue
            deleted = git(repo_path, "branch", "-d", branch)
            if deleted.returncode != 0:
                sys.stdout.write(deleted.stdout)
                sys.stderr.write(deleted.stderr)
                failed = True
                continue
            print(f"BRANCH-DELETED: {branch}")
            deleted_total += 1

        for candidate in (repo_batch_root, batch_root):
            try:
                candidate.rmdir()
            except OSError:
                pass

    print(f"PRUNED: {removed_total} worktrees, {deleted_total} branches")
    return 1 if failed else 0


def cmd_closeout(args) -> int:
    workflows = Path(__file__).resolve().parent
    if str(workflows) not in sys.path:
        sys.path.insert(0, str(workflows))
    from closeout import run_closeout

    return run_closeout(get_profile(), args.batch, args.dry_run)


def cmd_audit_diff(args) -> int:
    workflows = Path(__file__).resolve().parent
    if str(workflows) not in sys.path:
        sys.path.insert(0, str(workflows))
    from audit_diff import AuditError, run_audit

    try:
        return run_audit(get_profile(), args.at, args.range, args.brief, args.json)
    except AuditError as exc:
        raise WfError(str(exc), exc.code) from exc


def cmd_handoff(args) -> int:
    workflows = Path(__file__).resolve().parent
    if str(workflows) not in sys.path:
        sys.path.insert(0, str(workflows))
    from handoff import HandoffError, run_handoff

    try:
        return run_handoff(get_profile(), args.batch, args.lane, args.json)
    except HandoffError as exc:
        raise WfError(str(exc), exc.code) from exc


# ---------------------------------------------------------------------------
# Parser and dispatch
# ---------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        die(message, 2)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="wf", description="Deterministic agent-monitor workspace CLI.")
    sub = ap.add_subparsers(dest="command", required=True)

    pre = sub.add_parser("preflight", help="Print hard workspace/profile/repo facts.")
    pre.add_argument("--items", help="Item IDs to check for active claims.")
    pre.add_argument("--repo", help="Comma-separated repo filter for claims.")
    pre.set_defaults(func=cmd_preflight)

    gate = sub.add_parser("gate", help="Run a repo's lint and test gates.")
    gate.add_argument("repo", help="Repo name from the profile.")
    gate.add_argument(
        "--at",
        "--worktree",
        dest="at",
        help="Run in this worktree path instead of repos.<repo>.path.",
    )
    gate.add_argument("--targeted", action="store_true", help="Use test_gate_targeted.")
    modes = gate.add_mutually_exclusive_group()
    modes.add_argument("--lint-only", action="store_true", help="Run only the lint gate.")
    modes.add_argument("--tests-only", action="store_true", help="Run only the test gate.")
    gate.add_argument("--min-tests", type=int, default=None, help="Raise the minimum test count.")
    gate.add_argument(
        "--allow-unknown-count",
        action="store_true",
        help="Warn instead of failing when the test count cannot be parsed.",
    )
    gate.add_argument("--tail", type=int, default=DEFAULT_TAIL, help="Lines per stream (0 = all).")
    gate.set_defaults(func=cmd_gate)

    wt = sub.add_parser("worktree", help="Create, merge, merge-base, and prune worktrees.")
    wt_sub = wt.add_subparsers(dest="worktree_command", required=True)

    add = wt_sub.add_parser("add", help="Create one item worktree from a pinned SHA.")
    add.add_argument("batch")
    add.add_argument("repo")
    add.add_argument("item")
    add.add_argument("pinned_sha")
    add.add_argument("--lane", help="Board lane to mark with --worktree.")
    add.add_argument("--no-link-env", action="store_true", help="Do not symlink link_env files.")
    add.set_defaults(func=cmd_worktree_add)

    merge = wt_sub.add_parser("merge", help="Merge source branches into a target worktree.")
    merge.add_argument("batch")
    merge.add_argument("repo")
    merge.add_argument("target")
    merge.add_argument("sources", nargs="+")
    merge.add_argument("--message", help="Merge message (single source only).")
    merge.add_argument(
        "--no-abort",
        "--leave-conflicts",
        dest="no_abort",
        action="store_true",
        help="Leave conflicts in progress for a pair-merge resolver.",
    )
    merge.set_defaults(func=cmd_worktree_merge)

    base = wt_sub.add_parser(
        "merge-base", help="Merge the review or a single-item branch into a verified base."
    )
    base.add_argument("batch")
    base.add_argument("repo")
    base.add_argument("base_branch")
    base.add_argument("pinned_sha")
    base.add_argument(
        "--source", help="Branch to merge (default: team/<batch>/review)."
    )
    base.set_defaults(func=cmd_worktree_merge_base)

    prune = wt_sub.add_parser("prune", help="Remove merged worktrees and branches.")
    prune.add_argument("batch")
    prune.add_argument("--repo", help="Only this repo.")
    prune.add_argument("--into", help="Branch that must contain a branch before pruning.")
    prune.add_argument("--include-review", action="store_true", help="Also prune the review branch.")
    prune.set_defaults(func=cmd_worktree_prune)

    closeout = sub.add_parser("closeout", help="Apply Phase 4 note close-out and brief archiving.")
    closeout.add_argument("--batch", required=True, help="Batch id under the board root.")
    closeout.add_argument("--dry-run", action="store_true", help="Print the plan and mutate nothing.")
    closeout.set_defaults(func=cmd_closeout)

    audit = sub.add_parser(
        "audit-diff", help="Fail-only pre-review tripwire; prints nothing when clean."
    )
    audit.add_argument("--at", required=True, help="Worktree or repo path to audit.")
    audit.add_argument(
        "--range",
        help="Git range <base>..HEAD; without it only the working-tree check runs.",
    )
    audit.add_argument("--brief", help="Brief bounding changed paths (requires --range).")
    audit.add_argument("--json", action="store_true", help="Machine-readable object only.")
    audit.set_defaults(func=cmd_audit_diff)

    handoff = sub.add_parser(
        "handoff", help="Print a lane's mechanical handoff coordinates (no design context)."
    )
    handoff.add_argument("--batch", required=True, help="Batch id under the board root.")
    handoff.add_argument("--lane", required=True, help="Lane id in that batch's status.json.")
    handoff.add_argument("--json", action="store_true", help="Machine-readable object only.")
    handoff.set_defaults(func=cmd_handoff)

    issue = sub.add_parser("issue", help="Scaffold issue notes with profile-driven IDs.")
    issue_sub = issue.add_subparsers(dest="issue_command", required=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # `wf` symlink -> workflows/
    import issue_new

    issue_new.configure(sys.modules[__name__])
    issue_new.add_parser(issue_sub)

    return ap


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        return int(args.func(args))
    except WfError as exc:
        print(f"wf: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
