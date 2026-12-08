#!/usr/bin/env python3
"""Deterministic Phase 4 close-out: frontmatter, brief archiving, board pointers.

Usage:
    closeout --batch <batch> [--dry-run]

The module is stdlib-only and importable without ``wf`` (only ``main`` imports
``wf.get_profile`` lazily). ``run_closeout(profile, batch, dry_run)`` is the
single entry point used by ``wf closeout``.

It never writes issue-note prose, never deletes a file, never overwrites an
existing archive entry, and never mutates ``status.json`` directly (only the
``board`` CLI does).
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SUPPORTED_ADAPTERS = ("obsidian-frontmatter", "register-sync", "in-repo", "none")
MANUAL_ADAPTERS = ("in-repo", "none")
FRONTMATTER_KEYS = ("state", "branch", "fix_commit", "updated")
ITEM_RE = re.compile(r"\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b")
AUD_RE = re.compile(r"^AUD(?:-|$)")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
WIKILINK_RE = re.compile(r"\[\[[^\]\n]+\]\]")
BATCH_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FROZEN_SEGMENTS = ("_archive", "archive")


class CloseoutError(Exception):
    """A controlled failure with an exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def die(message: str, code: int = 2) -> None:
    raise CloseoutError(message, code)


# ---------------------------------------------------------------------------
# Batch status and item/lane selection
# ---------------------------------------------------------------------------


def read_status(board_root: Path, batch: str) -> dict:
    if not BATCH_RE.fullmatch(batch or "") or batch in (".", ".."):
        die(f"invalid batch id {batch!r}")
    path = board_root / batch / "status.json"
    if not path.is_file():
        die(f"no batch status at {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        die(f"cannot read {path}: {exc}")
    except ValueError as exc:
        die(f"{path} is not valid JSON: {exc}")
    if not isinstance(doc, dict):
        die(f"{path} must be a JSON object")
    lanes = doc.get("lanes")
    if not isinstance(lanes, list) or not all(isinstance(lane, dict) for lane in lanes):
        die(f"{path} has no valid lanes list")
    if doc.get("kind") != "team":
        die(f"batch {batch} is not a team batch (kind={doc.get('kind')!r})")
    for lane in lanes:
        if not isinstance(lane.get("id"), str) or not lane["id"].strip():
            die(f"{path} has a lane without an id")
        if not isinstance(lane.get("items", ""), str):
            die(f"{path}: lane {lane['id']} items must be a string")
    return doc


def extract_items(text: str) -> list[str]:
    """Mirror ``agent_monitor.state.extract_item_ids`` (``BUG-1,2`` -> both ids)."""
    found: set[str] = set()
    for match in ITEM_RE.finditer(text or ""):
        prefix = match.group(1).upper()
        found.add(f"{prefix}-{match.group(2)}")
        for extra in re.findall(r"\d+", match.group(3) or ""):
            found.add(f"{prefix}-{extra}")
    return sorted(found)


def owning_lanes(lanes: list[dict], item: str) -> list[dict]:
    return [lane for lane in lanes if item in extract_items(lane.get("items", ""))]


def aud_lanes(lanes: list[dict]) -> list[dict]:
    return [lane for lane in lanes if AUD_RE.match(lane.get("id", ""))]


def lane_pairs(lanes: list[dict]) -> str:
    return ",".join(f"{lane['id']}={lane.get('state', '')}" for lane in lanes)


def summary_path(board_root: Path, batch: str, lane_id: str) -> Path:
    return board_root / batch / "closeout" / f"{lane_id}.md"


# ---------------------------------------------------------------------------
# Issue-note lookup and frontmatter editing
# ---------------------------------------------------------------------------


def _abs(raw: str, base: Path) -> Path:
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def note_roots(profile: dict) -> list[Path]:
    issues = profile["issues"]
    root = Path(issues["root"])
    if issues.get("layout") == "flat":
        return [root]
    repos = issues.get("repo_dirs") or []
    if repos:
        return [root / name for name in repos]
    if not root.is_dir():
        return []
    return [
        child
        for child in sorted(root.iterdir())
        if child.is_dir()
        and not child.name.startswith((".", "_"))
        and ((child / "bugs").is_dir() or (child / "ideas").is_dir())
    ]


def split_frontmatter(text: str) -> tuple[list[str], list[str], list[str]] | None:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].rstrip("\r\n") == "---":
            return lines[:1], lines[1:index], lines[index:]
    return None


def frontmatter_values(text: str) -> dict[str, str]:
    parts = split_frontmatter(text)
    if parts is None:
        return {}
    values: dict[str, str] = {}
    for line in parts[1]:
        raw = line.rstrip("\r\n")
        key, sep, value = raw.partition(":")
        if not sep or not key.strip() or raw[:1].isspace():
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values.setdefault(key, value)
    return values


def find_notes(profile: dict, item: str) -> list[Path]:
    matches: set[Path] = set()
    for base in note_roots(profile):
        for sub in ("bugs", "ideas"):
            folder = base / sub
            if not folder.is_dir():
                continue
            matches.update(folder.glob(f"{item} — *.md"))
            for path in sorted(folder.glob("*.md")):
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                if frontmatter_values(text).get("id", "").upper() == item.upper():
                    matches.add(path)
    return sorted(matches)


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def frozen_reason(profile: dict, path: Path) -> str | None:
    workspace = Path(profile["workspace"])
    archive = Path(profile["briefs"]["archive_dir"])
    if _under(path, archive):
        return f"under briefs.archive_dir {archive}"
    for raw in profile["issues"].get("legacy_archives") or []:
        if _under(path, _abs(raw, workspace)):
            return f"under legacy archive {raw}"
    issues_root = Path(profile["issues"]["root"])
    if _under(path, issues_root):
        relative = path.resolve().relative_to(issues_root.resolve())
        for part in relative.parts[:-1]:
            if part in FROZEN_SEGMENTS:
                return f"under frozen {part!r} segment"
    return None


def apply_frontmatter(text: str, updates: dict[str, str]) -> tuple[str, list[str]]:
    """Patch only the leading ``---`` block; return (text, changed keys)."""
    parts = split_frontmatter(text)
    if parts is None:
        die("note has no leading frontmatter block", 1)
    head, block, tail = parts
    eol = "\r\n" if head[0].endswith("\r\n") else "\n"
    indices: dict[str, int] = {}
    for index, line in enumerate(block):
        key, sep, _value = line.rstrip("\r\n").partition(":")
        if sep and key.strip() and not line[:1].isspace():
            indices.setdefault(key.strip(), index)
    new_block = list(block)
    changed: list[str] = []
    for key, value in updates.items():
        if key in indices:
            index = indices[key]
            raw = new_block[index]
            body = raw.rstrip("\r\n")
            line_eol = raw[len(body):] or eol
            _prefix, _sep, old = body.partition(":")
            old = old.strip()
            quote = old[0] if len(old) >= 2 and old[0] == old[-1] and old[0] in "'\"" else ""
            rendered = f"{quote}{value}{quote}" if quote else value
            line = f"{key}: {rendered}{line_eol}"
            if line != raw:
                new_block[index] = line
                changed.append(key)
        else:
            new_block.append(f"{key}: {value}{eol}")
            changed.append(key)
    return "".join(head + new_block + tail), changed


# ---------------------------------------------------------------------------
# Branch / fix-commit derivation
# ---------------------------------------------------------------------------


def lane_branch(batch: str, lane: dict) -> str:
    return lane.get("branch") or f"team/{batch}/{lane['id']}"


def lane_repo(doc: dict, lane: dict) -> str:
    return lane.get("repo") or doc.get("repo") or ""


def resolve_repo_path(profile: dict, name: str) -> Path | None:
    if not name:
        return None
    workspace = Path(profile["workspace"])
    raw = profile["repos"].get(name)
    if isinstance(raw, dict) and isinstance(raw.get("path"), str) and raw["path"].strip():
        candidate = _abs(raw["path"], workspace)
        if candidate.is_dir():
            return candidate
    for candidate in (workspace / name, workspace):
        if candidate.is_dir() and (name == profile["project"] or name == workspace.name):
            return candidate
    candidate = workspace / name
    return candidate if candidate.is_dir() else None


def resolve_fix_commit(profile: dict, doc: dict, batch: str, lane: dict) -> tuple[str, str] | None:
    evidence = (lane.get("evidence") or "").strip()
    if SHA_RE.fullmatch(evidence):
        return evidence, lane_repo(doc, lane)
    branch = lane_branch(batch, lane)
    repo_path = resolve_repo_path(profile, lane_repo(doc, lane))
    if repo_path is not None:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--short", branch],
            capture_output=True,
            text=True,
        )
        sha = proc.stdout.strip()
        if proc.returncode == 0 and sha:
            return sha, lane_repo(doc, lane)
    return None


def combined_branch(batch: str, doc: dict, lanes: list[dict]) -> str:
    if len(lanes) == 1:
        return lane_branch(batch, lanes[0])
    pairs = sorted((lane_repo(doc, lane) or lane["id"], lane_branch(batch, lane)) for lane in lanes)
    return ",".join(f"{repo}={branch}" for repo, branch in pairs)


def combined_fix_commit(profile: dict, doc: dict, batch: str, lanes: list[dict]) -> str | None:
    resolved = [resolve_fix_commit(profile, doc, batch, lane) for lane in lanes]
    if any(item is None for item in resolved):
        return None
    entries = sorted({(repo or lane["id"], sha) for (sha, repo), lane in zip(resolved, lanes)})
    if len(lanes) == 1:
        return entries[0][1]
    return ",".join(f"{repo}@{sha}" for repo, sha in entries)


# ---------------------------------------------------------------------------
# Archiving and board pointers
# ---------------------------------------------------------------------------


def brief_source(profile: dict, lane: dict) -> Path | None:
    raw = (lane.get("brief") or "").strip()
    if not raw or raw == "direct":
        return None
    return _abs(raw, Path(profile["workspace"]))


@dataclass(frozen=True)
class ArchiveMove:
    lane_id: str
    src: Path
    dest: Path


@dataclass
class ArchivePlan:
    moves: list[ArchiveMove] = field(default_factory=list)
    pointers: dict[str, Path] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _move_file(src: Path, dest: Path) -> None:
    """Move ``src`` to ``dest``; never replace an existing ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(errno.EEXIST, "archive dest exists", str(dest))
    try:
        src.rename(dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    _copy_across(src, dest)


def _copy_across(src: Path, dest: Path) -> None:
    """Cross-device fallback: copy to a temp sibling, fsync, then ``os.replace``."""
    tmp = dest.parent / f".{dest.name}.part-{os.getpid()}"
    try:
        shutil.copy2(src, tmp)
        with tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        if dest.exists():
            raise FileExistsError(errno.EEXIST, "archive dest exists", str(dest))
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    src.unlink()


def archive_move(move: ArchiveMove) -> tuple[str, str | None]:
    """Execute one planned move; return (outcome, fully formatted ERROR line)."""
    try:
        _move_file(move.src, move.dest)
    except FileExistsError:
        try:
            same = move.dest.read_bytes() == move.src.read_bytes()
        except OSError as exc:
            return "error", f"ERROR: {move.lane_id} code=archive-error detail={exc}"
        if same:
            return "exists", None
        return (
            "error",
            f"ERROR: {move.lane_id} code=archive-collision "
            f"detail={move.dest} differs from {move.src}",
        )
    except OSError as exc:
        return "error", f"ERROR: {move.lane_id} code=archive-error detail={exc}"
    return "moved", None


def plan_archives(profile: dict, batch: str, lanes: list[dict]) -> ArchivePlan:
    """Return the archive plan for one item's owning lanes."""
    archive_dir = Path(profile["briefs"]["archive_dir"]).resolve()
    plan = ArchivePlan()
    dest_by_src: dict[Path, Path] = {}
    dest_owner: dict[Path, str] = {}
    handled: set[Path] = set()
    for lane in lanes:
        src = brief_source(profile, lane)
        if src is None:
            continue
        if src in dest_by_src:
            plan.pointers[lane["id"]] = dest_by_src[src]
            continue
        if src in handled:
            continue
        if _under(src, archive_dir):
            if src.is_file():
                plan.warnings.append(
                    f"WARN: {lane['id']} code=already-archived detail=already under {archive_dir}"
                )
                dest_by_src[src] = src
                plan.pointers[lane["id"]] = src
            else:
                plan.warnings.append(f"WARN: {lane['id']} code=brief-missing detail={src}")
                handled.add(src)
            continue
        if not src.is_file():
            plan.warnings.append(f"WARN: {lane['id']} code=brief-missing detail={src}")
            handled.add(src)
            continue
        dest = archive_dir / src.name
        owner = dest_owner.get(dest)
        if owner is not None:
            plan.errors.append(
                f"ERROR: {lane['id']} code=archive-collision "
                f"detail={dest} also planned for lane {owner}"
            )
            continue
        if dest.exists():
            if not dest.is_file():
                plan.errors.append(
                    f"ERROR: {lane['id']} code=archive-collision detail={dest} is not a file"
                )
                continue
            try:
                same = dest.read_bytes() == src.read_bytes()
            except OSError as exc:
                plan.errors.append(f"ERROR: {lane['id']} code=archive-error detail={exc}")
                continue
            if not same:
                plan.errors.append(
                    f"ERROR: {lane['id']} code=archive-collision detail={dest} differs from {src}"
                )
                continue
            plan.warnings.append(f"WARN: {lane['id']} code=archive-exists detail={dest}")
            dest_by_src[src] = dest
            dest_owner[dest] = lane["id"]
            plan.pointers[lane["id"]] = dest
            continue
        dest_by_src[src] = dest
        dest_owner[dest] = lane["id"]
        plan.moves.append(ArchiveMove(lane["id"], src, dest))
        plan.pointers[lane["id"]] = dest
    return plan


def refresh_pointer(
    profile: dict, board_root: Path, batch: str, lane: dict, dest: Path, dry_run: bool
) -> tuple[bool, str | None]:
    if (lane.get("brief") or "") == str(dest):
        return False, None
    command = [sys.executable, str(profile["board"]), "--batch", batch, "--brief", lane["id"], str(dest)]
    if dry_run:
        print(f"PLAN: board --batch {batch} --brief {lane['id']} {dest}")
        return True, None
    env = dict(os.environ)
    env["AGENT_MONITOR_DIR"] = str(board_root)
    env.pop("BOARD_DIR", None)
    proc = subprocess.run(command, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        return False, detail[0] if detail else f"exit {proc.returncode}"
    lane["brief"] = str(dest)
    return True, None


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _note_state(profile: dict, doc: dict, batch: str, lanes: list[dict], text: str) -> tuple[str, str] | None:
    """Return (new_text, state) or None when a HOLD/ERROR already reported."""
    branch = combined_branch(batch, doc, lanes)
    fix_commit = combined_fix_commit(profile, doc, batch, lanes)
    if fix_commit is None:
        return None
    updates = {
        "state": "resolved",
        "branch": branch,
        "fix_commit": fix_commit,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    current = frontmatter_values(text)
    already = current.get("state") == "resolved" and all(
        current.get(key) == value for key, value in updates.items() if key != "updated"
    )
    if already:
        return text, "already-resolved"
    new_text, _changed = apply_frontmatter(text, updates)
    return new_text, "patched"


def run_closeout(profile: dict, batch: str, dry_run: bool = False) -> int:
    try:
        return _run(profile, batch, dry_run)
    except CloseoutError as exc:
        print(f"wf: {exc}", file=sys.stderr)
        return exc.code


def _run(profile: dict, batch: str, dry_run: bool) -> int:
    board_root = Path(profile["board_root"])
    adapter = profile["closeout"]["adapter"]
    if adapter not in SUPPORTED_ADAPTERS:
        die(f"unsupported closeout adapter {adapter!r}")
    doc = read_status(board_root, batch)
    lanes: list[dict] = doc["lanes"]
    if doc.get("done") is True:
        print(f"WARN: {batch} code=batch-done detail=status.json done=true")
    forbid_wikilinks = profile["issues"].get("forbid_wikilinks") is True
    manual = adapter in MANUAL_ADAPTERS

    counts = {"resolved": 0, "held": 0, "skipped": 0, "archived": 0, "board": 0, "errors": 0}
    hard_error = False
    items = sorted({item for lane in lanes for item in extract_items(lane.get("items", ""))})

    for item in items:
        owning = owning_lanes(lanes, item)
        if not owning:
            print(f"HOLD: {item} reason=no-lane lanes=-")
            counts["held"] += 1
            continue
        if any(lane.get("state") != "e" for lane in owning):
            print(f"HOLD: {item} reason=partial-slice lanes={lane_pairs(owning)}")
            counts["held"] += 1
            continue
        audits = aud_lanes(lanes)
        if not audits:
            print(f"HOLD: {item} reason=aud-missing lanes={lane_pairs(owning)}")
            counts["held"] += 1
            continue
        if any(lane.get("state") != "d" for lane in audits):
            print(f"HOLD: {item} reason=aud-not-passed lanes={lane_pairs(owning + audits)}")
            counts["held"] += 1
            continue
        missing = [
            lane["id"]
            for lane in owning
            if not (
                summary_path(board_root, batch, lane["id"]).is_file()
                and summary_path(board_root, batch, lane["id"]).read_text(encoding="utf-8").strip()
            )
        ]
        if missing:
            print(f"HOLD: {item} reason=closeout-missing lanes={lane_pairs(owning)}")
            counts["held"] += 1
            continue

        plan = plan_archives(profile, batch, owning)
        for warning in plan.warnings:
            print(warning)
        if plan.errors:
            for error in plan.errors:
                print(error)
                counts["errors"] += 1
            hard_error = True
            continue

        note: Path | None = None
        state = "skipped"
        new_text = ""
        if manual:
            counts["skipped"] += 1
        else:
            matches = find_notes(profile, item)
            if not matches:
                print(f"HOLD: {item} reason=note-missing lanes={lane_pairs(owning)}")
                counts["held"] += 1
                hard_error = True
                continue
            if len(matches) > 1:
                print(f"HOLD: {item} reason=ambiguous-note lanes={lane_pairs(owning)}")
                counts["held"] += 1
                hard_error = True
                continue
            note = matches[0]
            reason = frozen_reason(profile, note)
            if reason:
                die(f"refusing to edit frozen note {note}: {reason}")
            text = note.read_text(encoding="utf-8")
            if split_frontmatter(text) is None:
                print(f"ERROR: {item} code=note-no-frontmatter detail={note}")
                counts["errors"] += 1
                hard_error = True
                continue
            if forbid_wikilinks and WIKILINK_RE.search(text):
                print(f"HOLD: {item} reason=wikilinks lanes={lane_pairs(owning)}")
                counts["held"] += 1
                hard_error = True
                continue
            planned = _note_state(profile, doc, batch, owning, text)
            if planned is None:
                print(f"HOLD: {item} reason=no-fix-commit lanes={lane_pairs(owning)}")
                counts["held"] += 1
                continue
            new_text, state = planned
            counts["resolved"] += 1
            if dry_run:
                keys = ",".join(FRONTMATTER_KEYS)
                print(f"PLAN: note={note} keys={keys}")

        pairs = ",".join(f"{move.src}:{move.dest}" for move in plan.moves) or "-"
        note_field = str(note) if note is not None else "-"
        print(f"RESOLVE: {item} lanes={lane_pairs(owning)} note={note_field} state={state} briefs={pairs}")
        if note is not None:
            print(f"PROSE-TODO: {item} note={note}")

        archive_dir = Path(profile["briefs"]["archive_dir"]).resolve()
        if dry_run and plan.moves:
            print(f"PLAN: mkdir {archive_dir}")
        for move in plan.moves:
            if dry_run:
                print(f"PLAN: move {move.src} -> {move.dest}")
                counts["archived"] += 1
                continue
            outcome, detail = archive_move(move)
            if outcome == "moved":
                counts["archived"] += 1
            elif outcome == "exists":
                print(f"WARN: {move.lane_id} code=archive-exists detail={move.dest}")
            else:
                print(detail)
                plan.pointers.pop(move.lane_id, None)
                counts["errors"] += 1
                hard_error = True
        if note is not None and state == "patched" and not dry_run:
            note.write_text(new_text, encoding="utf-8")

        for lane_id, dest in plan.pointers.items():
            lane = next((candidate for candidate in owning if candidate["id"] == lane_id), None)
            if lane is None:
                continue
            if not dry_run and not dest.is_file():
                continue
            refreshed, error = refresh_pointer(profile, board_root, batch, lane, dest, dry_run)
            if refreshed:
                counts["board"] += 1
            if error:
                print(f"ERROR: {lane['id']} code=board detail={error}")
                counts["errors"] += 1
                hard_error = True

    print(
        "SUMMARY: resolved={resolved} held={held} skipped={skipped} "
        "archived={archived} board={board} errors={errors}".format(**counts)
    )
    return 1 if hard_error else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="closeout", description="Deterministic Phase 4 close-out.")
    parser.add_argument("--batch", required=True, help="Batch id under the board root.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and mutate nothing.")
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
    return run_closeout(profile, args.batch, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
