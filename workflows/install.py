#!/usr/bin/env python3
"""Render and install agent-board workflows for a target harness (stdlib only).

Usage:
    install.py [--harness opencode|antigravity] [--target DIR] [--tier-model TIER=MODEL ...] [--dry-run]
    install.py [--harness opencode|antigravity] [--target DIR] [--tier-model TIER=MODEL ...] --check
    install.py [--harness opencode|antigravity] [--target DIR] --uninstall
"""

from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / "workflows"
BACKUP_PREFIX = ".agent-board-backup-"
VALID_TIERS = ("fast", "default")

if str(WORKFLOWS) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS))

from adapters import GENERATED_MARKER, RenderedFile, SymlinkEntry, available_harnesses, get_adapter  # noqa: E402
from adapters.antigravity import PLUGIN_MANIFEST  # noqa: E402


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


def _is_managed_rendered(dest: Path, item: RenderedFile, *, exact_manifest: bool = False) -> bool:
    """True when ``dest`` is a regular file carrying our stamp or plugin manifest."""
    if dest.is_symlink() or not dest.is_file():
        return False
    try:
        text = dest.read_text(encoding="utf-8")
    except OSError:
        return False
    if item.is_markdown:
        return GENERATED_MARKER in text
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if exact_manifest:
        return data == PLUGIN_MANIFEST
    return (
        isinstance(data, dict)
        and data.get("name") == PLUGIN_MANIFEST["name"]
        and set(PLUGIN_MANIFEST.keys()).issubset(data.keys())
    )


def _backup_existing(
    dest: Path,
    rel: Path,
    target: Path,
    backup_dir: Path | None,
    dry_run: bool,
) -> tuple[Path | None, bool]:
    if dry_run:
        print(f"BACKUP {rel} -> {target / BACKUP_PREFIX}<timestamp>/{rel}")
        return backup_dir, True
    if backup_dir is None:
        backup_dir = _next_backup_dir(target)
    backup_path = backup_dir / rel
    try:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(backup_path))
    except OSError as exc:
        print(f"FAIL {rel}: {exc}", file=sys.stderr)
        return backup_dir, False
    print(f"BACKUP {rel} -> {backup_path}")
    return backup_dir, True


def _plan(
    harness: str,
    target: Path,
    tier_models: dict[str, str] | None = None,
) -> tuple[list[RenderedFile], list[SymlinkEntry]]:
    adapter = get_adapter(harness)
    return adapter.render(WORKFLOWS, target, tier_models or {})


def install(
    target: Path,
    dry_run: bool,
    harness: str = "opencode",
    tier_models: dict[str, str] | None = None,
) -> int:
    rendered, symlinks = _plan(harness, target, tier_models)
    backup_dir: Path | None = None

    for item in rendered:
        dest = target / item.rel
        if not dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(
                    f"FAIL {item.rel}: target resolves inside workflows/ ({resolved})",
                    file=sys.stderr,
                )
                return 1
        if dest.is_file() and not dest.is_symlink():
            try:
                existing = dest.read_text(encoding="utf-8")
            except OSError as exc:
                print(f"FAIL {item.rel}: {exc}", file=sys.stderr)
                return 1
            if existing == item.content:
                print(f"OK {item.rel}")
                continue
            if _is_managed_rendered(dest, item):
                if dry_run:
                    print(f"UPDATE {item.rel}")
                    continue
                try:
                    dest.write_text(item.content, encoding="utf-8")
                except OSError as exc:
                    print(f"FAIL {item.rel}: {exc}", file=sys.stderr)
                    return 1
                print(f"UPDATE {item.rel}")
                continue

        exists = dest.is_symlink() or dest.exists()
        if exists:
            backup_dir, ok = _backup_existing(dest, item.rel, target, backup_dir, dry_run)
            if not ok:
                return 1
        if dry_run:
            print(f"WRITE {item.rel}")
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(item.content, encoding="utf-8")
        except OSError as exc:
            print(f"FAIL {item.rel}: {exc}", file=sys.stderr)
            return 1
        print(f"WRITE {item.rel}")

    for entry in symlinks:
        dest = target / entry.rel
        src_resolved = _resolve(entry.source)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {entry.rel}")
                continue
        else:
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(
                    f"FAIL {entry.rel}: target resolves inside workflows/ ({resolved})",
                    file=sys.stderr,
                )
                return 1
        exists = dest.is_symlink() or dest.exists()
        if exists:
            backup_dir, ok = _backup_existing(dest, entry.rel, target, backup_dir, dry_run)
            if not ok:
                return 1
        if dry_run:
            print(f"LINK {entry.rel} -> {entry.source}")
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(entry.source)
        except OSError as exc:
            print(f"FAIL {entry.rel}: {exc}", file=sys.stderr)
            return 1
        print(f"LINK {entry.rel} -> {entry.source}")

    return 0


def check(
    target: Path,
    harness: str = "opencode",
    tier_models: dict[str, str] | None = None,
) -> int:
    rendered, symlinks = _plan(harness, target, tier_models)
    ok = 0
    issues = 0

    for item in rendered:
        dest = target / item.rel
        if not dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(f"REPO-INTERNAL {item.rel} -> {resolved}")
                issues += 1
                continue
        if dest.is_file() and not dest.is_symlink():
            try:
                existing = dest.read_text(encoding="utf-8")
            except OSError:
                existing = ""
            if existing == item.content:
                print(f"OK {item.rel}")
                ok += 1
            elif _is_managed_rendered(dest, item):
                print(f"DRIFT {item.rel}")
                issues += 1
            else:
                print(f"UNMANAGED {item.rel}")
                issues += 1
        elif dest.is_symlink() or dest.exists():
            print(f"UNMANAGED {item.rel}")
            issues += 1
        else:
            print(f"MISSING {item.rel}")
            issues += 1

    for entry in symlinks:
        dest = target / entry.rel
        src_resolved = _resolve(entry.source)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {entry.rel}")
                ok += 1
            else:
                print(f"WRONG-TARGET {entry.rel} -> {resolved}")
                issues += 1
        elif dest.exists():
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(f"REPO-INTERNAL {entry.rel} -> {resolved}")
            else:
                print(f"UNMANAGED {entry.rel}")
            issues += 1
        else:
            print(f"MISSING {entry.rel}")
            issues += 1

    if issues:
        print(f"CHECK: FAIL ({issues} issues)")
        return 1
    print(f"CHECK: OK ({ok} items)")
    return 0


def uninstall(
    target: Path,
    harness: str = "opencode",
    tier_models: dict[str, str] | None = None,
) -> int:
    rendered, symlinks = _plan(harness, target, tier_models)

    for item in rendered:
        dest = target / item.rel
        if not _is_managed_rendered(dest, item, exact_manifest=True):
            print(f"SKIP {item.rel}")
            continue
        try:
            dest.unlink()
        except OSError as exc:
            print(f"FAIL {item.rel}: {exc}", file=sys.stderr)
            return 1
        print(f"REMOVE {item.rel}")

    for entry in symlinks:
        dest = target / entry.rel
        if not _is_managed_link(dest):
            print(f"SKIP {entry.rel}")
            continue
        try:
            dest.unlink()
        except OSError as exc:
            print(f"FAIL {entry.rel}: {exc}", file=sys.stderr)
            return 1
        print(f"UNLINK {entry.rel}")

    return 0


def _parse_tier_models(raw_items: list[str], ap: argparse.ArgumentParser) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in raw_items:
        if "=" not in raw:
            ap.error(f"Invalid --tier-model {raw!r}; expected TIER=MODEL")
        tier, model = raw.split("=", 1)
        if tier not in VALID_TIERS:
            ap.error(f"Invalid tier {tier!r} in --tier-model; expected one of {VALID_TIERS}")
        if not model.strip():
            ap.error(f"Empty model in --tier-model {raw!r}")
        parsed[tier] = model
    return parsed


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Render and install agent-board workflows for a target harness."
    )
    ap.add_argument(
        "--harness",
        default="opencode",
        choices=available_harnesses(),
        help="Harness to install for (default: opencode).",
    )
    ap.add_argument(
        "--target",
        default=None,
        help="Target config/plugin directory (defaults to the selected harness's default).",
    )
    ap.add_argument(
        "--tier-model",
        action="append",
        default=[],
        metavar="TIER=MODEL",
        help="Bind a model to a canonical tier (fast or default). Repeatable.",
    )
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Verify installation without writing.")
    modes.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove generated files and symlinks belonging to this repo.",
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
    tier_models = _parse_tier_models(args.tier_model, ap)
    adapter = get_adapter(args.harness)
    target = Path(args.target or adapter.DEFAULT_TARGET).expanduser()
    if args.check:
        return check(target, harness=args.harness, tier_models=tier_models)
    if args.uninstall:
        return uninstall(target, harness=args.harness, tier_models=tier_models)
    return install(target, args.dry_run, harness=args.harness, tier_models=tier_models)


if __name__ == "__main__":
    sys.exit(main())
