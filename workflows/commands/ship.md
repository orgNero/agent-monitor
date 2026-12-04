---
description: Author a feature/bug brief, then implement and commit it locally
agent: shipper
---

Run the feature-brief → implementation workflow for: $ARGUMENTS

If `$ARGUMENTS` is empty, ask for the BUG/EX-IDEA/feature reference first.

0. **Phase 0 — Resolve the project profile.** Run
   `<workspace>/.team-status/board project --json` and take `issues.root`,
   `issues.layout`, `briefs.dir`, `archive_dir`, `closeout.adapter`, and `repos`
   from it. Exit code `2` means the profile is missing or invalid. The only
   fallback is the named one: a **example workspace** whose cwd is under
   `/path/to/workspace` **and** which has no `.team-status/project.json`
   uses the example board and vault. Anywhere else, stop and ask instead of
   guessing paths. The lint gate is the one named in the **target repo's**
   `AGENTS.md`.
   SCOPE MISMATCH — stop and ask if the target repo is neither the workspace root nor listed in `repos`, or if any write path falls outside the resolved profile's briefs/issues roots; never fall back to another project's vault.
1. Check `.team-status/board check --items <ID> --repo <repo>` so you never
   collide with an active `/team` batch or another `/ship` run. Register the run
   with `.team-status/board register --kind ship --repo <repo> --base "<branch>@<sha>" --items "<ID>"`,
   print the URL from plain `.team-status/board serve` once, and keep the board
   updated through briefing → implementation → review → `--done`.
2. Author the brief with `feature-brief` (Phases 1–3; writes to
   `<briefs.dir>/<ID>.md` and ensures the one-note-per-issue record exists at
   `<issues.root>/<repo>/{bugs,ideas}/<ID> — <topic>.md` for
   `issues.layout: nested`, or `<issues.root>/{bugs,ideas}/<ID> — <topic>.md`
   for `flat`). Use `feature-brief-local` only when explicitly writing briefs
   inside a repo. Ask only genuine design-fork questions; do not ask for facts
   you can research.
3. Hand the written brief (or a `BRIEF: direct` inline spec if Scope Triage
   chose direct implementation) to the `implementer` subagent. That phase is
   autonomous, so the handoff must be self-contained — include the target
   repo's `AGENTS.md` lint gate and test command.
4. Run `reviewer` on the resulting local commit. If `VERDICT: PASS` and a brief
   file was written in `<briefs.dir>/`, move it to `archive_dir` (never delete
   it; leave it in `<briefs.dir>/` if review returned `NEEDS-FIX` or
   implementation blocked). Report: brief path (and archive path), files
   changed, lint/test results, local commit hash, review verdict, and
   deviations.

Commit locally only. Do not push and do not open a PR. All brief, issue-note,
and archive paths come from the resolved project profile — never substitute
another project's vault.
