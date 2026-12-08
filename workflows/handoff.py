#!/usr/bin/env python3
"""Coordinates-only lane manifest for child prompts (``wf handoff``).

Usage:
    handoff --batch <batch> --lane <lane> [--json]

Prints the mechanical coordinates a lead/shipper would otherwise retype when
launching a child: worktree, branch, pinned SHA, brief, closeout file, gates,
test scope, baseline failures, and the slice/upstream contract. It never emits
design context, code structure, compressed briefs, acceptance criteria, or
target-file lists: the only file read beyond the profile and the batch status
is the lane brief, and only to lift a literal ``TEST SCOPE:`` value.

Every coordinate maps to exactly one key in ``COORDINATE_LABELS`` so neither
the text lines nor the ``--json`` object can grow an unlisted field. Unset
values print a placeholder (``(unset)``/``(none)``/``(none recorded)``/
``(unconfigured)``) instead of failing.

Exit codes: ``0`` success; ``2`` usage/profile/missing-or-invalid status/
unknown lane. The module performs no writes and never prints a PASS badge.

The module is stdlib-only and importable without ``wf``; only ``main`` lazily
imports ``wf.get_profile``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

BATCH_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Same shape as ``agent_monitor.state.DEFAULT_ITEM_RE``: multi-segment prefixes
# (``EX-IDEA-036``) stay whole, and ``BUG-1,2`` expands to both ids.
ITEM_RE = re.compile(r"\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b")
CHAINED_RE = re.compile(r"chained\s+(?:on|off)\s+([A-Za-z0-9-]+)@([0-9a-f]{7,40})")
TEST_SCOPE_RE = re.compile(r"(?m)^\s*TEST SCOPE:\s*(targeted|full)\b")
BASELINE_RE = re.compile(r"baseline|pre-existing|known fail", re.IGNORECASE)
UPSTREAM_RE = re.compile(r"UPSTREAM:\s*(.*)")
SLICE_RE = re.compile(r"SLICE:\s*(.*)")
RUN_RE = re.compile(r"^\s*(?:-\s*)?run:\s*(.+?)\s*$")
TEST_GATE_RE = re.compile(r"unittest|pytest|node --test|npm (?:run )?test|go test|cargo test")
LINT_GATE_RE = re.compile(r"ruff|flake8|eslint|shellcheck|--lint|\blint\b")

SCALAR_UNSET = "(unset)"
SCALAR_NONE = "(none)"
BASELINE_NONE = "(none recorded)"
GATE_UNSET = "(unconfigured)"
NONE_KEYS = frozenset({"chained_on", "upstream", "slice"})
LIST_KEYS = frozenset({"lint_gates", "test_gates", "test_gate_targeted", "baseline_failures"})

# Frozen coordinate allowlist: insertion order is the text output order and the
# key set of the ``--json`` object. Nothing outside this mapping can be emitted.
COORDINATE_LABELS = {
    "batch": "BATCH",
    "lane": "LANE",
    "items": "ITEMS",
    "item": "ITEM",
    "repo": "REPO",
    "repo_path": "REPO-PATH",
    "worktree": "WORKTREE",
    "branch": "BRANCH",
    "base_sha": "BASE-SHA",
    "chained_on": "CHAINED-ON",
    "brief": "BRIEF",
    "closeout_file": "CLOSEOUT-FILE",
    "closeout_adapter": "CLOSEOUT-ADAPTER",
    "lint_gates": "LINT-GATE",
    "test_gates": "TEST-GATE",
    "test_gate_targeted": "TEST-GATE-TARGETED",
    "test_scope": "TEST-SCOPE",
    "baseline_failures": "BASELINE",
    "upstream": "UPSTREAM",
    "slice": "SLICE",
}
COORDINATE_KEYS = tuple(COORDINATE_LABELS)
LIST_PLACEHOLDERS = {
    "lint_gates": GATE_UNSET,
    "test_gates": GATE_UNSET,
    "test_gate_targeted": GATE_UNSET,
    "baseline_failures": BASELINE_NONE,
}


class HandoffError(Exception):
    """A controlled failure with an exit code (rendered as ``wf: <msg>``)."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Batch status and lane selection
# ---------------------------------------------------------------------------


def read_status(profile: dict, batch: str) -> dict:
    """Load ``<board_root>/<batch>/status.json`` without the closeout kind check."""
    if not isinstance(batch, str) or not BATCH_RE.fullmatch(batch) or batch in (".", ".."):
        raise HandoffError(f"invalid batch id {batch!r}")
    path = Path(profile["board_root"]) / batch / "status.json"
    if not path.is_file():
        raise HandoffError(f"no batch status at {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise HandoffError(f"cannot read {path}: {exc}") from None
    except ValueError as exc:
        raise HandoffError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise HandoffError(f"{path} must be a JSON object")
    lanes = doc.get("lanes")
    if not isinstance(lanes, list) or not all(isinstance(lane, dict) for lane in lanes):
        raise HandoffError(f"{path} has no valid lanes list")
    for lane in lanes:
        if not isinstance(lane.get("id"), str) or not lane["id"].strip():
            raise HandoffError(f"{path} has a lane without an id")
        if not isinstance(lane.get("items", ""), str):
            raise HandoffError(f"{path}: lane {lane['id']} items must be a string")
    return doc


def select_lane(doc: dict, batch: str, lane_id: str) -> dict:
    for lane in doc["lanes"]:
        if lane["id"] == lane_id:
            return lane
    available = ", ".join(sorted(lane["id"] for lane in doc["lanes"])) or "(none)"
    raise HandoffError(f"unknown lane {lane_id!r} in batch {batch}; lanes: {available}")


# ---------------------------------------------------------------------------
# Derivation helpers
# ---------------------------------------------------------------------------


def _abs(raw: str, base: Path) -> Path:
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def item_ids(text: str) -> list[str]:
    """Item ids in a lane's free-form ``items`` field (``BUG-1,2`` -> both)."""
    found: set[str] = set()
    for match in ITEM_RE.finditer(text or ""):
        prefix = match.group(1)
        found.add(f"{prefix}-{match.group(2)}")
        for extra in re.findall(r"\d+", match.group(3) or ""):
            found.add(f"{prefix}-{extra}")
    return sorted(found)


def first_item(text: str) -> str | None:
    """First item id in ``text``, keeping every prefix segment (``EX-IDEA-036``)."""
    match = ITEM_RE.search(text or "")
    if not match:
        return None
    return f"{match.group(1)}-{match.group(2)}"


def derive_repo(profile: dict, doc: dict, lane: dict) -> str | None:
    for value in (lane.get("repo"), doc.get("repo")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    repos = doc.get("repos")
    if isinstance(repos, dict) and len(repos) == 1:
        only = next(iter(repos))
        if isinstance(only, str) and only.strip():
            return only
    project = profile.get("project")
    if isinstance(project, str) and project.strip():
        return project
    return None


def derive_repo_path(profile: dict, repo: str | None) -> Path | None:
    """Mirror ``wf.resolve_repo`` without dying on an unresolved name."""
    if not repo:
        return None
    workspace = Path(profile["workspace"])
    repos = profile.get("repos")
    raw = repos.get(repo) if isinstance(repos, dict) else None
    if isinstance(raw, dict):
        rel = raw.get("path")
        if isinstance(rel, str) and rel.strip():
            candidate = _abs(rel, workspace)
            if candidate.is_dir():
                return candidate
    candidate = workspace / repo
    if candidate.is_dir():
        return candidate
    if repo == profile.get("project") or repo == workspace.name:
        return workspace
    return None


def derive_worktree(
    profile: dict, batch: str, repo: str | None, lane: dict, ids: list[str]
) -> str | None:
    recorded = lane.get("worktree")
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip()
    root = profile.get("worktrees_root")
    if root is not None and repo and len(ids) == 1:
        return str(Path(root) / batch / repo / ids[0])
    return None


def derive_branch(batch: str, lane: dict, ids: list[str]) -> str | None:
    recorded = lane.get("branch")
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip()
    if len(ids) == 1:
        return f"team/{batch}/{ids[0]}"
    return None


def _sha_after_at(value) -> str | None:
    if isinstance(value, str) and "@" in value:
        tail = value.rsplit("@", 1)[1].strip()
        return tail or None
    return None


def derive_base(doc: dict, repo: str | None, lane: dict) -> tuple[str | None, str | None]:
    """Return ``(base_sha, chained_on)`` from the lane note, then the profile base."""
    note = lane.get("note")
    match = CHAINED_RE.search(note) if isinstance(note, str) else None
    if match:
        return match.group(2), f"{match.group(1)}@{match.group(2)}"
    repos = doc.get("repos")
    value = repos.get(repo) if isinstance(repos, dict) and repo else None
    base = _sha_after_at(value) or _sha_after_at(doc.get("base"))
    return base, None


def derive_brief(profile: dict, lane: dict) -> str | None:
    raw = lane.get("brief")
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    if value.lower() == "direct":
        return "direct"
    briefs = profile.get("briefs")
    base = briefs.get("dir") if isinstance(briefs, dict) else None
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        if not isinstance(base, str) or not base.strip():
            return value
        path = Path(base) / path
    return str(path.resolve())


def derive_test_scope(brief: str | None) -> str:
    """Lift only a literal ``TEST SCOPE:`` line; default ``targeted``."""
    if brief and brief != "direct":
        try:
            text = Path(brief).read_text(encoding="utf-8")
        except OSError:
            return "targeted"
        match = TEST_SCOPE_RE.search(text)
        if match:
            return match.group(1)
    return "targeted"


def baseline_failures(doc: dict) -> list[str] | None:
    notes = doc.get("notes")
    if not isinstance(notes, list):
        return None
    found: list[str] = []
    for note in notes:
        text = note.get("text") if isinstance(note, dict) else None
        if isinstance(text, str) and text.strip() and BASELINE_RE.search(text):
            found.append(text.strip())
    return found or None


def _note_token(note, pattern: re.Pattern) -> str | None:
    match = pattern.search(note) if isinstance(note, str) else None
    if not match:
        return None
    value = match.group(1).strip()
    return value or None


# ---------------------------------------------------------------------------
# Gates (profile first, CI workflow scan as the fallback)
# ---------------------------------------------------------------------------


def _gate_value(entry, key: str) -> str | None:
    if not isinstance(entry, dict):
        return None
    value = entry.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def ci_gates(repo_path: Path | None) -> tuple[list[str], list[str]]:
    """Single-line ``run:`` scalars from ``.github/workflows``, split test/lint."""
    tests: list[str] = []
    lints: list[str] = []
    if repo_path is None:
        return tests, lints
    workflows = repo_path / ".github" / "workflows"
    if not workflows.is_dir():
        return tests, lints
    seen: set[str] = set()
    for path in sorted(list(workflows.glob("*.yml")) + list(workflows.glob("*.yaml"))):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            match = RUN_RE.match(line)
            if not match:
                continue
            command = _unquote(match.group(1).strip())
            if not command or command[0] in "|>":
                continue
            if command in seen:
                continue
            seen.add(command)
            if TEST_GATE_RE.search(command):
                tests.append(command)
            if LINT_GATE_RE.search(command):
                lints.append(command)
    return tests, lints


def resolve_gates(
    profile: dict, repo: str | None, repo_path: Path | None
) -> dict[str, list[str] | None]:
    repos = profile.get("repos")
    entry = repos.get(repo) if isinstance(repos, dict) and repo else None
    lint_cmd = _gate_value(entry, "lint_gate")
    test_cmd = _gate_value(entry, "test_gate")
    targeted_cmd = _gate_value(entry, "test_gate_targeted")
    fallback_tests: list[str] = []
    fallback_lints: list[str] = []
    if not lint_cmd or not test_cmd:
        fallback_tests, fallback_lints = ci_gates(repo_path)
    return {
        "lint_gates": [lint_cmd] if lint_cmd else (fallback_lints or None),
        "test_gates": [test_cmd] if test_cmd else (fallback_tests or None),
        "test_gate_targeted": [targeted_cmd] if targeted_cmd else None,
    }


# ---------------------------------------------------------------------------
# Coordinates and rendering
# ---------------------------------------------------------------------------


def _closeout_adapter(profile: dict) -> str | None:
    closeout = profile.get("closeout")
    adapter = closeout.get("adapter") if isinstance(closeout, dict) else None
    return adapter if isinstance(adapter, str) and adapter.strip() else None


def build_coords(profile: dict, batch: str, doc: dict, lane: dict) -> dict:
    items = lane.get("items") or ""
    items = items.strip() if isinstance(items, str) else ""
    ids = item_ids(items)
    item = first_item(items)
    repo = derive_repo(profile, doc, lane)
    repo_path = derive_repo_path(profile, repo)
    base_sha, chained_on = derive_base(doc, repo, lane)
    brief = derive_brief(profile, lane)
    note = lane.get("note")
    coords = {
        "batch": batch,
        "lane": lane["id"],
        "items": items or None,
        "item": item,
        "repo": repo,
        "repo_path": str(repo_path) if repo_path else None,
        "worktree": derive_worktree(profile, batch, repo, lane, ids),
        "branch": derive_branch(batch, lane, ids),
        "base_sha": base_sha,
        "chained_on": chained_on,
        "brief": brief,
        "closeout_file": str(
            Path(profile["board_root"]) / batch / "closeout" / f"{lane['id']}.md"
        ),
        "closeout_adapter": _closeout_adapter(profile),
        "test_scope": derive_test_scope(brief),
        "baseline_failures": baseline_failures(doc),
        "upstream": _note_token(note, UPSTREAM_RE),
        "slice": _note_token(note, SLICE_RE),
    }
    coords.update(resolve_gates(profile, repo, repo_path))
    return {key: coords[key] for key in COORDINATE_KEYS}


def render_text(coords: dict) -> str:
    lines: list[str] = []
    for key in COORDINATE_KEYS:
        label = COORDINATE_LABELS[key]
        value = coords.get(key)
        if key in LIST_KEYS:
            entries = value if isinstance(value, list) else []
            if not entries:
                lines.append(f"{label}: {LIST_PLACEHOLDERS[key]}")
            else:
                lines.extend(f"{label}: {entry}" for entry in entries)
            continue
        if isinstance(value, str) and value.strip():
            lines.append(f"{label}: {value}")
        else:
            lines.append(f"{label}: {SCALAR_NONE if key in NONE_KEYS else SCALAR_UNSET}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def run_handoff(
    profile: dict,
    batch: str,
    lane: str,
    as_json: bool = False,
) -> int:
    doc = read_status(profile, batch)
    lane_doc = select_lane(doc, batch, lane)
    coords = build_coords(profile, batch, doc, lane_doc)
    if as_json:
        print(json.dumps(coords, sort_keys=True))
    else:
        print(render_text(coords))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="handoff",
        description="Print a lane's mechanical handoff coordinates (no design context).",
    )
    parser.add_argument("--batch", required=True, help="Batch id under the board root.")
    parser.add_argument("--lane", required=True, help="Lane id in that batch's status.json.")
    parser.add_argument("--json", action="store_true", help="Print one machine-readable object.")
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
        return run_handoff(profile, args.batch, args.lane, args.json)
    except (HandoffError, WfError) as exc:
        print(f"wf: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
