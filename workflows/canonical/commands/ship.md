---
name: ship
description: Author a feature/bug brief, then implement it in an isolated worktree and merge locally on operator approval
entrypoint_role: shipper
---

Run the feature-brief → implementation workflow for: {{ARGUMENTS}}

If `{{ARGUMENTS}}` is empty, ask for the item ID or feature reference first.

0. **Phase 0 — Resolve the project profile.** Run
   `{{WF_CMD}} preflight --items "<ID>" --repo "<repo>"`
   and bind the Shared Contract variables from its lines (`BOARD`,
   `WORKTREES`, `ISSUES`, `BRIEFS`, `ARCHIVE`, `CLOSEOUT`) — see
   `agents/lead.md` § Profile resolution. Exit code `2` means the profile is
   missing or invalid: stop and ask instead of guessing paths. The lint gate is
   the one named in the **target repo's** `AGENTS.md`.
   SCOPE MISMATCH — stop and ask if the target repo is neither the workspace root nor listed in `repos`, or if any write path falls outside the resolved profile's briefs/issues roots; never fall back to another project's vault.
1. Check `$BOARD check --items <ID> --repo <repo>` so you never
   collide with an active `/team` batch or another `/ship` run. Register the run
   with `$BOARD register --kind ship --repo <repo> --base "<branch>@<sha>" --items "<ID>"`,
   capture the auto-generated `<batch>` (`ship-YYYYMMDD-HHMM`) from that register
   output line, print the URL from plain `$BOARD serve` once, and keep the board
   updated through briefing → implementation → review → merge → `--done`.
2. Author the brief with `feature-brief` (Phases 1–3; writes to
   `<BRIEFS_DIR>/<ID>.md` and ensures the one-note-per-issue record exists at
   `<ISSUES_ROOT>/<repo>/{bugs,ideas}/<ID> — <topic>.md` for
   `<ISSUES_LAYOUT>: nested`, or `<ISSUES_ROOT>/{bugs,ideas}/<ID> — <topic>.md`
   for `flat`). Use `feature-brief-local` only when explicitly writing briefs
   inside a repo. Ask only genuine design-fork questions; do not ask for facts
   you can research.
3. Isolate implementation. Before launching `implementer`, create one worktree
   from the pinned base:
   `{{WF_CMD}} worktree add <batch> <repo> <ID> <base-sha> --lane A`,
   then bind its `WORKTREE:` and `BRANCH:` lines. If Phase 0 printed
   `WORKTREES: (unset)`, stop and ask the operator to configure
   `worktrees.root` — never fall back to the primary checkout. Hand the written
   brief (or a `BRIEF: direct` inline spec if Scope Triage chose direct
   implementation) to the `implementer` subagent with `<worktree>` as the only
   checkout, `<branch>`, `{{WF_CMD}} gate <repo> --at <worktree>`, and the
   target repo's `AGENTS.md` gate commands. That phase is autonomous, so the
   handoff must be self-contained.
4. Run `reviewer` on `<base-sha>..HEAD` inside `<worktree>`, never in the
   primary checkout. If `VERDICT: NEEDS-FIX`, leave the worktree, branch, and
   brief in place and stop and report.
5. **Operator merge gate (only after `VERDICT: PASS`).** Pause and ask once with
   {{ASK_SINGLE}}:
   - **`Merge into <base-branch>, archive brief & prune the worktree/branch`**
     (recommended only on `VERDICT: PASS`)
   - **`Keep worktree, branch & brief for manual review`**
   On approval run
   `{{WF_CMD}} worktree merge-base <batch> <repo> <base-branch> <base-sha> --source <branch>`;
   on any refusal (dirty tree, moved `<base-branch>`, wrong branch) stop and
   report. On success archive the brief when one was written (move it from
   `<BRIEFS_DIR>/` to `<BRIEFS_ARCHIVE>/`, never delete it), run
   `{{WF_CMD}} worktree prune <batch> --repo <repo> --into <base-branch>`, then
   mark the board `--done`. On decline or refusal keep the worktree, branch, and
   brief, leave the run not done, and stop and report.
6. Report: brief path (and archive path), files changed, lint/test results,
   local commit hash, review verdict, merge/prune outcome, and deviations.

Commit locally only, inside `<worktree>`. Do not push and do not open a PR. All
brief, issue-note, and archive paths come from the resolved project profile —
never substitute another project's vault.

Hard rules: never edit or commit in the primary checkout; never merge into
`<base-branch>` or prune without explicit operator approval; never prune an
unmerged branch; never push and never open a PR.
