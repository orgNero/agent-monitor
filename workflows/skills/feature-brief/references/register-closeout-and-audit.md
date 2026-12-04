# Issue Close-Out & Phase 4 Audit Runbook

Canonical instructions for closing issues (`Issue Note Update`) and auditing returning commits (**Mode B / Phase 4**). Resolve paths from `.team-status/project.json` (`issues.*`, `briefs.*`, `closeout.adapter`) or from the project's `AGENTS.md` when unprofiled.

> [!NOTE] Scope Boundary
> Active issues live as one note per issue under `<issues_root>` (`nested` or `flat`; see [external-repo-notes.md](./external-repo-notes.md)) and are indexed from their frontmatter.
> - **Frozen legacy registers/archives:** never add rows to the archives named by the project's `AGENTS.md` or `<issues_root>/.agents/rules/`.
> - **In-repo registers:** synced by the operator outside the brief — never edit them here (exception: user-facing docs handled per the touched repo's `AGENTS.md`).

---

## 1. Locate the Issue Note

Always run the profile-resolved command:

```bash
python3 scripts/register_locate.py <ID> --project-json <workspace>/.team-status/project.json
python3 scripts/register_locate.py <ID> --vault-root "$ISSUES_ROOT" --layout "$ISSUES_LAYOUT" [--state-field <field> --open-states <states>]
```

This prints the exact note path(s) (including multi-repo slices), current frontmatter, and active/archived brief paths under `<briefs_dir>`. For an `issues.adapter` other than `obsidian-frontmatter`, use that adapter's documented lookup. Follow the project's issue rules (`<issues_root>/.agents/rules/` when present): dedup check, bump `updated: YYYY-MM-DD HH:mm`, and keep zero `[[...]]` only when project policy is export-ready.

---

## 2. Phase 4: Audit Diff Against Brief Invariants (Fallback / Re-Audit)

Use this when a commit arrives without an issue close-out, or when the operator asks to re-audit a close-out the coding agent already wrote.

1. Run `git show <commit_hash> -p` in the repository.
2. Verify the **project invariants** cited in the brief and the repo's `AGENTS.md` — no project-specific hardcoding or contract violations.
3. Verify **test integrity**: no relaxed existing assertions; tests stay offline when the project requires it.
4. Verify **docstrings & scope**: existing docstrings preserved; commit touches only files listed in `Target Files to Modify` (any extra file must be justified in `Report Back`, otherwise flag as a scope violation). Issue-note edits outside the repo are expected.
5. Verify the **repo lint gate** documented in `<repo_path>/AGENTS.md` passes on the committed state.
6. Verify clean git status (`git status -s`) and confirm **no push occurred**.

---

## 3. Canonical Issue Close-Out Steps

Close-out is driven by `issues.adapter` and `closeout.adapter` from the profile. For `closeout.adapter: register-sync`, the operator syncs in-repo registers after your frontmatter update; do not edit those registers yourself. For other adapters, follow their documented steps.

If the coding agent already ran `Issue Note Update`, verify each item below and fix only what is wrong or missing.

1. **YAML Frontmatter** in the issue note (keep the file in place — never move or delete it):
   - Set `state: resolved` (or `wontfix` / `superseded` if applicable).
   - Set `branch: <branch>` and `fix_commit: <short_hash>`.
   - Bump `updated: YYYY-MM-DD HH:mm`.
2. **Body — Resolution & Verification section:**
   - Update the header `Severity / State` line to match (`Resolved (<repo> @ <branch> · commit \`<short_hash>\`, YYYY-MM-DD)`).
   - Replace any planned hypothesis with the **shipped mechanism** (symbols/files changed) + **exact test & lint counts** from `Report Back` + offline replay output (never invent counts).
   - Log brief health metrics for code-only fixes: brief length (lines), extra files opened beyond the must-read list, and edit→test cycles.
   - Keep zero `[[...]]` Obsidian wikilinks only when project policy is export-ready.
3. **Brief archiving:** once resolved and verified, move `<briefs_dir>/<ID>*.md` to `<archive_dir>/`; never delete briefs.

---

## 4. Audit Completion Checklist

- [ ] Commit audited against the brief's invariants and the repo's `AGENTS.md`; any scope mismatch flagged.
- [ ] Issue note frontmatter updated in place: `state: resolved`, `branch:`, `fix_commit:`, `updated:`.
- [ ] Shipped mechanism, commit hash, and exact test/lint/replay results recorded in body.
- [ ] No frozen archive or in-repo register edited by hand.
- [ ] Brief moved to `<archive_dir>/` (if fully closed across all repo slices).
- [ ] Final reply lists every note changed and what was written.
