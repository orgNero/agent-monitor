---
name: team
description: Brief a batch of ready backlog items in parallel, implement each in its own worktree, and assemble a review branch
entrypoint_role: lead
---

Run the team workflow. `{{ARGUMENTS}}` optionally narrows the intake to specific
IDs, a repo, or a status.

Start with Phase 0 only: run `{{WF_CMD}} preflight` (add
`--items`/`--repo` when `{{ARGUMENTS}}` narrows the intake), bind `$BOARD` from its
`BOARD:` line, take `OPEN-ITEMS:` as the intake listing and
`CLAIMS:`/`CLAIMS-EXIT:` as the active-claim check to
exclude any item IDs already claimed by another active team (flagging any
same-repo overlap), map file overlaps (flat vs chained vs 2-level pair-merge),
split every cross-repo item into one repo-sliced lane per repo (one shared
brief, one fresh implementer per slice),
verify partition coverage deterministically with `register_locate.py
--check-partition` when IDs/ranges are scoped, propose a batch (listing any
overflow under `Deferred`), and ask me to select items. Treat a `wf preflight`
exit of `2` as fail-closed: stop and ask. Do not brief or implement anything
until I have answered.

Initialize the batch (`$BOARD init`) before starting the board (`$BOARD serve` —
never `--restart` while other teams may be running), print the board URL once in
chat immediately, open it once in the app browser if available, and put all
progress there. Chat carries no progress: one line ≤15 words per child report at
most, plus the initial board URL, forks, and the final report.

After my selection, run Phases 1–4 autonomously, pipelining Phase 1 → Phase 2
per lane with no phase barrier (start each lane's worktree and `implementer` as
soon as its brief is `READY` or `BRIEF: direct`, under independent caps of 4
concurrent `brief-writer`s and 4 concurrent `implementer`s; use board state
`w`/`brief-ready` — never `d` — if a finished brief must wait for an
implementer slot). Relay only genuine design-fork questions and Scope Triage
choices; do not ask me for facts you can research.
In Phase 4, `register-sync` updates each merged item's issue note in place (per
the profile's `issues.adapter` / `closeout.adapter`) and moves completed briefs
from `<BRIEFS_DIR>` to `<BRIEFS_ARCHIVE>` (never deleting them; failed/blocked
briefs stay in `<BRIEFS_DIR>`).

Finish with the consolidated table, the review branch per repo, and the exact
merge command back into the base branch, then ask one closing question to choose
whether to merge locally into the base branch and/or prune this batch's
worktrees (or leave everything as-is). Never push, and never merge into the base
branch or prune worktrees without explicit approval.
