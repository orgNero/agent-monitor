#!/usr/bin/env python3
"""Locate bug/drift/idea notes, briefs, next IDs, open intake, and partition coverage.

Scans one-note-per-issue YAML frontmatter under either:
  <vault_root>/<repo>/{bugs,ideas}/*.md   (layout: nested, e.g. example)
  <vault_root>/{bugs,ideas}/*.md          (layout: flat, e.g. agent-board)

Falls back to frozen legacy registers (05 — Bugs & post-mortems.md, Bugs — Resolved*,
Backlog.md, legacy_extract - backlog.md, repo-utils/archive/Legacy harness — Bug registry.md,
repo-utils/archive/) when looking up historical pre-cutover IDs.
Pure Python 3 stdlib; works on both WSL and native Windows.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_VAULT_ROOTS = (
    Path("/path/to/issues"),
    Path(r"C:\path\to\issues"),
)

REPO_DIRS = (
    "repo-models",
    "repo-parser",
    "repo-readonly",
    "repo-utils",
    "repo-engine",
    "repo-pipeline",
)

# Project-profile settings, overridden by CLI flags resolved from project.json.
LAYOUT = "nested"
STATE_FIELD = "state"
OPEN_STATES = ("open", "in-progress")


def resolve_vault_root(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.name == "legacy-archive" and p.parent.is_dir():
            p = p.parent
        if p.is_dir():
            return p
        raise SystemExit(f"Vault root not found: {p}")
    for candidate in DEFAULT_VAULT_ROOTS:
        if candidate.is_dir():
            return candidate
    raise SystemExit("Could not locate a vault root; pass --vault-root explicitly.")


def parse_frontmatter(path: Path) -> dict[str, str]:
    """Read YAML frontmatter scalars from the top of a note without reading whole large files."""
    data: dict[str, str] = {}
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
        if first.strip() != "---":
            return data
        for _ in range(80):
            line = fh.readline()
            if not line or line.strip() == "---":
                break
            if ":" in line and not line.startswith((" ", "\t", "-")):
                key, _, val = line.partition(":")
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                data[key] = val
    return data


def iter_issue_notes(
    vault_root: Path, repo_filter: str | None = None, layout: str | None = None
) -> list[tuple[Path, dict[str, str]]]:
    filt = repo_filter.lower() if repo_filter else None
    layout = layout or LAYOUT
    results: list[tuple[Path, dict[str, str]]] = []
    # 1. Issue/idea notes: nested <repo>/{bugs,ideas}/*.md or flat {bugs,ideas}/*.md
    if layout == "flat":
        if filt and filt not in vault_root.name.lower():
            return results
        roots: list[tuple[str, Path]] = [("", vault_root)]
    else:
        roots = [(repo, vault_root / repo) for repo in REPO_DIRS]
    for _repo, base in roots:
        if filt and _repo and filt not in _repo.lower():
            continue
        for sub in ("bugs", "ideas"):
            folder = base / sub
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.md")):
                fm = parse_frontmatter(path)
                if fm.get("id"):
                    results.append((path, fm))
    # 2. Cross-repo epic/program hubs (<vault>/epics/<ID> — <Name>/<ID> — <Name>.md)
    epics_dir = vault_root / "epics"
    if epics_dir.is_dir():
        for child in sorted(epics_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            hub = child / f"{child.name}.md"
            if not hub.is_file():
                continue
            fm = parse_frontmatter(hub)
            if not fm.get("id"):
                continue
            repo_val = fm.get("repo", "")
            if filt and filt not in repo_val.lower() and filt not in fm.get("component", "").lower():
                continue
            results.append((hub, fm))
    return results


def compute_next_ids(vault_root: Path) -> tuple[str, str]:
    max_bug = 152  # floor from frozen 05 — Bugs & post-mortems.md (BUG-001..BUG-152)
    max_idea = 19  # floor from frozen backlogs (EX-IDEA-001..EX-IDEA-019)
    for _, fm in iter_issue_notes(vault_root):
        iid = fm.get("id", "").upper()
        m_bug = re.fullmatch(r"BUG-(\d+)", iid)
        if m_bug:
            max_bug = max(max_bug, int(m_bug.group(1)))
        m_idea = re.fullmatch(r"EX-IDEA-(\d+)", iid)
        if m_idea:
            max_idea = max(max_idea, int(m_idea.group(1)))
    return f"BUG-{max_bug + 1:03d}", f"EX-IDEA-{max_idea + 1:03d}"


def find_briefs(vault_root: Path, item_id: str) -> tuple[list[Path], list[Path]]:
    prompts_dir = vault_root / "prompts"
    active = sorted(prompts_dir.glob(f"{item_id}*.md")) if prompts_dir.is_dir() else []
    archive_dir = prompts_dir / "_archive"
    archived = sorted(archive_dir.glob(f"{item_id}*.md")) if archive_dir.is_dir() else []
    return active, archived


def _brief_tag(vault_root: Path, item_id: str) -> str:
    active, _ = find_briefs(vault_root, item_id)
    return f" [brief: {', '.join(p.name for p in active)}]" if active else ""


def scan_legacy_archives(vault_root: Path, item_id: str) -> list[tuple[Path, list[tuple[int, str]]]]:
    rag_arch = vault_root / "legacy-archive" / "_archive"
    candidates: list[Path] = [
        rag_arch / "05 — Bugs & post-mortems (Frozen Table BUG-061 to BUG-152).md",
        *sorted(rag_arch.glob("Bugs — Resolved*.md")),
        rag_arch / "Bugs — Legacy 4a.2 (BUG-001 to BUG-050).md",
        vault_root / "repo-pipeline" / "archive" / "legacy-integration" / "Bugs & post-mortems.md",
        vault_root / "legacy-archive" / "Backlog.md",
        vault_root / "repo-pipeline" / "legacy_extract" / "legacy_extract - backlog.md",
        vault_root / "_archive" / "Deepseek to Google Model Migration" / "01 — Backlog - Model Migration.md",
        vault_root / "repo-utils" / "archive" / "Legacy harness — Bug registry.md",
        vault_root / "repo-utils" / "archive" / "bugs.md",
        vault_root / "repo-utils" / "archive" / "bug_registry.md",
        vault_root / "repo-utils" / "archive" / "todo.md",
        vault_root / "repo-utils" / "archive" / "todo_registry.md",
    ]
    pat = re.compile(rf"\b{re.escape(item_id)}\b", re.I)
    out: list[tuple[Path, list[tuple[int, str]]]] = []
    for path in candidates:
        if not path.is_file():
            continue
        hits: list[tuple[int, str]] = []
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                if pat.search(line):
                    s = line.strip()
                    hits.append((idx, s[:140] + ("..." if len(s) > 140 else "")))
                    if len(hits) >= 8:
                        break
        if hits:
            out.append((path, hits))
    return out


def format_note_summary(path: Path, fm: dict[str, str], vault_root: Path) -> str:
    rel = path.relative_to(vault_root)
    lines = [
        f"[Issue Note] {path}",
        f"  rel:      {rel}",
        f"  id/kind:  {fm.get('id', '?')} ({fm.get('kind', '?')})"
        + (f"  [legacy_id: {fm['legacy_id']}]" if fm.get("legacy_id") else ""),
        f"  state:    {fm.get('state', '?')}  |  severity: {fm.get('severity', '?')}",
        f"  repo:     {fm.get('repo', '?')} @ {fm.get('branch', '-')}",
        f"  commits:  repro={fm.get('repro_commit') or '-'}  fix={fm.get('fix_commit') or '-'}",
        f"  comp:     {fm.get('component', '-')}",
        f"  summary:  {fm.get('summary', '-')}",
    ]
    return "\n".join(lines)


def cmd_lookup(vault_root: Path, item_id: str, repo_filter: str | None) -> int:
    item_id = item_id.strip().upper()
    prompts_dir = vault_root / "prompts"
    active_briefs, archived_briefs = find_briefs(vault_root, item_id)

    print(f"example vault:   {vault_root}")
    print(f"Prompts dir:     {prompts_dir}")
    print(f"Active briefs:   {[p.name for p in active_briefs] or 'none'}")
    if archived_briefs:
        print(f"Archived briefs: {[p.name for p in archived_briefs]}")

    matches = [
        (p, fm)
        for p, fm in iter_issue_notes(vault_root, repo_filter=repo_filter)
        if fm.get("id", "").upper() == item_id or fm.get("legacy_id", "").upper() == item_id
    ]
    if matches:
        for path, fm in matches:
            print("\n" + format_note_summary(path, fm, vault_root))
        return 0

    print(f"\nNo live issue note found for {item_id} under <repo>/{{bugs,ideas}}/.")
    legacy = scan_legacy_archives(vault_root, item_id)
    if legacy:
        print("Legacy archive hit(s) (read-only historical provenance):")
        for path, hits in legacy:
            print(f"\n  [Archive] {path.relative_to(vault_root)}")
            for ln, text in hits:
                print(f"    L{ln}: {text}")
    else:
        next_bug, next_idea = compute_next_ids(vault_root)
        print(f"No archive hits either. Next available IDs: {next_bug} / {next_idea}")
    return 0


def cmd_list_open(vault_root: Path, repo_filter: str | None) -> int:
    notes = iter_issue_notes(vault_root, repo_filter=repo_filter)
    open_notes = [
        (p, fm) for p, fm in notes if fm.get(STATE_FIELD, "").lower() in OPEN_STATES
    ]
    sev_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    open_notes.sort(key=lambda item: (sev_order.get(item[1].get("severity", "").lower(), 9), item[1].get("id", "")))
    print(f"Open issues ({len(open_notes)}):")
    for path, fm in open_notes:
        iid = fm.get("id", "?")
        legacy = f" ({fm['legacy_id']})" if fm.get("legacy_id") else ""
        btag = _brief_tag(vault_root, iid)
        print(
            f"  {iid:11s}{legacy:14s} | {fm.get('kind', '?'):5s} | "
            f"{fm.get('severity', '?'):8s} | {fm.get('repo') or fm.get('project', '?'):26s} | "
            f"{fm.get('summary', '')[:75]}{btag}"
        )
        print(f"    -> {path}")
    return 0


def cmd_search(vault_root: Path, query: str, repo_filter: str | None, include_archives: bool) -> int:
    q = re.compile(re.escape(query), re.I)
    print(f"Searching live issue notes for {query!r}:")
    hits = 0
    for path, fm in iter_issue_notes(vault_root, repo_filter=repo_filter):
        text = path.read_text(encoding="utf-8", errors="replace")
        if q.search(text):
            hits += 1
            print(
                f"  {fm.get('id', '?'):11s} | {fm.get('state', '?'):10s} | "
                f"{fm.get('repo', '?'):26s} | {path.relative_to(vault_root)}"
            )
    if hits == 0:
        print("  (no live note hits)")
    if include_archives:
        legacy = scan_legacy_archives(vault_root, query)
        if legacy:
            print("\nFrozen legacy archive hits:")
            for path, lhits in legacy:
                print(f"  [Archive] {path.relative_to(vault_root)}")
                for ln, text in lhits[:4]:
                    print(f"    L{ln}: {text}")
    return 0


def _expand_id_spec(spec: str) -> list[str]:
    """Expand comma/space/+-separated IDs and inclusive ranges like BUG-152..BUG-157."""
    if not spec or not spec.strip():
        return []
    normalized = re.sub(r"\s*(\.\.|->|→)\s*", r"\1", spec.strip())
    tokens = [t.strip() for t in re.split(r"[,;\s+]+", normalized) if t.strip()]
    out: list[str] = []
    range_re = re.compile(
        r"^([A-Za-z][A-Za-z0-9_-]*?)-(\d+)(?:\.\.|->|→)(?:([A-Za-z][A-Za-z0-9_-]*?)-)?(\d+)$"
    )
    for tok in tokens:
        m = range_re.match(tok)
        if m:
            p1, s_num, p2, e_num = m.groups()
            p1_u = p1.upper()
            p2_u = p2.upper() if p2 else p1_u
            if p1_u != p2_u:
                raise SystemExit(f"Range prefix mismatch in {tok!r}: {p1_u} != {p2_u}")
            start, end = int(s_num), int(e_num)
            if start > end:
                raise SystemExit(f"Reversed range in {tok!r}: {start} > {end}")
            width = max(len(s_num), len(e_num))
            for n in range(start, end + 1):
                out.append(f"{p1_u}-{n:0{width}d}")
        else:
            out.append(tok.upper())
    return out


def _split_slice(token: str) -> tuple[str, str | None]:
    """Split a lane token ``ID@repo`` into ``(ID, REPO)``; plain ``ID`` -> ``(ID, None)``.

    A repo-slice suffix lets one cross-repo item occupy one lane per repo
    (e.g. ``F1=EX-IDEA-025@repo-engine; F2=EX-IDEA-025@repo-utils``).
    """
    if "@" not in token:
        return token, None
    base, _, repo = token.partition("@")
    return base, (repo or None)


def check_partition(requested_spec: str, lanes_spec: str, deferred_spec: str = "") -> int:
    """Deterministically verify requested == assigned U deferred with zero misses/dups.

    Lane tokens may carry a repo-slice suffix (``ID@repo``). The same ID may then
    appear in several lanes as long as every occurrence names a distinct repo
    slice; an unsliced occurrence alongside any other occurrence, or two lanes
    with the same slice, is still a duplicate. Coverage is checked on the bare ID.
    """
    req_list = [_split_slice(t)[0] for t in _expand_id_spec(requested_spec)]
    if not req_list:
        print("PARTITION FAIL: --requested expanded to 0 items", file=sys.stderr)
        return 2
    req_set = set(req_list)

    assigned_by_item: dict[str, list[str]] = {}
    slices_by_item: dict[str, list[str | None]] = {}
    lane_counts: list[tuple[str, int]] = []
    seen_lanes: set[str] = set()
    dup_lanes: list[str] = []

    for chunk in lanes_spec.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            print(f"PARTITION FAIL: bad lane spec {chunk!r} (expected LANE=ID1, ID2)", file=sys.stderr)
            return 2
        lid, items_raw = chunk.split("=", 1)
        lid = lid.strip()
        if not lid:
            print(f"PARTITION FAIL: empty lane id in {chunk!r}", file=sys.stderr)
            return 2
        if lid in seen_lanes:
            dup_lanes.append(lid)
        seen_lanes.add(lid)
        items = _expand_id_spec(items_raw)
        lane_counts.append((lid, len(items)))
        for token in items:
            item, repo_slice = _split_slice(token)
            if repo_slice is not None and (".." in item or "->" in item or "→" in item):
                print(f"PARTITION FAIL: repo slice on a range is not allowed: {token!r}", file=sys.stderr)
                return 2
            assigned_by_item.setdefault(item, []).append(lid)
            slices_by_item.setdefault(item, []).append(repo_slice)

    deferred_list = [_split_slice(t)[0] for t in _expand_id_spec(deferred_spec)]
    deferred_set = set(deferred_list)
    assigned_set = set(assigned_by_item.keys())

    def _is_dup(item: str) -> bool:
        lanes = assigned_by_item[item]
        if len(lanes) <= 1:
            return False
        slices = slices_by_item[item]
        if any(s is None for s in slices):
            return True  # unsliced occurrence alongside another occurrence
        return len(set(slices)) != len(slices)  # two lanes share one repo slice

    dups_in_lanes = {k: v for k, v in assigned_by_item.items() if _is_dup(k)}
    sliced_items = {
        k: [f"{lid}@{s.lower()}" for lid, s in zip(assigned_by_item[k], slices_by_item[k])]
        for k in assigned_by_item
        if k not in dups_in_lanes and len(assigned_by_item[k]) > 1
    }
    dups_in_deferred = sorted({x for x in deferred_list if deferred_list.count(x) > 1})
    overlap_assigned_deferred = sorted(assigned_set & deferred_set)
    covered = assigned_set | deferred_set
    missing = sorted(req_set - covered)
    extra = sorted(covered - req_set)

    ok = not (
        dup_lanes
        or dups_in_lanes
        or dups_in_deferred
        or overlap_assigned_deferred
        or missing
        or extra
    )
    lane_summary = ", ".join(f"{lid}:{cnt}" for lid, cnt in lane_counts)
    status = "PARTITION OK" if ok else "PARTITION FAIL"
    print(
        f"{status}: {len(req_set)} requested = {len(assigned_set)} assigned ({len(lane_counts)} lanes: {lane_summary})"
        f" + {len(deferred_set)} deferred | {len(missing)} missing | {len(dups_in_lanes) + len(dups_in_deferred) + len(overlap_assigned_deferred)} duplicates/overlaps | {len(extra)} extra"
    )
    if sliced_items:
        parts = [f"{k} ({' + '.join(v)})" for k, v in sorted(sliced_items.items())]
        print(f"  REPO_SLICED: {', '.join(parts)}")
    if dup_lanes:
        print(f"  DUPLICATE_LANES: {', '.join(dup_lanes)}")
    if missing:
        print(f"  MISSING: {', '.join(missing)}")
    if dups_in_lanes:
        parts = [f"{k} ({'+'.join(v)})" for k, v in sorted(dups_in_lanes.items())]
        print(f"  DUPLICATE_ITEMS: {', '.join(parts)}")
    if dups_in_deferred:
        print(f"  DUPLICATE_DEFERRED: {', '.join(dups_in_deferred)}")
    if overlap_assigned_deferred:
        print(f"  ASSIGNED_AND_DEFERRED: {', '.join(overlap_assigned_deferred)}")
    if extra:
        print(f"  EXTRA: {', '.join(extra)}")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Locate issue/idea notes, briefs, next IDs, open intake, or verify Phase 0 partition coverage."
    )
    parser.add_argument("item_id", nargs="?", help="Identifier to locate, e.g. BUG-152, EX-IDEA-019, or TD-007")
    parser.add_argument("--vault-root", "--register-root", dest="vault_root", help="Override path to the project's vault root")
    parser.add_argument("--layout", choices=("nested", "flat"), default="nested",
                        help="nested=<root>/<repo>/{bugs,ideas}; flat=<root>/{bugs,ideas}")
    parser.add_argument("--state-field", default="state", help="Frontmatter key for lifecycle state")
    parser.add_argument("--open-states", default="open,in-progress", help="Comma-separated states counted as open")
    parser.add_argument("--repo", help="Optional repo substring filter")
    parser.add_argument("--open", "--list-open", dest="list_open", action="store_true", help="List all open / in-progress issues")
    parser.add_argument("--next-id", action="store_true", help="Print next unused BUG-NNN and EX-IDEA-NNN IDs")
    parser.add_argument("--search", metavar="TEXT", help="Case-insensitive symptom/code search across live notes")
    parser.add_argument("--include-archives", action="store_true", help="With --search, also search frozen archives")
    parser.add_argument("--check-partition", action="store_true", help="Verify requested IDs == assigned lanes U deferred")
    parser.add_argument("--requested", help="Requested IDs/ranges for --check-partition (e.g. 'BUG-152..BUG-157')")
    parser.add_argument("--lanes", help="Proposed lane assignments for --check-partition (e.g. 'A=BUG-152; B=...')")
    parser.add_argument("--deferred", default="", help="Optional deferred IDs/ranges for --check-partition")
    parser.add_argument("--source", choices=("all", "vault", "local"), default="all", help="Legacy compat flag (ignored; all live issues are in vault)")
    parser.add_argument("--local-docs", help="Legacy compat flag (ignored)")
    args = parser.parse_args()

    global LAYOUT, STATE_FIELD, OPEN_STATES
    LAYOUT = args.layout
    STATE_FIELD = args.state_field
    OPEN_STATES = tuple(s.strip().lower() for s in args.open_states.split(",") if s.strip())

    if args.check_partition:
        if not args.requested or args.lanes is None:
            parser.error("--check-partition requires --requested and --lanes")
        return check_partition(args.requested, args.lanes, args.deferred)

    vault_root = resolve_vault_root(args.vault_root)

    if args.next_id:
        next_bug, next_idea = compute_next_ids(vault_root)
        print(f"Next bug/drift ID: {next_bug}")
        print(f"Next idea ID:      {next_idea}")
        if not (args.item_id or args.list_open or args.search):
            return 0
    if args.list_open:
        return cmd_list_open(vault_root, args.repo)
    if args.search:
        return cmd_search(vault_root, args.search, args.repo, args.include_archives)
    if args.item_id:
        return cmd_lookup(vault_root, args.item_id, args.repo)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
