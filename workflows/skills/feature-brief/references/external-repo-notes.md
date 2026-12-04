# Issue & Idea Note Standard (profile-driven)

Every bug (`kind: bug`), documentation/test drift (`kind: drift`), or feature idea (`kind: idea`) lives as **one self-contained Markdown note** under the project's issue root:

- Resolve `<issues_root>`, the layout, and the adapter from `.team-status/project.json` (`issues.root`, `issues.layout`, `issues.adapter`) or from the project's `AGENTS.md` when unprofiled.
- `nested`: `<issues_root>/<repo>/{bugs,ideas}/<ID> — <topic>.md`
- `flat`: `<issues_root>/{bugs,ideas}/<ID> — <topic>.md`

**Adapter:** for `issues.adapter: obsidian-frontmatter`, locate notes with `register_locate.py <ID> --vault-root "$ISSUES_ROOT" --layout "$ISSUES_LAYOUT"`; for any other `issues.adapter`, follow that adapter's documented lookup. The configured issue index updates live from YAML frontmatter — do not maintain manual master tables or move files into resolved folders; files stay at their permanent path so links never break.

## Policy Guards

Frozen legacy archives, read-only repos, and export-ready/zero-wikilink rules come from the project's `AGENTS.md` and `<issues_root>/.agents/rules/`. Apply them as stated there; do not import another project's guards.

> [!CAUTION] Export-Ready Link Rule (when project policy requires it)
> When the project's issue-note policy is export-ready, operators export notes directly to external stakeholders. Inside the issue note, **strictly forbid `[[...]]` Obsidian wikilinks**. Use standard GitHub Flavored Markdown, explicit code spans, and intra-document section anchors (`#1-observation--evidence`).

## Multi-Repo Issues

When one issue spans multiple repositories, create one note per touched repo under each repo's `{bugs,ideas}/` sharing the same `id:` with each repo's own `repo:`, `branch:`, `component:`, and `fix_commit:`.

## Required YAML Frontmatter

```yaml
---
id: <BUG-NNN | EX-IDEA-NNN>
kind: bug                     # bug | drift | idea
state: open                   # open | in-progress | deferred | resolved | wontfix | superseded
severity: medium              # critical | high | medium | low
repo: <repo>                  # exact repo directory name
branch: <branch>
component: "<file or subsystem>"
repro_commit: <base_sha>
fix_commit:
legacy_id:                    # optional (omit if none)
summary: "Concise one-line symptom or goal"
created: YYYY-MM-DD HH:mm
updated: YYYY-MM-DD HH:mm
tags:
  - <repo>
  - bug-tracker               # or doc-drift / feature-tracker
cssclasses:
  - mermaid-100
---
```

The project's `AGENTS.md` is authoritative when it differs from this baseline.

## Required Body Structure

Keep prose lean and symbol-anchored (prefer symbol names and commits over brittle line numbers):

- **Header:**
  - `# <ID> — <Title>`
  - Metadata bullets: Implementation brief (`<briefs_dir>/<ID>.md`, omitted for read-only repos), Repository / Branch / Commits, Component, Severity / State.
  - `> [!SUMMARY] One-Sentence Technical Summary` callout.
- `## 1. Observation & Evidence` — exact run/test evidence, error/drop/gate codes, and verbatim payloads/quotes in fenced code blocks.
- `## 2. Root Cause Analysis` — exact file paths, symbol names, and mechanics in `<repo_path>`.
- `## 3. Solution & Cross-Repo Boundary` — architectural fix (and cross-repo sequencing if applicable).
- `## 4. Verification & Resolution` — offline repro/falsification command (`<test_cmd>`); updated on close-out with shipped mechanism, commit hash, exact test counts, and replay outcome.
- *(Optional for supervisor-facing deep dives)* `## 5. Supervisor Orientation & Executive Takeaway`.
