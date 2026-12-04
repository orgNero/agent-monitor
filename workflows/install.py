#!/usr/bin/env python3
"""Link the agent-board workflows into a live OpenCode configuration.

Usage:
    install.py [--harness opencode] [--target DIR] [--dry-run]
    install.py [--target DIR] --check
    install.py [--target DIR] --uninstall

The installer is stdlib-only. It manages per-file symlinks for
``commands/*.md`` and ``agents/*.md`` plus one directory symlink for
``skills/feature-brief`` and one file symlink for the ``wf`` CLI. It never
writes ``opencode.jsonc`` or any other unmanaged file.
"""

from __future__ import annotations

import argparse
import datetime
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / "workflows"
DEFAULT_TARGET = "~/.config/opencode"
BACKUP_PREFIX = ".agent-board-backup-"
SKILL_REL = Path("skills") / "feature-brief"


def managed_entries() -> list[tuple[Path, Path]]:
    """Return ``(source, target-relative-path)`` pairs computed from the tree."""
    entries: list[tuple[Path, Path]] = []
    for src in sorted((WORKFLOWS / "commands").glob("*.md")):
        entries.append((src, Path("commands") / src.name))
    for src in sorted((WORKFLOWS / "agents").glob("*.md")):
        entries.append((src, Path("agents") / src.name))
    skill = WORKFLOWS / SKILL_REL
    if skill.is_dir():
        entries.append((skill, SKILL_REL))
    wf = WORKFLOWS / "wf.py"
    if wf.is_file():
        entries.append((wf, Path("wf")))
    return entries


def _timestamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _next_backup_dir(target: Path) -> Path:
    base = target / f"{BACKUP_PREFIX}{_timestamp()}"
    candidate = base
    suffix = 1
    while candidate.exists():
        candidate = base.with_name(f"{base.name}-{suffix}")
        suffix += 1
    return candidate


def _resolve(path: Path) -> Path | None:
    """Resolve ``path``, returning ``None`` for dangling paths and symlink loops."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def _inside_workflows(path: Path) -> bool:
    """True when the already-resolved ``path`` lives under ``WORKFLOWS``."""
    try:
        path.relative_to(WORKFLOWS)
    except ValueError:
        return False
    return True


def _is_managed_link(dest: Path) -> bool:
    """True only for a symlink whose resolved target lives under ``workflows/``."""
    if not dest.is_symlink():
        return False
    resolved = _resolve(dest)
    return resolved is not None and _inside_workflows(resolved)


def install(target: Path, dry_run: bool) -> int:
    backup_dir: Path | None = None
    for src, rel in managed_entries():
        dest = target / rel
        src_resolved = _resolve(src)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {rel}")
                continue
        else:
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(
                    f"FAIL {rel}: target resolves inside workflows/ ({resolved})",
                    file=sys.stderr,
                )
                return 1
        exists = dest.is_symlink() or dest.exists()
        if exists and dry_run:
            print(f"BACKUP {rel} -> {target / BACKUP_PREFIX}<timestamp>/{rel}")
        if exists and not dry_run:
            if backup_dir is None:
                backup_dir = _next_backup_dir(target)
            backup_path = backup_dir / rel
            try:
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest), str(backup_path))
            except OSError as exc:
                print(f"FAIL {rel}: {exc}", file=sys.stderr)
                return 1
            print(f"BACKUP {rel} -> {backup_path}")
        if dry_run:
            print(f"LINK {rel} -> {src}")
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(src)
        except OSError as exc:
            print(f"FAIL {rel}: {exc}", file=sys.stderr)
            return 1
        print(f"LINK {rel} -> {src}")
    return 0


def check(target: Path) -> int:
    ok = 0
    issues = 0
    for src, rel in managed_entries():
        dest = target / rel
        src_resolved = _resolve(src)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {rel}")
                ok += 1
            else:
                print(f"WRONG-TARGET {rel} -> {resolved}")
                issues += 1
        elif dest.exists():
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(f"REPO-INTERNAL {rel} -> {resolved}")
            else:
                print(f"UNMANAGED {rel}")
            issues += 1
        else:
            print(f"MISSING {rel}")
            issues += 1
    if issues:
        print(f"CHECK: FAIL ({issues} issues)")
        return 1
    print(f"CHECK: OK ({ok} links)")
    return 0


def uninstall(target: Path) -> int:
    for _src, rel in managed_entries():
        dest = target / rel
        if not _is_managed_link(dest):
            print(f"SKIP {rel}")
            continue
        try:
            dest.unlink()
        except OSError as exc:
            print(f"FAIL {rel}: {exc}", file=sys.stderr)
            return 1
        print(f"UNLINK {rel}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Link agent-board workflows into an OpenCode configuration."
    )
    ap.add_argument(
        "--harness",
        default="opencode",
        choices=("opencode",),
        help="Harness to install for (default: opencode).",
    )
    ap.add_argument(
        "--target",
        default=DEFAULT_TARGET,
        help="OpenCode config directory (default: ~/.config/opencode).",
    )
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Verify links without writing.")
    modes.add_argument(
        "--uninstall", action="store_true", help="Remove links that point into this repo."
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="Print planned install actions without writing."
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.dry_run and (args.check or args.uninstall):
        ap.error("--dry-run can only accompany install")
    target = Path(args.target).expanduser()
    if args.check:
        return check(target)
    if args.uninstall:
        return uninstall(target)
    return install(target, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
