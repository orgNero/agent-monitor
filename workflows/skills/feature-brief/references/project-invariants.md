# Project Invariants & Brief Lifecycle

Resolve a project's non-negotiable invariants from the sources below, in order.
The first source that speaks to a concern wins; never merge in another project's
rules.

1. **Target repo `AGENTS.md`** (`<repo_path>/AGENTS.md`) — repo-local lint gates,
   preserved contracts, and read-only boundaries.
2. **Project rules** — `<issues_root>/.agents/rules/*.md` when present (issue
   tracking, invariants, close-out conventions).
3. **Project invariants note** — the project profile's `invariants_doc` path
   when set (resolved via `board project` / `wf preflight`), else a note the
   project designates for architecture invariants, if one exists.
4. **The issue note itself** — recorded constraints and prior decisions.

## Folding Invariants Into A Brief

- Fold each non-negotiable into the brief's `Do Not Change (Invariants)` as a
  **testable check** (a command, an assertion, or an explicit "must not").
- Invariants that only appear in the issue note are hypotheses until the repo
  rules confirm them; state the source in the brief.
- Never invent invariants, and never import another project's invariants.

## Brief Lifecycle

- Write briefs to `<briefs_dir>/<ID>.md` with `created` / `updated` YAML
  frontmatter.
- For multi-repo changes, write one sequenced brief per repo
  (`<ID>-<repo>.md` upstream, `<ID>.md` downstream) with explicit branch/commit
  pinning and upstream import checks.
- Once resolved and verified, move closed briefs to `<archive_dir>/`; never
  delete them.
