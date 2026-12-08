#!/usr/bin/env python3
"""Locate bug/drift/idea notes, briefs, next IDs, open intake, and partition coverage.

Scans one-note-per-issue YAML frontmatter under either:
  <vault_root>/<repo>/{bugs,ideas}/*.md   (layout: nested)
  <vault_root>/{bugs,ideas}/*.md          (layout: flat)

Discovery, ID minting, brief/archive lookup, and legacy-archive provenance are all
driven by a profile. An explicit ``--project-json``/``--vault-root`` always wins;
only when neither is passed does the script look for a workspace profile via
``AGENT_MONITOR_DIR``/``BOARD_DIR`` or by walking ``.team-status/project.json`` upward
from the current directory. There is no built-in vault default: outside any
workspace the script still exits ``2``. Pure Python 3 stdlib; works on both WSL and
native Windows.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LAYOUT = "nested"
DEFAULT_STATE_FIELD = "state"
DEFAULT_OPEN_STATES = ("open", "in-progress")

# Prefixes share the issue-ID grammar (e.g. ``BUG``, ``EX-IDEA``, ``TD``).
ID_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*$")
ID_RE = re.compile(r"^([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)-(\d+)$")


@dataclass(frozen=True)
class Profile:
    vault_root: Path
    layout: str = DEFAULT_LAYOUT
    state_field: str = DEFAULT_STATE_FIELD
    open_states: tuple[str, ...] = DEFAULT_OPEN_STATES
    briefs_dir: Path | None = None
    archive_dir: Path | None = None
    id_prefixes: tuple[tuple[str, int], ...] = ()
    legacy_archives: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()

    @property
    def briefs(self) -> Path:
        return self.briefs_dir or self.vault_root / "prompts"

    @property
    def archive(self) -> Path:
        return self.archive_dir or self.briefs / "_archive"


def _abs(value: str | Path, base: Path) -> Path:
    # Shell semantics: expandvars first (an unresolved $VAR stays literal),
    # then expanduser, then absolutize against base.
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _profile_get(raw: dict | None, dotted: str) -> object:
    node = raw
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def load_project_json(path: str) -> tuple[dict, Path]:
    """Read a project profile; only ``issues.root`` is required here."""
    p = Path(os.path.expandvars(path)).expanduser()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"Cannot read project profile at {p}: {exc}") from exc
    except ValueError as exc:
        raise SystemExit(f"Invalid project profile at {p}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"Invalid project profile at {p}: top level must be an object")
    root = _profile_get(raw, "issues.root")
    if not isinstance(root, str) or not root.strip():
        raise SystemExit(f"Invalid project profile at {p}: issues.root must be a non-empty string")
    # Workspace = profile parent's parent (mirrors wf.load_profile).
    return raw, p.resolve().parent.parent


def _discover_project_json() -> Path | None:
    """Find a workspace profile when no explicit source was given (never raises).

    ``AGENT_MONITOR_DIR``/``BOARD_DIR`` point either straight at ``.team-status`` or
    at the workspace that contains it and win over the upward walk, which starts at
    the current directory and visits every parent.
    """
    for env_name in ("AGENT_MONITOR_DIR", "BOARD_DIR"):
        raw = os.environ.get(env_name)
        if not raw or not raw.strip():
            continue
        base = Path(os.path.expandvars(raw)).expanduser()
        for candidate in (base / "project.json", base / ".team-status" / "project.json"):
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
    try:
        cwd = Path.cwd()
    except OSError:
        return None
    for base in (cwd, *cwd.parents):
        candidate = base / ".team-status" / "project.json"
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def resolve_vault_root(
    explicit: str | None, project: dict | None = None, workspace: Path | None = None
) -> Path:
    """Resolve the vault root: explicit flag, then profile ``issues.root``; fail closed."""
    base = workspace or Path.cwd()
    if explicit:
        p = _abs(explicit, base)
    elif project is not None:
        p = _abs(_profile_get(project, "issues.root"), base)
    else:
        raise SystemExit("pass --project-json or --vault-root (no built-in vault default)")
    if p.is_dir():
        return p
    raise SystemExit(f"Vault root not found: {p}")


def _parse_prefix_list(spec: str, source: str) -> tuple[tuple[str, int], ...]:
    out: list[tuple[str, int]] = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        prefix, sep, floor_raw = item.partition(":")
        prefix = prefix.strip().upper()
        if not ID_PREFIX_RE.fullmatch(prefix):
            raise SystemExit(f"Invalid ID prefix {prefix!r} in {source}")
        floor = 0
        if sep:
            floor_raw = floor_raw.strip()
            if not floor_raw.isdigit():
                raise SystemExit(f"Invalid ID prefix floor {floor_raw!r} in {source}")
            floor = int(floor_raw)
        out.append((prefix, floor))
    return tuple(out)


def _project_prefixes(raw: object, source: str) -> tuple[tuple[str, int], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SystemExit(f"Invalid {source}: issues.id_prefixes must be a list")
    out: list[tuple[str, int]] = []
    for entry in raw:
        if isinstance(entry, str):
            out.extend(_parse_prefix_list(entry, source))
        elif isinstance(entry, dict) and isinstance(entry.get("prefix"), str):
            floor = entry.get("floor", 0)
            if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
                raise SystemExit(
                    f"Invalid {source}: issues.id_prefixes floor must be a non-negative integer"
                )
            prefix = entry["prefix"].strip().upper()
            if not ID_PREFIX_RE.fullmatch(prefix):
                raise SystemExit(
                    f"Invalid {source}: issues.id_prefixes prefix {entry['prefix']!r}"
                )
            out.append((prefix, floor))
        else:
            raise SystemExit(
                f"Invalid {source}: issues.id_prefixes entries must be strings or objects"
            )
    return tuple(out)


def _project_legacy_archives(raw: object, source: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(s, str) and s.strip() for s in raw):
        raise SystemExit(f"Invalid {source}: issues.legacy_archives must be a list of paths")
    return tuple(s.strip() for s in raw)


def build_profile(args, project: dict | None, workspace: Path | None) -> Profile:
    """Merge CLI flags over project JSON over generic defaults."""
    base = workspace or Path.cwd()
    vault_root = resolve_vault_root(args.vault_root, project, workspace)

    layout = args.layout or _profile_get(project, "issues.layout") or DEFAULT_LAYOUT
    if layout not in ("nested", "flat"):
        raise SystemExit(f"Invalid issues.layout {layout!r}; expected nested or flat")

    state_field = (
        args.state_field or _profile_get(project, "issues.state_field") or DEFAULT_STATE_FIELD
    )

    if args.open_states is not None:
        open_states = tuple(
            s.strip().lower() for s in args.open_states.split(",") if s.strip()
        )
    else:
        raw_states = _profile_get(project, "issues.open_states")
        if raw_states is None:
            open_states = DEFAULT_OPEN_STATES
        elif isinstance(raw_states, str):
            open_states = tuple(s.strip().lower() for s in raw_states.split(",") if s.strip())
        elif isinstance(raw_states, list) and all(isinstance(s, str) for s in raw_states):
            open_states = tuple(s.lower() for s in raw_states if s.strip())
        else:
            raise SystemExit("Invalid project profile: issues.open_states must be a string or list")

    briefs_raw = args.briefs_dir or _profile_get(project, "briefs.dir")
    briefs_dir = _abs(briefs_raw, base) if briefs_raw else None
    archive_raw = args.archive_dir or _profile_get(project, "briefs.archive_dir")
    archive_dir = _abs(archive_raw, base) if archive_raw else None

    if args.id_prefixes is not None:
        id_prefixes = _parse_prefix_list(args.id_prefixes, "--id-prefixes")
    else:
        id_prefixes = _project_prefixes(
            _profile_get(project, "issues.id_prefixes"), "project profile"
        )

    legacy_archives = _project_legacy_archives(
        _profile_get(project, "issues.legacy_archives"), "project profile"
    )
    repos = tuple(s.strip() for s in (args.repos or "").split(",") if s.strip())

    return Profile(
        vault_root=vault_root,
        layout=layout,
        state_field=state_field,
        open_states=open_states,
        briefs_dir=briefs_dir,
        archive_dir=archive_dir,
        id_prefixes=id_prefixes,
        legacy_archives=legacy_archives,
        repos=repos,
    )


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
    profile: Profile, repo_filter: str | None = None
) -> list[tuple[Path, dict[str, str]]]:
    vault_root = profile.vault_root
    filt = repo_filter.lower() if repo_filter else None
    results: list[tuple[Path, dict[str, str]]] = []
    # 1. Issue/idea notes: nested <repo>/{bugs,ideas}/*.md or flat {bugs,ideas}/*.md
    roots: list[tuple[str, Path]] = []
    if profile.layout == "flat":
        if filt and filt not in vault_root.name.lower():
            return results
        roots = [("", vault_root)]
    elif profile.repos:
        for repo in profile.repos:
            base = vault_root / repo
            if not base.is_dir():
                raise SystemExit(f"Repo directory not found: {base}")
            roots.append((repo, base))
    elif vault_root.is_dir():
        for child in sorted(vault_root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
            if (child / "bugs").is_dir() or (child / "ideas").is_dir():
                roots.append((child.name, child))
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


def compute_next_ids(profile: Profile) -> list[tuple[str, str]]:
    observed: dict[str, int] = {}
    for _, fm in iter_issue_notes(profile):
        m = ID_RE.fullmatch(fm.get("id", "").upper())
        if not m:
            continue
        prefix, num = m.group(1), int(m.group(2))
        observed[prefix] = max(observed.get(prefix, 0), num)
    if profile.id_prefixes:
        prefixes = list(profile.id_prefixes)
    else:
        prefixes = [(prefix, 0) for prefix in sorted(observed)]
    out: list[tuple[str, str]] = []
    for prefix, floor in prefixes:
        n = max(observed.get(prefix, 0), floor) + 1
        out.append((prefix, f"{prefix}-{n:03d}"))
    return out


def find_briefs(profile: Profile, item_id: str) -> tuple[list[Path], list[Path]]:
    briefs_dir = profile.briefs
    active = sorted(briefs_dir.glob(f"{item_id}*.md")) if briefs_dir.is_dir() else []
    archive_dir = profile.archive
    archived = sorted(archive_dir.glob(f"{item_id}*.md")) if archive_dir.is_dir() else []
    return active, archived


def _brief_tag(profile: Profile, item_id: str) -> str:
    active, _ = find_briefs(profile, item_id)
    return f" [brief: {', '.join(p.name for p in active)}]" if active else ""


def scan_legacy_archives(
    profile: Profile, item_id: str
) -> list[tuple[Path, list[tuple[int, str]]]]:
    if not profile.legacy_archives:
        return []
    vault_root = profile.vault_root
    candidates: set[Path] = set()
    for entry in profile.legacy_archives:
        if "*" in entry or "?" in entry:
            candidates.update(p for p in vault_root.glob(entry) if p.is_file())
        else:
            target = vault_root / entry
            if target.is_file():
                candidates.add(target)
    pat = re.compile(rf"\b{re.escape(item_id)}\b", re.I)
    out: list[tuple[Path, list[tuple[int, str]]]] = []
    for path in sorted(candidates):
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


def cmd_lookup(profile: Profile, item_id: str, repo_filter: str | None) -> int:
    item_id = item_id.strip().upper()
    vault_root = profile.vault_root
    active_briefs, archived_briefs = find_briefs(profile, item_id)

    print(f"Vault root:      {vault_root}")
    print(f"Briefs dir:      {profile.briefs}")
    print(f"Active briefs:   {[p.name for p in active_briefs] or 'none'}")
    if archived_briefs:
        print(f"Archived briefs: {[p.name for p in archived_briefs]}")

    matches = [
        (p, fm)
        for p, fm in iter_issue_notes(profile, repo_filter=repo_filter)
        if fm.get("id", "").upper() == item_id or fm.get("legacy_id", "").upper() == item_id
    ]
    if matches:
        for path, fm in matches:
            print("\n" + format_note_summary(path, fm, vault_root))
        return 0

    print(f"\nNo live issue note found for {item_id} under <repo>/{{bugs,ideas}}/.")
    legacy = scan_legacy_archives(profile, item_id)
    if legacy:
        print("Legacy archive hit(s) (read-only historical provenance):")
        for path, hits in legacy:
            print(f"\n  [Archive] {path.relative_to(vault_root)}")
            for ln, text in hits:
                print(f"    L{ln}: {text}")
    else:
        if not profile.legacy_archives:
            print("No legacy archive scan configured (issues.legacy_archives).")
        next_ids = compute_next_ids(profile)
        if next_ids:
            print(
                "No archive hits either. Next available IDs: "
                + " / ".join(value for _, value in next_ids)
            )
        else:
            print("No archive hits either.")
    return 0


def cmd_list_open(profile: Profile, repo_filter: str | None) -> int:
    notes = iter_issue_notes(profile, repo_filter=repo_filter)
    open_notes = [
        (p, fm)
        for p, fm in notes
        if fm.get(profile.state_field, "").lower() in profile.open_states
    ]
    sev_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    open_notes.sort(key=lambda item: (sev_order.get(item[1].get("severity", "").lower(), 9), item[1].get("id", "")))
    print(f"Open issues ({len(open_notes)}):")
    for path, fm in open_notes:
        iid = fm.get("id", "?")
        legacy = f" ({fm['legacy_id']})" if fm.get("legacy_id") else ""
        btag = _brief_tag(profile, iid)
        print(
            f"  {iid:11s}{legacy:14s} | {fm.get('kind', '?'):5s} | "
            f"{fm.get('severity', '?'):8s} | {fm.get('repo') or fm.get('project', '?'):26s} | "
            f"{fm.get('summary', '')[:75]}{btag}"
        )
        print(f"    -> {path}")
    return 0


def cmd_search(profile: Profile, query: str, repo_filter: str | None, include_archives: bool) -> int:
    q = re.compile(re.escape(query), re.I)
    print(f"Searching live issue notes for {query!r}:")
    hits = 0
    for path, fm in iter_issue_notes(profile, repo_filter=repo_filter):
        text = path.read_text(encoding="utf-8", errors="replace")
        if q.search(text):
            hits += 1
            print(
                f"  {fm.get('id', '?'):11s} | {fm.get('state', '?'):10s} | "
                f"{fm.get('repo', '?'):26s} | {path.relative_to(profile.vault_root)}"
            )
    if hits == 0:
        print("  (no live note hits)")
    if include_archives:
        if not profile.legacy_archives:
            print("No legacy archive scan configured (issues.legacy_archives).")
        else:
            legacy = scan_legacy_archives(profile, query)
            if legacy:
                print("\nFrozen legacy archive hits:")
                for path, lhits in legacy:
                    print(f"  [Archive] {path.relative_to(profile.vault_root)}")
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
    (e.g. ``F1=EX-IDEA-025@repo-a; F2=EX-IDEA-025@repo-b``).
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Locate issue/idea notes, briefs, next IDs, open intake, or verify Phase 0 partition coverage."
    )
    parser.add_argument("item_id", nargs="?", help="Identifier to locate, e.g. BUG-152, EX-IDEA-019, or TD-007")
    parser.add_argument("--vault-root", "--register-root", dest="vault_root", help="Override path to the project's vault root")
    parser.add_argument("--project-json", help="Project profile to read issues.*/briefs.* from (requires issues.root)")
    parser.add_argument("--layout", choices=("nested", "flat"), default=None,
                        help="nested=<root>/<repo>/{bugs,ideas}; flat=<root>/{bugs,ideas}")
    parser.add_argument("--state-field", default=None, help="Frontmatter key for lifecycle state")
    parser.add_argument("--open-states", default=None, help="Comma-separated states counted as open")
    parser.add_argument("--briefs-dir", help="Override the directory holding active briefs")
    parser.add_argument("--archive-dir", help="Override the directory holding archived briefs")
    parser.add_argument("--id-prefixes", metavar="SPEC",
                        help="Comma-separated PREFIX[:FLOOR] items, e.g. 'BUG:152,EX-IDEA:19'")
    parser.add_argument("--repos", metavar="NAMES",
                        help="Comma-separated nested repo folder names (default: discover all)")
    parser.add_argument("--repo", help="Optional repo substring filter")
    parser.add_argument("--open", "--list-open", dest="list_open", action="store_true", help="List all open / in-progress issues")
    parser.add_argument("--next-id", action="store_true", help="Print next unused IDs for configured or observed prefixes")
    parser.add_argument("--search", metavar="TEXT", help="Case-insensitive symptom/code search across live notes")
    parser.add_argument("--include-archives", action="store_true", help="With --search, also search frozen archives")
    parser.add_argument("--check-partition", action="store_true", help="Verify requested IDs == assigned lanes U deferred")
    parser.add_argument("--requested", help="Requested IDs/ranges for --check-partition (e.g. 'BUG-152..BUG-157')")
    parser.add_argument("--lanes", help="Proposed lane assignments for --check-partition (e.g. 'A=BUG-152; B=...')")
    parser.add_argument("--deferred", default="", help="Optional deferred IDs/ranges for --check-partition")
    parser.add_argument("--source", choices=("all", "vault", "local"), default="all", help="Legacy compat flag (ignored; all live issues are in vault)")
    parser.add_argument("--local-docs", help="Legacy compat flag (ignored)")
    args = parser.parse_args(argv)

    if args.check_partition:
        if not args.requested or args.lanes is None:
            parser.error("--check-partition requires --requested and --lanes")
        return check_partition(args.requested, args.lanes, args.deferred)

    project: dict | None = None
    workspace: Path | None = None
    if args.project_json:
        project, workspace = load_project_json(args.project_json)
    elif not args.vault_root:
        discovered = _discover_project_json()
        if discovered is not None:
            project, workspace = load_project_json(str(discovered))
    if not args.vault_root and project is None:
        parser.error(
            "pass --project-json or --vault-root (no built-in vault default), or run inside a "
            f"workspace with .team-status/project.json (searched {Path.cwd()} and its parents)"
        )

    profile = build_profile(args, project, workspace)

    if args.next_id:
        next_ids = compute_next_ids(profile)
        if not next_ids:
            print(
                "No ID prefixes configured or observed; pass --id-prefixes PREFIX[:FLOOR],...",
                file=sys.stderr,
            )
            return 2
        for prefix, value in next_ids:
            print(f"Next {prefix} ID: {value}")
        if not (args.item_id or args.list_open or args.search):
            return 0
    if args.list_open:
        return cmd_list_open(profile, args.repo)
    if args.search:
        return cmd_search(profile, args.search, args.repo, args.include_archives)
    if args.item_id:
        return cmd_lookup(profile, args.item_id, args.repo)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
