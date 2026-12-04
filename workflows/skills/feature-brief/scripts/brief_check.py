#!/usr/bin/env python3
"""Deterministic one-shot lint for an implementation brief.

Reports every problem in one run so the brief-writer fixes them in a single edit
pass instead of looping on `wc -c` / `grep` / re-reads (each loop step re-reads
the whole research context; see batch 20261203-1042, ~50% of brief tokens).

Usage:
    brief_check.py <brief.md> [--kind auto|mini|full] [--wikilinks error|warn|off]

Exit codes: 0 = no ERROR (WARNs allowed, report them under RISKS), 1 = ERROR(s), 2 = usage.

Budgets (bytes): mini 2 KB; full 12 KB + 4 KB per extra `## Slice N` section.
Over budget is a WARN (report it, do not micro-trim). Only a brief over 1.25x the
*full* budget is an ERROR -- a mini-template brief that grew is a WARN, never a trim loop.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

KB = 1024
MINI_BUDGET = 2 * KB
FULL_BUDGET = 12 * KB
SLICE_EXTRA = 4 * KB
HARD_FACTOR = 1.25
MUST_READ_CAP = 6
CODE_FENCE_MAX_LINES = 12

SLICE_RE = re.compile(r"^##\s+Slice\s+\d+\b", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
PLACEHOLDER_RE = re.compile(r"\b(TODO|TBD|FIXME)\b|YYYY-MM-DD")
PATH_RE = re.compile(
    r"`([\w./-]+\.(?:"
    r"py|ya?ml|json|md|toml|sql|tsx|ts|js|sh|cfg|ini|txt|"
    r"java|scala|swift|proto|kts|lua|ps1|php|exs|cpp|cxx|hpp|"
    r"rb|cs|fs|go|kt|pl|rs|tf|ex|cc|h|c"
    r"))(?:[:`])"
)
LINE_REF_RE = re.compile(r"(:L\d+|\bL\d+\b|\blines?\s+\d+|:\d+(?:-\d+)?\b)")
TARGET_RE = re.compile(r"target files|^files$", re.IGNORECASE)
READONLY_RE = re.compile(r"read-only reference", re.IGNORECASE)
TEST_RE = re.compile(r"test|acceptance|verification", re.IGNORECASE)


@dataclass
class Section:
    level: int
    title: str
    start: int  # 1-based line of heading
    lines: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warns: list[str] = field(default_factory=list)

    def err(self, rule: str, msg: str) -> None:
        self.errors.append(f"ERROR {rule}: {msg}")

    def warn(self, rule: str, msg: str) -> None:
        self.warns.append(f"WARN  {rule}: {msg}")


def parse_sections(lines: list[str]) -> list[Section]:
    sections: list[Section] = [Section(0, "<preamble>", 0)]
    in_fence = False
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else HEADING_RE.match(line)
        if m:
            sections.append(Section(len(m.group(1)), m.group(2).strip(), i))
        else:
            sections[-1].lines.append((i, line))
    return sections


def check_frontmatter(lines: list[str], rep: Report) -> None:
    if not lines or lines[0].strip() != "---":
        rep.err("frontmatter", "brief must start with YAML frontmatter (`---`)")
        return
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        rep.err("frontmatter", "unterminated YAML frontmatter")
        return
    block = "\n".join(lines[1:end])
    for key in ("created", "updated"):
        if not re.search(rf"^{key}:\s*\d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}}\s*$", block, re.MULTILINE):
            rep.err("frontmatter", f"missing or malformed `{key}: YYYY-MM-DD HH:mm`")


def check_fences(lines: list[str], rep: Report) -> None:
    start = None
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            if start is None:
                start = i
            else:
                n = i - start - 1
                if n > CODE_FENCE_MAX_LINES:
                    rep.warn(
                        "code-paste",
                        f"L{start}: {n}-line code block; cite `path:symbol():Lx-Ly` + delta instead",
                    )
                start = None
    if start is not None:
        rep.err("fence", f"L{start}: unclosed code fence")


def scope_groups(sections: list[Section]) -> list[tuple[str, list[Section]]]:
    """Split sections into per-slice groups (or one group for an unsliced brief)."""
    slice_idx = [i for i, s in enumerate(sections) if s.level == 2 and SLICE_RE.match("## " + s.title)]
    if not slice_idx:
        return [("brief", sections)]
    groups = []
    for n, i in enumerate(slice_idx):
        j = next((k for k in range(i + 1, len(sections)) if sections[k].level <= 2), len(sections))
        groups.append((sections[i].title.split("—")[0].strip() or f"Slice {n + 1}", sections[i:j]))
    return groups


def check_scope(name: str, group: list[Section], rep: Report, whole: list[Section]) -> None:
    targets = [s for s in group if TARGET_RE.search(s.title)]
    tests = [s for s in group if TEST_RE.search(s.title)]
    if not targets:
        rep.err("sections", f"{name}: no `Target Files to Modify` (or mini `## Files`) section")
    if not tests and not any(TEST_RE.search(s.title) for s in whole):
        rep.err("sections", f"{name}: no tests / acceptance / verification section")

    must_read: set[str] = set()
    for sec in targets:
        for ln, text in sec.lines:
            paths = PATH_RE.findall(text)
            must_read.update(paths)
            is_test = paths and re.search(r"(^|/)tests?/|test_", paths[0])
            if paths and not is_test and not LINE_REF_RE.search(text) and "new file" not in text.lower():
                rep.warn("coordinates", f"L{ln}: target `{paths[0]}` has no symbol/line range")
    for sec in group:
        if READONLY_RE.search(sec.title) and "evidence" not in sec.title.lower():
            for _, text in sec.lines:
                must_read.update(PATH_RE.findall(text))
    if len(must_read) > MUST_READ_CAP:
        rep.warn(
            "must-read",
            f"{name}: {len(must_read)} must-read files (cap {MUST_READ_CAP}); justify in one line or trim",
        )


def check(path: Path, kind: str = "auto", wikilinks: str = "error") -> tuple[Report, str]:
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    rep = Report()
    sections = parse_sections(lines)
    n_slices = sum(1 for s in sections if s.level == 2 and SLICE_RE.match("## " + s.title))

    if kind == "auto":
        is_mini_template = any(s.level == 2 and s.title.lower().startswith("delta & decisions") for s in sections)
        kind = "mini" if is_mini_template and not n_slices else "full"
    full_budget = FULL_BUDGET + SLICE_EXTRA * max(n_slices - 1, 0)
    budget = MINI_BUDGET if kind == "mini" else full_budget
    size = len(raw)
    if size > full_budget * HARD_FACTOR:
        rep.err(
            "size",
            f"{size / KB:.1f} KB > hard cap {full_budget * HARD_FACTOR / KB:.1f} KB (slices={n_slices}); "
            "cut pasted code/logs/artifact dumps in ONE edit pass",
        )
    elif size > budget:
        rep.warn("size", f"{size / KB:.1f} KB > {kind} budget {budget / KB:.1f} KB; report under RISKS, do not micro-trim")

    check_frontmatter(lines, rep)

    in_fence = False
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        prose = re.sub(r"`[^`]*`", "", line)
        if not in_fence:
            if "[[" in prose and wikilinks != "off":
                message = f"L{i}: `[[...]]` wikilink (briefs stay export-ready)"
                if wikilinks == "warn":
                    rep.warn("wikilink", message)
                else:
                    rep.err("wikilink", message)
            m = PLACEHOLDER_RE.search(prose)
            if m and not line.lstrip().startswith(("created:", "updated:")):
                rep.err("placeholder", f"L{i}: unresolved `{m.group(0)}`")

    check_fences(lines, rep)
    for name, group in scope_groups(sections):
        check_scope(name, group, rep, sections)

    summary = (
        f"BRIEF_CHECK {'FAIL' if rep.errors else 'PASS'} size={size / KB:.1f}KB budget={budget / KB:.1f}KB "
        f"kind={kind} slices={n_slices} errors={len(rep.errors)} warns={len(rep.warns)}"
    )
    return rep, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("brief", type=Path)
    ap.add_argument("--kind", choices=("auto", "mini", "full"), default="auto")
    ap.add_argument("--wikilinks", choices=("error", "warn", "off"), default="error")
    a = ap.parse_args(argv)
    if not a.brief.is_file():
        print(f"BRIEF_CHECK FAIL: not a file: {a.brief}", file=sys.stderr)
        return 2
    rep, summary = check(a.brief, a.kind, a.wikilinks)
    print(summary)
    for line in rep.errors + rep.warns:
        print(f"  {line}")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
