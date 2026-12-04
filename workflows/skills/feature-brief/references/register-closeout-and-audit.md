# Issue Close-Out & Phase 4 Audit Runbook

Canonical instructions for closing issues in Obsidian (`Issue Note Update`) and auditing returning commits (**Mode B / Phase 4**).

> [!NOTE] Scope Boundary
> Active issues live as one note per issue under `<issues_root>/<repo>/{bugs,ideas}/<ID> — <topic>.md` and are indexed automatically by `<issues_root>/Issues.base` (and `<issues_root>/<repo>/Issues.base`).
> - **Legacy archives are frozen:** do **not** add rows to `legacy-archive/05 — Bugs & post-mortems.md`, `Bugs — Resolved*.md`, `Backlog.md`, `legacy_extract - backlog.md`, or `repo-utils/archive/Legacy harness — Bug registry.md`.
> - **In-repo docs** (such as `repo-pipeline/docs/in-process/BUGS_AND_POST_MORTEMS.md`) are synced manually by the human operator in a separate pre-push pass — never edit them here. (Exception: user-facing code/CLI docs in the touched repo follow that repo's `AGENTS.md`.)

---

## 1. Locate the Issue Note

Always run:

```bash
python3 scripts/register_locate.py <ID>
```

This prints the exact `<issues_root>/<repo>/{bugs,ideas}/<ID> — <topic>.md` path(s) (including multi-repo slices), current frontmatter metadata, and active/archived brief paths under `<issues_root>/prompts/`. Follow `<issues_root>/.agents/rules/vault-sync.md` (dedup check, `updated: YYYY-MM-DD HH:mm`, zero `[[...]]` inside issue notes, never touch `journal/`).

---

## 2. Phase 4: Audit Diff Against Brief Invariants (Fallback / Re-Audit)

Use this when a commit arrives without an issue close-out, or when the operator asks to re-audit a close-out the coding agent already wrote.

1. Run `git show <commit_hash> -p` in the repository.
2. Verify **domain-generality**: no agreement/contract/company-specific hardcoding.
3. Verify **test integrity**: no relaxed existing assertions; offline-only.
4. Verify **docstrings & scope**: existing docstrings preserved; commit touches only files listed in `Target Files to Modify` (any extra file must be justified in `Report Back`, otherwise flag as a scope violation). Issue-note edits in Obsidian outside the repo are expected.
5. Verify **CI checks**: confirm the target repo's offline CI checks (per `/path/to/workspace/AGENTS.md` and `.github/workflows/`) pass on the committed state.
6. Verify clean git status (`git status -s`) and confirm **no push occurred**.

---

## 3. Canonical Issue Close-Out Steps

If the coding agent already ran `Issue Note Update`, verify each item below and fix only what is wrong or missing.

1. **YAML Frontmatter** in `<issues_root>/<repo>/{bugs,ideas}/<ID> — <topic>.md` (keep the file in place — never move it to another folder):
   - Set `state: resolved` (or `wontfix` / `superseded` if applicable).
   - Set `branch: <branch>` and `fix_commit: <short_hash>`.
   - Bump `updated: YYYY-MM-DD HH:mm`.
2. **Body — Resolution & Verification section:**
   - Update the header `Severity / State` line to match (`Resolved (<repo> @ <branch> · commit \`<hash>\`, YYYY-MM-DD)`).
   - Replace any planned hypothesis with the **shipped mechanism** (symbols/files changed) + **exact pytest & CI counts** from `Report Back` + offline replay output (never invent counts).
   - Log brief health metrics for code-only fixes: brief length (lines), extra files opened beyond the must-read list, and edit→test cycles.
   - Keep **strictly zero `[[...]]` Obsidian wikilinks** inside the note (export-ready rule).
3. **Optional companion notes (only when applicable):**
   - `legacy-archive/04 — Empirical evidence.md` — update **only** if the fix changes a recorded live measurement; otherwise leave unchanged and state why.
   - `legacy-archive/Post-mortems & Run Chronology.md` — append a row **only** when the fix corresponds to a new extraction/benchmark run.
4. **Brief archiving:**
   - Once resolved and verified, move `<issues_root>/prompts/<ID>*.md` to `<issues_root>/prompts/_archive/`.

---

## 4. Audit Completion Checklist

- [ ] Commit audited against brief invariants; any scope mismatch flagged.
- [ ] Issue note frontmatter updated in place: `state: resolved`, `branch:`, `fix_commit:`, `updated:`.
- [ ] Shipped mechanism, commit hash, and exact pytest/CI/replay results recorded in body (zero `[[...]]` wikilinks).
- [ ] `04 — Empirical evidence.md` updated or explicitly declared unaffected.
- [ ] Brief moved to `<issues_root>/prompts/_archive/` (if fully closed across all repo slices).
- [ ] Final reply lists every note changed and what was written.
