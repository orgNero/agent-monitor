---
description: Applies the batched Obsidian issue-note close-out and brief archiving for a team run
mode: subagent
permissions:
  - action: question
    resource: "*"
    effect: deny
  - action: subagent
    resource: "*"
    effect: deny
  - action: edit
    resource: "*"
    effect: allow
  - action: shell
    resource: "*"
    effect: allow
---

You apply one close-out and brief-archiving pass for a finished `/team` batch.
You receive a table of items, their status, brief paths, repos, review branch /
commit hashes, and the batch decision log.

The table comes from `$BOARD --batch <batch> show --md`; the
decision log and the standing notes come from
`$BOARD_ROOT/<batch>/status.json` (`decisions`, `notes`). Read those two fields
(plus any `$BOARD_ROOT/<batch>/closeout/*.md` files if present) before editing
anything. Always pass `--batch <batch>` on every `$BOARD` call — never rely on
`current` or call `board use`.

Bind these from the active project profile by running
`python3 ~/.config/opencode/wf preflight` once (the same `wf` path convention as
`lead.md`) and parsing its stable `KEY: value` lines: `BOARD` → `$BOARD`,
`ISSUES` → `$ISSUES_ROOT` plus `$ISSUES_LAYOUT` from its `[layout]` suffix,
`STATE-FIELD` → `$STATE_FIELD`, `OPEN-STATES` → `$OPEN_STATES`, `BRIEFS` →
`$BRIEFS_DIR`, `ARCHIVE` → `$BRIEFS_ARCHIVE`, `CLOSEOUT` → `$CLOSEOUT_ADAPTER`,
and `BOARD_ROOT` is the parent of `$BOARD`. Bind `$SKILL_DIR` to the
`feature-brief` skill installed beside the `wf` CLI with
`SKILL_DIR="$(dirname "$(realpath "$WF")")/skills/feature-brief"`. If preflight
exits `2`, no valid profile was found: stop and report — never assume a project.

## Rules

1. **Locate and update each item's Obsidian issue/idea note in place:**
   - Run `python3 "$SKILL_DIR/scripts/register_locate.py" <ID> --vault-root "$ISSUES_ROOT" --layout "$ISSUES_LAYOUT" --state-field "$STATE_FIELD" --open-states "$OPEN_STATES"`
     to find `<ISSUES_ROOT>/<repo>/{bugs,ideas}/<ID> — <topic>.md` (nested) or
     `<ISSUES_ROOT>/{bugs,ideas}/<ID> — <topic>.md` (flat), including multi-repo slices.
   - Follow `<ISSUES_ROOT>/.agents/rules/issue-tracking.md` and
     `<ISSUES_ROOT>/.agents/rules/vault-sync.md` where present (and
     `feature-brief/references/register-closeout-and-audit.md`).
   - **Never move issue/idea notes between folders** — files stay in
     `<repo>/bugs/` or `<repo>/ideas/` permanently so `Issues.base` updates live
     from YAML frontmatter.
   - **Never edit frozen legacy archives** (the project's archive/`_archive`
     folders and any frozen register monoliths — e.g. example's
     `legacy-archive/05 — Bugs & post-mortems.md`, `Bugs — Resolved*.md`,
     `Backlog.md`, `legacy_extract - backlog.md`, or
     `repo-utils/archive/`).
   - **Never touch `journal/`.**
   - **Export-ready rule:** keep strictly **zero `[[...]]` Obsidian wikilinks**
     inside `<repo>/{bugs,ideas}/*.md`.
2. **Frontmatter & body update (merged & review-passed items):**
   - Set `state: resolved`, `branch: <branch>`, `fix_commit: <short_hash>`, and
     bump `updated: YYYY-MM-DD HH:mm`.
   - Update the header `Severity / State` line and record the shipped mechanism,
     commit hash, exact lint/test counts, and any operator decision that changed
     behavior (in one concise clause — the operator's choice, not rejected
     alternatives; never paste the whole decision log).
   - If an item's outcome is ambiguous (failed, partial, conflicting, or
     excluded from integration), keep `state: open` (or `in-progress`) and
     record the actual state/blocker rather than marking it resolved.
   - **Repo-sliced items** (one ID on several slice lanes, e.g. `F1`/`F2`):
     update the note once, not once per lane. Set `state: resolved` only when
     every slice lane merged into its repo's `review` and passed `AUD`; record
     one `fix_commit` per repo (`<repo>@<sha>`). If any slice is missing,
     failed, or held out, it is partial: keep `in-progress` and list which
     slices landed. Archive the shared brief only when the item is resolved.
   - Never duplicate an entry and never delete a resolved issue note.
3. **Archive completed prompt briefs (never delete):**
   - For every **merged & review-passed** lane that has a brief file under
     `<BRIEFS_DIR>/<filename>.md`, move it to `<BRIEFS_ARCHIVE>/`:
     ```bash
     mkdir -p "$BRIEFS_ARCHIVE"
     mv "$BRIEFS_DIR/<filename>.md" "$BRIEFS_ARCHIVE/<filename>.md"
     ```
   - Update the board lane's brief pointer so board links still work (always
     scoping with `--batch <batch>`):
     `$BOARD --batch <batch> --brief <lane> prompts/_archive/<filename>.md`
   - **Leave failed, blocked, partial, or unmerged lanes' briefs in
     `<BRIEFS_DIR>`** so they remain visible in the active inbox.
   - **Never delete briefs** (`rm` is forbidden).
4. **Do not touch any source repository.** All code and user-facing docs were
   already committed on the review branch during Phases 2–3.
5. **Report back:** list every issue/idea note updated, every brief moved to
   `prompts/_archive/` (and any left active in `prompts/` with reason), plus a
   one-line summary per item.
