# Issue & Idea Note Standard (Export-Ready, All example Repos)

Every bug (`kind: bug`), documentation/test drift (`kind: drift`), or feature idea (`kind: idea`) across all example repositories (`repo-pipeline`, `repo-models`, `repo-readonly`, `repo-engine`, `repo-parser`, `repo-utils`) lives as **one self-contained Markdown note**:

- Bugs & drift: `<issues_root>/<repo-name>/bugs/<ID> — <short topic>.md`
- Feature ideas: `<issues_root>/<repo-name>/ideas/<ID> — <short topic>.md`

Obsidian's global `<issues_root>/Issues.base` and per-repo `<issues_root>/<repo-name>/Issues.base` index these notes live from YAML frontmatter. **Do not maintain manual master tables or move files into resolved folders** — files stay at their permanent path so links never break.

> [!CAUTION] `repo-readonly` Is Documentation-Only (DO NOT MODIFY)
> `/path/to/workspace/repo-readonly` is **read-only / never modified** by briefs from this skill. For bugs or shortcomings in `repo-readonly`, document the evidence, root cause, and suggested upstream fix **only** in `<issues_root>/repo-readonly/bugs/<ID> — <topic>.md` (omit any `Implementation brief:` pointer to a scrubber brief, or point only to downstream handling if a separate `repo-pipeline` brief exists).

> [!CAUTION] Export-Ready Link Rule (Zero Obsidian Wikilinks)
> Operators export issue notes directly to supervisors and external stakeholders. Inside `<repo-name>/{bugs,ideas}/<ID> — <topic>.md`, **strictly forbid `[[...]]` Obsidian wikilinks**. Use standard GitHub Flavored Markdown, explicit code spans, and intra-document section anchors (`#1-observation--evidence`).

## Multi-Repo Issues

When one issue spans multiple repositories (e.g. `BUG-101`, `BUG-113`), create one note per touched repo under each `<repo-name>/{bugs,ideas}/` sharing the same `id:` with each repo's own `repo:`, `branch:`, `component:`, and `fix_commit:`. Both repo slices appear cleanly in `Issues.base` and `register_locate.py <ID>`.

## Required YAML Frontmatter

```yaml
---
id: BUG-158
kind: bug                     # bug | drift | idea
state: open                   # open | in-progress | deferred | resolved | wontfix | superseded
severity: medium              # critical | high | medium | low
repo: repo-engine     # exact repo directory name
branch: experimental/b80-sprint3-fixes
component: "module.py / subsystem"
repro_commit: e67964ec
fix_commit:
legacy_id:                    # optional (omit if none, e.g. TD-007)
summary: "Concise one-line symptom or goal"
created: YYYY-MM-DD HH:mm
updated: YYYY-MM-DD HH:mm
tags:
  - example
  - <repo-name>
  - bug-tracker               # or doc-drift / feature-tracker
cssclasses:
  - mermaid-100
---
```

## Required Body Structure

Keep prose lean and symbol-anchored (prefer symbol names and commits over brittle line numbers):

- **Header:**
  - `# <ID> — <Title>`
  - Metadata bullets: Implementation brief (`prompts/<ID>.md`, omitted for `repo-readonly`), Repository / Branch / Commits, Component, Severity / State.
  - `> [!SUMMARY] One-Sentence Technical Summary` callout.
- `## 1. Observation & Evidence` — exact run/test evidence, drop/gate codes, and verbatim payloads/quotes in fenced code blocks.
- `## 2. Root Cause Analysis` — exact file paths, symbol names, and mechanics in `<repo-name>`.
- `## 3. Solution & Cross-Repo Boundary` — architectural fix (and cross-repo sequencing if applicable).
- `## 4. Verification & Resolution` — offline repro/falsification command; updated on close-out with shipped mechanism, commit hash, exact pytest counts, and replay outcome.
- *(Optional for supervisor-facing external-repo deep dives)* `## 5. Supervisor Orientation & Executive Takeaway`.
