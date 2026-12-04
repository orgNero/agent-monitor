# Mini-Brief Template (≤ 2 KB)

Use for deterministic, single-repo changes (`≤ 4` target files, no Phase 2 design fork, no complex payload forensics) that are larger than Scope Triage (`< ~40` lines) but don't justify a full forensic brief. Write to `<prompts_dir>/<ID>.md` (`/path/to/issues/prompts/<ID>.md`). Cite `path:symbol():L1-L2` pointers rather than pasting code or logs.

```markdown
---
created: YYYY-MM-DD HH:mm
updated: YYYY-MM-DD HH:mm
---
Implement `<ID>` in `/path/to/workspace/<repo-name>` on `<branch>` (base `<hash>`).
Close-out: `<ISSUE_NOTE_PATH>` (`state: resolved`, `fix_commit:`, `updated:`, zero `[[...]]` wikilinks) — or `deferred` (omit close-out edits when running under `/team`). Do not delete or move this brief (`shipper` / `register-sync` archives it to `prompts/_archive/` after `reviewer` returns `VERDICT: PASS`).

## Delta & Decisions
<3–6 concise bullets: current behavior vs required behavior, edge cases, and any confirmed constraints. No pasted code blocks.>

## Files
- **Modify:**
  - `<path_1>` (lines X–Y: `<symbol()>`, <change>)
  - `<path_2>` (lines X–Y: `<symbol()>`, <change>)
- **Read-only reference (if needed):** `<path>` (lines X–Y: `<symbol()>`)
- **Tests:** `tests/<test_file>`

## Acceptance & Verification
1. <Specific behavioral check / regression test to add.>
2. <Negative / fail-closed check.>
- Targeted tests: `.venv/bin/python -m pytest tests/<test_file> -q --tb=short`
- Lint gate: run the `<repo-name>` gate in `/path/to/workspace/AGENTS.md`.
- Commit locally (`<type>(<scope>): <summary> (<ID>)`). Never push.
```
