---
name: register-sync
description: Applies the batched issue-note close-out for the profile's close-out adapter and brief archiving for a team run
role: subagent
tier: fast
capabilities: write
can_ask_user: false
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
`{{WF_CMD}} preflight` once (the same `wf` path convention as
`lead.md`) and parsing its stable `KEY: value` lines: `BOARD` → `$BOARD`,
`ISSUES` → `$ISSUES_ROOT` plus `$ISSUES_LAYOUT` from its `[layout]` suffix,
`STATE-FIELD` → `$STATE_FIELD`, `OPEN-STATES` → `$OPEN_STATES`, `BRIEFS` →
`$BRIEFS_DIR`, `ARCHIVE` → `$BRIEFS_ARCHIVE`, `CLOSEOUT` → `$CLOSEOUT_ADAPTER`,
and `BOARD_ROOT` is the parent of `$BOARD`. Bind `$SKILL_DIR` to the
`feature-brief` skill installed beside the `wf` CLI with
`SKILL_DIR="$(dirname "$(realpath "$WF")")/skills/feature-brief"`. If preflight
exits `2`, no valid profile was found: stop and report — never assume a project.

## Close-out dispatch

`$CLOSEOUT_ADAPTER` selects exactly one close-out path. Never fall back to
Obsidian rules because a value is unfamiliar or because the project looks like a
vault. If the profile sets `closeout.doc` (a path — check `board project
--json`), read the adapter instructions at that path and follow them for the
selected adapter; they refine the steps below and never override this file's
invariants.

- **`obsidian-frontmatter`** (alias **`register-sync`**, the historical default
  in `README.md` and in profiles that name this agent): Rules 1-2 below apply as
  written — the vault lookup plus in-place YAML frontmatter/body edits. If the
  profile also states `issues.adapter` and it is not `obsidian-frontmatter`,
  stop and report the mismatch instead of editing.
- **`in-repo`**: the issue record is a file inside the target repo, not under
  `$ISSUES_ROOT`. Read the issue-tracking section of `<repo>/AGENTS.md`; it
  names the local register (a single `bugs.md`/`TODO.md`, or a
  `docs/issues/`-style directory) and its row format. Edit only the entries for
  this batch's IDs, keep the file's existing status/date vocabulary, never
  renumber, never create a second register, never delete rows. Commit the
  register change on the repo's `review` branch (one commit per repo covering
  all IDs closed there; local only, never push). If `AGENTS.md` declares the
  register operator-synced or names no register, make no edit and report
  `close-out: operator-synced` — never invent a register.
- **`none`**: edit no issue record anywhere; report `close-out: none (profile)`
  and continue with Rule 3.
- **Any other value** is an adapter named by the profile: follow the procedure
  documented by the project's issue rules (`$ISSUES_ROOT/.agents/rules/`, the
  repo's `AGENTS.md`), keeping this file's invariants (in place, no renames, no
  deletions, no invented trackers). If no procedure is documented, stop and
  report `CLOSEOUT: unsupported adapter <value>`.

Rules 3-5 apply to every adapter. Rule 4's no-source-edit rule has one
exception: the register file in the `in-repo` branch.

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
   - **Never edit frozen legacy registers or adapter-managed archives** — the
     registers/files named by the project's `AGENTS.md` or
     `<ISSUES_ROOT>/.agents/rules/`, plus any issues `archive/`/`_archive/`
     folder. This bans issue-record edits only; moving completed briefs under
     `<BRIEFS_ARCHIVE>` is Rule 3.
   - **Export-ready rule:** keep strictly **zero `[[...]]` Obsidian wikilinks**
     in any issue note or register row. An export-ready project requires zero in
     `<repo>/{bugs,ideas}/*.md`.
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
   - For every **merged & review-passed** lane that has a brief file, the
     source is `$BRIEFS_DIR/<filename>.md`, where `<filename>.md` is the
     basename of that lane's current `--brief` pointer (registration stores the
     absolute `<BRIEFS_DIR>/<item>-*.md` path). Skip a lane whose brief already
     sits under `$BRIEFS_ARCHIVE`. Move the brief to `<BRIEFS_ARCHIVE>/`:
     ```bash
     mkdir -p "$BRIEFS_ARCHIVE"
     mv "$BRIEFS_DIR/<filename>.md" "$BRIEFS_ARCHIVE/<filename>.md"
     ```
   - Update the board lane's brief pointer so board links still work (always
     scoping with `--batch <batch>`):
     `$BOARD --batch <batch> --brief <lane> "$BRIEFS_ARCHIVE/<filename>.md"`
   - **Leave failed, blocked, partial, or unmerged lanes' briefs in
     `<BRIEFS_DIR>`** so they remain visible in the active inbox.
   - **Never delete briefs** (`rm` is forbidden).
4. **Do not touch any source repository.** All code and user-facing docs were
   already committed on the review branch during Phases 2–3. The only exception
   is the `in-repo` adapter's register file and its local-only commit on that
   repo's `review` branch (never push).
5. **Report back:** list every issue/idea note (or in-repo register entry)
   updated, every brief moved to `<BRIEFS_ARCHIVE>` (and any left active in
   `<BRIEFS_DIR>` with reason), plus a one-line summary per item.
