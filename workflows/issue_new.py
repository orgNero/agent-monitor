#!/usr/bin/env python3
"""Scaffold issue notes (BUG/drift/IDEA) from the workspace profile.

Intake twin of the Hearth "Projects New Issue" capture form: resolve the
profile through ``workflows/wf.py``, allocate the next ID from
``issues.id_prefixes`` plus legacy alias/floor guards, render the normative
frontmatter, meta block, and 4-section skeleton, then exclusively create the
note under ``<issues_root>{/<repo>}/{bugs,ideas}/``.

This module never imports ``wf``: ``wf.py`` runs as ``__main__``, so a plain
import would execute a second copy and break ``WfError`` identity. The live
module object is bound once through ``configure()``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from datetime import datetime
from pathlib import Path

KIND_PREFIX = {"bug": "BUG", "drift": "BUG", "idea": "IDEA"}
KIND_TAG = {"bug": "bug-tracker", "drift": "doc-drift", "idea": "feature-tracker"}

IDEA_SECTIONS = (
    "## 1. Motivation & Context",
    "",
    "_Describe the problem or opportunity._",
    "",
    "## 2. Proposed Design",
    "",
    "_Outline the target architecture, files, and interfaces._",
    "",
    "## 3. Scope & Acceptance Criteria",
    "",
    "- [ ] ",
    "",
    "## 4. Verification & Resolution",
    "",
    "_Record commits, test counts, and close-out notes here._",
    "",
)

ISSUE_SECTIONS = (
    "## 1. Observation & Evidence",
    "",
    "_Paste repro steps, commands, or scrubbed evidence here._",
    "",
    "## 2. Root Cause Analysis",
    "",
    "_Identify affected files, symbols, and failure mechanism._",
    "",
    "## 3. Actionable Fix Plan",
    "",
    "- [ ] ",
    "",
    "## 4. Verification & Resolution",
    "",
    "_On close-out: set `state: resolved`, `fix_commit: <hash>`, update `updated:`, "
    "and record exact test/CI counts._",
    "",
)

EPIC_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+$")
SLUG_UNSAFE_RE = re.compile(r'[\\/:*?"<>|#^\[\]]')
INLINE_CODE_RE = re.compile(r"`[^`]*`")
MAX_SLUG = 80

_WF = None
_RL = None


def configure(wf_module) -> None:
    """Bind the live ``wf`` module object (called from ``wf.build_parser()``)."""
    global _WF
    _WF = wf_module


def _wf():
    if _WF is None:
        raise RuntimeError("issue_new.configure() was not called by workflows/wf.py")
    return _WF


def _rl():
    """Load ``skills/feature-brief/scripts/register_locate.py`` on first use."""
    global _RL
    if _RL is None:
        path = (
            Path(__file__).resolve().parent
            / "skills"
            / "feature-brief"
            / "scripts"
            / "register_locate.py"
        )
        spec = importlib.util.spec_from_file_location("issue_new_register_locate", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("issue_new_register_locate", module)
        spec.loader.exec_module(module)
        _RL = module
    return _RL


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _one_line(value: str | None) -> str:
    return re.sub(r"\r?\n", " ", value or "").strip()


def _escape_yaml(value: str) -> str:
    return _one_line(value).replace("\\", "\\\\").replace('"', '\\"')


def _sanitize_slug(title: str) -> str:
    slug = SLUG_UNSAFE_RE.sub(" ", title)
    slug = re.sub(r"\s+", " ", slug).strip()
    slug = slug.rstrip(". ").strip()
    return slug[:MAX_SLUG].rstrip(". ").strip()


def _issue_folders(base: Path) -> tuple[Path, ...]:
    return (base / "bugs", base / "ideas")


def _rl_profile(profile: dict):
    rl = _rl()
    issues = profile["issues"]
    return rl.Profile(
        vault_root=Path(issues["root"]),
        layout=issues["layout"],
        state_field=issues["state_field"],
        open_states=tuple(issues["open_states"]),
        briefs_dir=Path(profile["briefs"]["dir"]),
        archive_dir=Path(profile["briefs"]["archive_dir"]),
        id_prefixes=tuple(
            (entry["prefix"], entry["floor"]) for entry in (issues["id_prefixes"] or [])
        ),
        legacy_archives=tuple(issues["legacy_archives"] or ()),
        repos=tuple(issues["repo_dirs"] or ()),
    )


def _allocate(profile: dict, prefix: str, base: Path) -> str:
    rl = _rl()
    try:
        rl_profile = _rl_profile(profile)
        next_ids = dict(rl.compute_next_ids(rl_profile))
        notes = rl.iter_issue_notes(rl_profile)
    except SystemExit as exc:  # register_locate raises on missing repo dirs
        _wf().die(str(exc) or "cannot scan issue notes", 2)
    if prefix not in next_ids:
        _wf().die(f"profile declares no {prefix} in issues.id_prefixes", 2)
    candidate = int(next_ids[prefix].rsplit("-", 1)[1])

    # Legacy aliases (EX-IDEA-047) keep the new prefix above their max.
    alias_re = re.compile(rf"^EX-{re.escape(prefix)}-(\d+)$", re.IGNORECASE)
    for _path, fm in notes:
        match = alias_re.fullmatch((fm.get("id") or "").strip())
        if match:
            candidate = max(candidate, int(match.group(1)) + 1)

    # Filename fallback for notes not yet carrying an id in frontmatter.
    name_re = re.compile(rf"^{re.escape(prefix)}-(\d+) — ")
    for folder in _issue_folders(base):
        if not folder.is_dir():
            continue
        for path in folder.glob("*.md"):
            match = name_re.match(path.name)
            if match:
                candidate = max(candidate, int(match.group(1)) + 1)
    while any(
        folder.is_dir() and next(folder.glob(f"{prefix}-{candidate:03d} — *.md"), None)
        for folder in _issue_folders(base)
    ):
        candidate += 1
    return f"{prefix}-{candidate:03d}"


def _render(ctx: dict) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "---",
        f"id: {ctx['id']}",
        f"kind: {ctx['kind']}",
        "state: open",
        f"severity: {ctx['severity']}",
        f"{ctx['scope_key']}: {ctx['scope_value']}",
    ]
    lines.append(f"branch: {ctx['branch']}" if ctx["branch"] else "branch:")
    lines.append(f'component: "{_escape_yaml(ctx["component"])}"')
    lines.append(
        f"repro_commit: {ctx['repro_commit']}" if ctx["repro_commit"] else "repro_commit:"
    )
    lines.append("fix_commit:")
    if ctx["epic"]:
        lines.append(f"epic: {ctx['epic']}")
    lines.extend(
        [
            f'summary: "{_escape_yaml(ctx["summary"])}"',
            f"created: {now}",
            f"updated: {now}",
            "tags:",
        ]
    )
    lines.extend(f"  - {tag}" for tag in ctx["tags"])
    lines.extend(["cssclasses:", "  - mermaid-100", "---", ""])

    project_line = f"- **Project / Branch:** `{ctx['scope_value']}`"
    if ctx["branch"]:
        project_line += f" @ `{ctx['branch']}`"
    if ctx["repro_commit"]:
        project_line += f" (repro `{ctx['repro_commit']}`)"
    lines.extend(
        [
            f"# {ctx['id']} — {ctx['title']}",
            "",
            project_line,
            f"- **Component:** `{ctx['component']}`"
            if ctx["component"]
            else "- **Component:** _TBD_",
            f"- **Severity / State:** {ctx['severity'].capitalize()} · Open",
            "",
            "> [!SUMMARY] One-Sentence Technical Summary",
            f"> {ctx['summary']}",
            "",
        ]
    )
    lines.extend(ctx["body_lines"])
    return "\n".join(lines)


def _find_wikilink(text: str) -> int | None:
    """Return the first 1-based line with ``[[`` outside fences and inline code."""
    in_fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if "[[" in INLINE_CODE_RE.sub("", line):
            return number
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_parser(issue_sub) -> argparse.ArgumentParser:
    new = issue_sub.add_parser(
        "new",
        help="Scaffold a BUG/drift/IDEA note with a profile-driven ID.",
        description=(
            "Allocate the next ID from issues.id_prefixes (plus legacy floors), "
            "render the standard frontmatter/meta/skeleton, and create the note."
        ),
    )
    new.add_argument("--kind", required=True, choices=("bug", "drift", "idea"))
    new.add_argument("--title", required=True, help="Single-line note title.")
    new.add_argument(
        "--severity",
        choices=("critical", "high", "medium", "low"),
        default="medium",
    )
    new.add_argument(
        "--summary", help="One-sentence technical summary (default: --title)."
    )
    new.add_argument("--repo", help="Repo folder name (required for the nested layout).")
    new.add_argument("--epic", help="Epic/program ID; metadata and tag only.")
    new.add_argument("--component", default="", help="Component label (default: empty).")
    new.add_argument(
        "--branch",
        default=None,
        help="Branch (default: branch part of repos.<repo>.base, else main).",
    )
    new.add_argument("--repro-commit", dest="repro_commit", default="", help="Repro SHA.")
    new.add_argument(
        "--tag",
        action="append",
        default=None,
        metavar="TAG",
        help="Extra tag; repeat for more (deduped case-insensitively).",
    )
    body = new.add_mutually_exclusive_group()
    body.add_argument(
        "--body-file",
        dest="body_file",
        metavar="PATH",
        help='Markdown body file replacing the skeleton ("-" = stdin).',
    )
    body.add_argument(
        "--body-stdin",
        dest="body_stdin",
        action="store_true",
        help="Read the body from stdin (replaces the skeleton sections).",
    )
    new.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print the note and write nothing.",
    )
    new.add_argument(
        "--json", dest="json", action="store_true", help="Emit one JSON object on stdout."
    )
    new.set_defaults(func=cmd_issue_new)
    return new


def _read_body(args) -> str:
    wf = _wf()
    if args.body_stdin:
        text = sys.stdin.read()
    else:
        if args.body_file == "-":
            text = sys.stdin.read()
        else:
            try:
                text = Path(args.body_file).read_text(encoding="utf-8")
            except OSError as exc:
                wf.die(f"cannot read --body-file {args.body_file}: {exc}", 2)
            except UnicodeDecodeError as exc:
                wf.die(f"--body-file {args.body_file} is not UTF-8: {exc}", 2)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized.strip():
        wf.die("body is empty; refusing to create a note without content", 2)
    return normalized


def cmd_issue_new(args) -> int:
    wf = _wf()
    profile = wf.get_profile()
    issues = profile["issues"]
    layout = issues["layout"]
    project = profile["project"]
    vault = Path(issues["root"])

    repo = (args.repo or "").strip() or None
    if layout == "nested":
        if not repo:
            wf.die("--repo is required for the nested issues layout", 2)
        base = vault / repo
        if not base.is_dir():
            wf.die(f"unknown repo directory: {base}", 2)
        allowed = list(issues.get("repo_dirs") or ())
        if allowed and repo not in allowed:
            wf.die(
                f"repo {repo!r} is not in issues.repo_dirs; allowed: {', '.join(allowed)}",
                2,
            )
    else:
        if repo:
            wf.die("--repo is only valid for the nested issues layout", 2)
        base = vault

    title = _one_line(args.title)
    if not title:
        wf.die("--title must not be empty", 2)
    summary = _one_line(args.summary) or title
    component = _one_line(args.component)
    repro_commit = _one_line(args.repro_commit)

    epic = _one_line(args.epic).upper() if args.epic else ""
    if epic and not EPIC_RE.fullmatch(epic):
        wf.die(f"invalid --epic {args.epic!r}; expected e.g. IDEA-012", 2)

    branch = args.branch
    if branch is None:
        branch = "main"
        if repo:
            declared = wf.declared_base(profile, repo)
            if declared:
                branch = declared.split("@", 1)[0].strip() or "main"
    branch = _one_line(branch)

    tags: list[str] = ["projects", project] if layout == "flat" else [project, repo]
    if epic:
        tags.append(epic.lower())
    tags.append(KIND_TAG[args.kind])
    seen = {tag.lower() for tag in tags}
    for raw_tag in args.tag or ():
        clean = _one_line(raw_tag)
        if not clean or re.search(r"\s", clean) or "[" in clean or "]" in clean:
            wf.die(
                f"invalid --tag {raw_tag!r}: use one token without whitespace or brackets",
                2,
            )
        if clean.lower() in seen:
            continue
        seen.add(clean.lower())
        tags.append(clean)

    prefix = KIND_PREFIX[args.kind]
    slug = _sanitize_slug(title)
    if not slug:
        wf.die(f"cannot derive a filename from --title {args.title!r}", 2)
    issue_id = _allocate(profile, prefix, base)
    folder = base / ("ideas" if args.kind == "idea" else "bugs")
    path = folder / f"{issue_id} — {slug}.md"

    if args.body_file is not None or args.body_stdin:
        body_lines = _read_body(args).split("\n") + [""]
    else:
        body_lines = list(IDEA_SECTIONS if args.kind == "idea" else ISSUE_SECTIONS)

    text = _render(
        {
            "id": issue_id,
            "kind": args.kind,
            "severity": args.severity,
            "scope_key": "project" if layout == "flat" else "repo",
            "scope_value": project if layout == "flat" else repo,
            "branch": branch,
            "component": component,
            "repro_commit": repro_commit,
            "epic": epic,
            "title": title,
            "summary": summary,
            "tags": tags,
            "body_lines": body_lines,
        }
    )

    if issues.get("forbid_wikilinks") is True:
        line_number = _find_wikilink(text)
        if line_number is not None:
            wf.die(
                f"L{line_number}: `[[...]]` wikilink (issues.forbid_wikilinks is true)",
                2,
            )

    payload = {
        "id": issue_id,
        "kind": args.kind,
        "path": str(path),
        "project": project,
        "repo": repo,
        "dry_run": bool(args.dry_run),
        "bytes": len(text.encode("utf-8")),
    }

    if args.dry_run:
        if args.json:
            payload["content"] = text
            print(json.dumps(payload, sort_keys=True))
        else:
            print(f"DRY-RUN {issue_id} {path}")
            print()
            print(text, end="")
        return 0

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    except FileExistsError:
        wf.die(f"refusing to overwrite existing note: {path}", 1)
    except OSError as exc:
        wf.die(f"cannot write {path}: {exc}", 1)

    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"CREATED {issue_id} {path}")
    return 0
