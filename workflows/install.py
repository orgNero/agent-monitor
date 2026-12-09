#!/usr/bin/env python3
"""Render and install agent-monitor workflows for a target harness (stdlib only).

Usage:
    install.py [--harness opencode|antigravity] [--target DIR] [--bin-dir DIR|--no-bin] [--tier-model TIER=MODEL ...] [--dry-run]
    install.py [--harness opencode|antigravity] [--target DIR] [--bin-dir DIR|--no-bin] [--tier-model TIER=MODEL ...] --check
    install.py [--harness opencode|antigravity] [--target DIR] [--bin-dir DIR|--no-bin] --uninstall

Besides the per-harness target it links the two harness-neutral helper CLIs
(``register-locate`` and ``brief-check``) into ``~/.local/bin`` (``--bin-dir``)
so prompts and skill docs can call them from any directory.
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
BACKUP_PREFIX = ".agent-monitor-backup-"
VALID_TIERS = ("fast", "default")
DEFAULT_BIN_DIR = Path("~/.local/bin")
# Harness-neutral helper CLIs, linked by name into a PATH directory so prompts and
# skill docs never have to resolve a per-harness skill path.
PATH_CLIS = (
    ("register-locate", Path("skills/feature-brief/scripts/register_locate.py")),
    ("brief-check", Path("skills/feature-brief/scripts/brief_check.py")),
)

if str(WORKFLOWS) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS))

from adapters.antigravity import PLUGIN_MANIFEST  # noqa: E402

from adapters import (  # noqa: E402
    GENERATED_MARKER,
    RenderedFile,
    SymlinkEntry,
    available_harnesses,
    display_target,
    get_adapter,
)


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


def _cli_links(bin_dir: Path | None) -> list[SymlinkEntry]:
    """Return the PATH links for the helper CLIs (``rel`` only labels/backups them)."""
    if bin_dir is None:
        return []
    links: list[SymlinkEntry] = []
    for name, rel in PATH_CLIS:
        source = WORKFLOWS / rel
        if source.is_file():
            links.append(
                SymlinkEntry(rel=Path("bin") / name, source=source, dest=bin_dir / name)
            )
    return links


def _entry_dest(entry: SymlinkEntry, target: Path) -> Path:
    """Resolve a link destination: an explicit ``dest`` wins over ``target / rel``."""
    return entry.dest if entry.dest is not None else target / entry.rel


def install(
    target: Path,
    dry_run: bool,
    harness: str = "opencode",
    tier_models: dict[str, str] | None = None,
    bin_dir: Path | None = None,
) -> int:
    """Install into ``target``; ``bin_dir=None`` skips the PATH-cli links."""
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

    for entry in symlinks + _cli_links(bin_dir):
        dest = _entry_dest(entry, target)
        label = display_target(dest)
        src_resolved = _resolve(entry.source)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {label}")
                continue
        else:
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(
                    f"FAIL {label}: target resolves inside workflows/ ({resolved})",
                    file=sys.stderr,
                )
                return 1
        exists = dest.is_symlink() or dest.exists()
        if exists:
            backup_dir, ok = _backup_existing(dest, entry.rel, target, backup_dir, dry_run)
            if not ok:
                return 1
        if dry_run:
            print(f"LINK {label} -> {entry.source}")
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(entry.source)
        except OSError as exc:
            print(f"FAIL {label}: {exc}", file=sys.stderr)
            return 1
        print(f"LINK {label} -> {entry.source}")

    return 0


def check(
    target: Path,
    harness: str = "opencode",
    tier_models: dict[str, str] | None = None,
    bin_dir: Path | None = None,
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

    for entry in symlinks + _cli_links(bin_dir):
        dest = _entry_dest(entry, target)
        label = display_target(dest)
        src_resolved = _resolve(entry.source)
        if dest.is_symlink():
            resolved = _resolve(dest)
            if resolved is not None and resolved == src_resolved:
                print(f"OK {label}")
                ok += 1
            else:
                print(f"WRONG-TARGET {label} -> {resolved}")
                issues += 1
        elif dest.exists():
            resolved = _resolve(dest)
            if resolved is not None and _inside_workflows(resolved):
                print(f"REPO-INTERNAL {label} -> {resolved}")
            else:
                print(f"UNMANAGED {label}")
            issues += 1
        else:
            print(f"MISSING {label}")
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
    bin_dir: Path | None = None,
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

    for entry in symlinks + _cli_links(bin_dir):
        dest = _entry_dest(entry, target)
        label = display_target(dest)
        if not _is_managed_link(dest):
            print(f"SKIP {label}")
            continue
        try:
            dest.unlink()
        except OSError as exc:
            print(f"FAIL {label}: {exc}", file=sys.stderr)
            return 1
        print(f"UNLINK {label}")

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
        description="Render and install agent-monitor workflows for a target harness."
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
    bins = ap.add_mutually_exclusive_group()
    bins.add_argument(
        "--bin-dir",
        default=str(DEFAULT_BIN_DIR),
        metavar="DIR",
        help=(
            "PATH directory for the harness-neutral helper CLIs (default: ~/.local/bin); "
            "relative paths resolve against the invocation cwd."
        ),
    )
    bins.add_argument(
        "--no-bin",
        action="store_true",
        help="Do not link the helper CLIs into a PATH directory.",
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
    bin_dir = None if args.no_bin else Path(args.bin_dir).expanduser().resolve()
    if args.check:
        return check(target, harness=args.harness, tier_models=tier_models, bin_dir=bin_dir)
    if args.uninstall:
        return uninstall(target, harness=args.harness, tier_models=tier_models, bin_dir=bin_dir)
    return install(
        target,
        args.dry_run,
        harness=args.harness,
        tier_models=tier_models,
        bin_dir=bin_dir,
    )


if __name__ == "__main__":
    sys.exit(main())
