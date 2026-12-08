#!/usr/bin/env python3
"""Fail-only pre-review tripwire for ``/team`` Phase 3 (``wf audit-diff``).

Usage:
    audit-diff --at <worktree> [--range <base>..HEAD] [--brief <path>] [--json]

A clean run prints nothing and exits ``0``: no badge, no "scope verified" line.
A violating run prints one ``VIOLATION:`` line per finding plus
``SUMMARY: violations=<n>`` and exits ``1``. Usage, profile, non-git ``--at``,
bad ``--range``, and unreadable ``--brief`` problems exit ``2`` with
``wf: <message>`` on stderr.

``--json`` is for machine consumption and lead debugging only; it must never be
pasted into a reviewer prompt. Without ``--range`` only the working-tree
(``dirty-tree``) check runs.

The module is stdlib-only and importable without ``wf``; only ``main`` lazily
imports ``wf.get_profile``. It never mutates a repo: no writes, no stash, no
index changes.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_LINK_ENV = (".venv", ".env")
ALLOW_MARKER = "audit-diff: allow"
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
ENTRY_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
FILES_TITLE_RE = re.compile(r"\bFiles\b", re.IGNORECASE)
DIRTY_TREE = "dirty-tree"
PERSONAL_PATH = "personal-path"
SECRET = "secret"
SCOPE = "scope"
REGISTRY = "registry"

# Every pattern below is assembled from fragments so this module's own source
# text never matches its own detectors (a lane auditing its own commit range
# must stay clean by construction, not by an exemption).
_USER = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_UNIX_ROOTS = ("/" + "home", "/" + "Users", "/" + "mnt")
_UNIX_PERSONAL = (
    r"(?<![\w.-])(?:"
    + "|".join(re.escape(root) for root in _UNIX_ROOTS)
    + r")/"
    + _USER
    + "/"
)
_WIN_PERSONAL = r"(?<![A-Za-z0-9])[A-Za-z]:" + "\\\\" + "Users" + "\\\\" + _USER + "\\\\"
PERSONAL_PATH_RE = re.compile(_UNIX_PERSONAL + "|" + _WIN_PERSONAL)

_PRIVATE_KEY_RE = re.compile(r"-{5}BEGIN [A-Z0-9 ]*PRIVATE KEY-{5}")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_SECRET_WORDS = ("api_key", "apikey", "secret", "token", "password", "bearer")
_GENERIC_SECRET_RE = re.compile(
    r"\b(?:" + "|".join(_SECRET_WORDS) + r")\b\s*[:=]\s*"
    + r"(?:\"[^\"]{8,}\"|'[^']{8,}')",
    re.IGNORECASE,
)

_REGISTRY_BASENAMES = ("bugs.md", "todo.md", "todo.txt")
_REGISTRY_SEGMENTS = ("bugs", "ideas", "prompts")
_REGISTRY_PREFIXES = ("BUG-", "IDEA-", "EX-IDEA-", "SR-")


class AuditError(Exception):
    """A controlled failure with an exit code (rendered as ``wf: <msg>``)."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def _violation(kind: str, path: str | None, line: int | None, detail: str) -> dict:
    return {"kind": kind, "path": path or "", "line": line, "detail": detail}


# ---------------------------------------------------------------------------
# Git reads
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise AuditError(f"cannot run git in {repo}: {exc}") from None


def _resolve_at(at: str) -> Path:
    path = Path(str(at)).expanduser()
    try:
        path = path.resolve()
    except OSError as exc:
        raise AuditError(f"cannot resolve --at {at}: {exc}") from None
    if not path.is_dir():
        raise AuditError(f"--at is not a directory: {at}")
    proc = git(path, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise AuditError(f"not a git work tree: {at}")
    return path


def _verify_range(at: Path, spec: str) -> None:
    """Accept ``<base>..HEAD``; ``rev-parse --verify`` needs each endpoint alone."""
    if ".." not in spec:
        raise AuditError(f"--range must be <base>..HEAD, got {spec!r}")
    base, _, tip = spec.partition("..")
    for rev in (base, tip):
        if not rev:
            raise AuditError(f"--range must be <base>..HEAD, got {spec!r}")
        if git(at, "rev-parse", "--verify", "--quiet", rev).returncode != 0:
            raise AuditError(f"invalid --range {spec!r}: unknown revision {rev!r}")


def _changed_paths(at: Path, range_spec: str) -> list[str]:
    output = git(at, "diff", "--name-only", range_spec).stdout
    return [line for line in output.splitlines() if line.strip()]


def _read_brief(brief: str) -> str:
    path = Path(str(brief)).expanduser()
    if not path.is_file():
        raise AuditError(f"cannot read brief {brief}: not a file")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditError(f"cannot read brief {brief}: {exc}") from None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def link_env_union(profile: dict) -> list[str]:
    """Names ``wf worktree add`` symlinks; per-repo ``link_env`` else the defaults."""
    names: set[str] = set()
    repos = profile.get("repos") if isinstance(profile, dict) else None
    entries = repos.values() if isinstance(repos, dict) else ()
    for entry in entries:
        declared = entry.get("link_env") if isinstance(entry, dict) else None
        if isinstance(declared, list):
            names.update(item for item in declared if isinstance(item, str))
        else:
            names.update(DEFAULT_LINK_ENV)
    if not isinstance(repos, dict) or not repos:
        names.update(DEFAULT_LINK_ENV)
    return sorted(names)


def _is_link_env(path: str, ignores: list[str]) -> bool:
    top = path.split("/", 1)[0]
    return top in ignores


def parse_untracked(output: str, ignores: list[str]) -> list[dict]:
    """Parse ``git status --porcelain`` into dirty-tree violations."""
    violations: list[dict] = []
    for line in output.splitlines():
        if len(line) < 4:
            continue
        status = line[:2]
        path = line[3:]
        if status == "??" and _is_link_env(path, ignores):
            continue
        violations.append(_violation(DIRTY_TREE, path, None, f"status={status}"))
    return violations


def check_dirty_tree(at: Path, profile: dict) -> list[dict]:
    output = git(at, "status", "--porcelain", "--untracked-files=all").stdout
    return parse_untracked(output, link_env_union(profile))


def scan_added_lines(diff_text: str) -> list[tuple[str | None, int, str]]:
    """Return ``(path, new_line_number, text)`` for every added diff line."""
    added: list[tuple[str | None, int, str]] = []
    path: str | None = None
    lineno = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git"):
            in_hunk = False
            continue
        if line.startswith("@@"):
            match = HUNK_RE.match(line)
            if match:
                lineno = int(match.group(1))
                in_hunk = True
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                target = line[4:].strip()
                if target.startswith("b/"):
                    target = target[2:]
                path = None if target == "/dev/null" else target
            continue
        marker = line[:1]
        if marker == "+":
            added.append((path, lineno, line[1:]))
            lineno += 1
        elif marker == " ":
            lineno += 1
    return added


def check_content(diff_text: str) -> list[dict]:
    """Scan added lines for personal paths and secrets; the allow marker exempts."""
    violations: list[dict] = []
    for path, lineno, text in scan_added_lines(diff_text):
        if ALLOW_MARKER in text:
            continue
        if PERSONAL_PATH_RE.search(text):
            violations.append(
                _violation(PERSONAL_PATH, path, lineno, "machine-local absolute path")
            )
        if (
            _PRIVATE_KEY_RE.search(text)
            or _AWS_KEY_RE.search(text)
            or _GITHUB_TOKEN_RE.search(text)
            or _GENERIC_SECRET_RE.search(text)
        ):
            violations.append(_violation(SECRET, path, lineno, "credential-looking value"))
    return violations


def brief_allowed_paths(text: str) -> list[str]:
    """Backticked repo-relative entries from Files / Target Files / Test Files sections."""
    entries: list[str] = []
    in_files = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            in_files = bool(FILES_TITLE_RE.search(stripped.lstrip("#").strip()))
            continue
        if not in_files:
            continue
        for raw in re.findall(r"`([^`]+)`", line):
            token = raw.strip()
            if not ENTRY_RE.fullmatch(token) or token.startswith("-"):
                continue
            if "/" not in token and "." not in token:
                continue
            entries.append(token.rstrip("/"))
    return entries


def check_scope(changed: list[str], allowed: list[str]) -> list[dict]:
    violations: list[dict] = []
    for path in changed:
        if any(path == entry or path.startswith(entry + "/") for entry in allowed):
            continue
        violations.append(
            _violation(SCOPE, path, None, "path outside brief target/test files")
        )
    return violations


def registry_hit(path: str, adapter: str | None) -> bool:
    """True for an in-repo issue record/brief when the adapter is not ``in-repo*``."""
    if adapter is not None and str(adapter).startswith("in-repo"):
        return False
    parts = path.split("/")
    if parts[-1] in _REGISTRY_BASENAMES:
        return True
    if any(segment in _REGISTRY_SEGMENTS for segment in parts[:-1]):
        return True
    return parts[-1].startswith(_REGISTRY_PREFIXES)


def check_registry(changed: list[str], profile: dict) -> list[dict]:
    issues = profile.get("issues") if isinstance(profile, dict) else None
    adapter = issues.get("adapter") if isinstance(issues, dict) else None
    violations: list[dict] = []
    for path in changed:
        if registry_hit(path, adapter):
            violations.append(
                _violation(REGISTRY, path, None, f"in-repo record (issues.adapter={adapter})")
            )
    return violations


def render(violations: list[dict]) -> str:
    lines: list[str] = []
    for item in violations:
        location = item["path"] if item["line"] is None else f"{item['path']}:{item['line']}"
        lines.append(f"VIOLATION: {item['kind']} {location} {item['detail']}")
    lines.append(f"SUMMARY: violations={len(violations)}")
    return "\n".join(lines)


def _sort_key(item: dict) -> tuple[str, str, int]:
    return (item["kind"], item["path"], -1 if item["line"] is None else item["line"])


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def run_audit(
    profile: dict,
    at: str,
    range_spec: str | None = None,
    brief: str | None = None,
    as_json: bool = False,
) -> int:
    at_path = _resolve_at(at)
    if brief and not range_spec:
        raise AuditError("--brief requires --range")
    if range_spec is not None:
        _verify_range(at_path, range_spec)

    violations = list(check_dirty_tree(at_path, profile))
    if range_spec is not None:
        diff_text = git(at_path, "diff", "-U0", range_spec).stdout
        violations.extend(check_content(diff_text))
        changed = _changed_paths(at_path, range_spec)
        if brief:
            violations.extend(check_scope(changed, brief_allowed_paths(_read_brief(brief))))
        violations.extend(check_registry(changed, profile))

    violations.sort(key=_sort_key)
    if as_json:
        print(
            json.dumps(
                {
                    "at": str(at_path),
                    "clean": not violations,
                    "range": range_spec,
                    "violations": violations,
                },
                sort_keys=True,
            )
        )
    elif violations:
        print(render(violations))
    return 1 if violations else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="audit-diff",
        description="Fail-only pre-review tripwire (silent on a clean run).",
    )
    parser.add_argument("--at", required=True, help="Worktree or repo path to audit.")
    parser.add_argument(
        "--range",
        help="Git range <base>..HEAD for content/scope/registry checks; "
        "without it only the working-tree check runs.",
    )
    parser.add_argument(
        "--brief",
        help="Brief whose Target/Test/Files sections bound changed paths (requires --range).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print one machine-readable object; never paste it into a reviewer prompt.",
    )
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    from wf import WfError, get_profile  # noqa: PLC0415 - lazy so the module stands alone

    try:
        profile = get_profile()
    except WfError as exc:
        print(f"wf: {exc}", file=sys.stderr)
        return exc.code
    try:
        return run_audit(profile, args.at, args.range, args.brief, args.json)
    except (AuditError, WfError) as exc:
        print(f"wf: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
