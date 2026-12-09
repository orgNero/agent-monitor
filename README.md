# agent-monitor

[![Tests](https://github.com/orgNero/agent-monitor/actions/workflows/test.yml/badge.svg)](https://github.com/orgNero/agent-monitor/actions/workflows/test.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![Dependencies: stdlib only](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen)

Lightweight, zero-dependency workspace monitor and status board for AI agent runs: multi-lane `/team` batches, single-item `/ship` runs, and loose/standalone agents — all tracked in one local browser dashboard with cross-agent isolation guardrails.

**Requirements:** Python 3.9+ on Linux, WSL, or macOS (stdlib only; uses POSIX `fcntl.flock`).

## Demo Picture
![alt text](assets/image.png)

## Features

- **Workspace Monitor (`http://127.0.0.1:<port>/`):** live overview of all active, stale (`>12h`), and completed runs across `/team`, `/ship`, and loose `agent` sessions, with kind filter pills, per-stage KPIs, shared-repo warnings, and item-conflict alerts.
- **Single-Run Board (`http://127.0.0.1:<port>/?batch=<id>`):** dedicated view for one batch/run with clickable brief and worktree links, copyable session IDs, decisions, and standing notes.
- **Per-Lane Event History:** clicking any lane row (in either view) expands an inline chronological timeline showing state transitions, step durations, past session IDs (preserving both `brief-writer` and `implementer` sessions), notes, and lane-scoped decisions; events store their own `type`, `actor` (session or `lead`) and `duration_ms`.
- **Optional Lane Metadata (`--priority p0-p3`, `--estimate`, `--tags "a,b"`, `--owner`, `--merge-status pending|verified|merged`):** planning/ownership fields settable at `init` (batch-wide defaults), `register`/`agent start`, `agent update`, or the free-form lane set (`board --priority A p1`); rendered as drawer chips, recorded in history, and rolled up per batch in `batches.json` (display-only — canonical state and the merge queue are unchanged).
- **Cross-Agent Isolation Guardrails:** prevents concurrent leads, `/ship` runs, loose agents, and subagents from hijacking each other's boards, items, or base checkouts.
- **Hardened Read-Only HTTP Server:** binds only to `127.0.0.1`, blocks dotfiles (`.git`, `.env`, etc.), secret filename patterns, `sessions.json`, and out-of-tree symlinks (`403 Forbidden`).
- **Garbage Collection (`board gc [--older-than DAYS] [--session SID] [--batch ID] [--dry-run]`):** with no target, archives done batches older than `DAYS` (default 7) by gzipping their `status.json` into `.team-status/archive/` and removing the batch dir; `--session SID` prunes one session binding (no archiving) and `--batch ID` retires one named done batch regardless of age. A binding owned by an *open* batch is refused (live-owner rule); `--session` and `--batch` are mutually exclusive. Live, stale-open, and session-owned batches are never touched by the age sweep, and archived batches stay readable under `archive/<batch>.json.gz`.
- **Machine-Readable Reads & Dry-Run Previews:** `board show --json` and `board check --json` print one parseable JSON line (`schema_version: 1`); every mutating command accepts `--dry-run` to run all validation and print the writes it *would* perform without touching `.team-status/` (`--dry-run --json` gives the same preview as one JSON line).
- **Health (`board health [--json]`):** read-only snapshot of board server (pid/port), watcher liveness & last-poll, a first-class `collector` verdict (watcher running, last-poll freshness, live batches/lanes, and running lanes with no recorded `--session`, with the exact fix command), lock contention, state size, and `briefs`/`worktrees` symlink health; the workspace monitor shows a collapsible Health section refreshed on the same tick as `batches.json` (no extra polling).
- **Read-Only Digest (`board digest [--since V] [--until V] [--format standup|retro] [--all] [--json]`):** renders a time window of history as a standup (per-batch lanes, events, decisions, notes) or a retro (Summary / Shipped / Failed / Decisions / Still open / Notes), or one JSON line; strictly read-only, so it never writes or touches `status.json`, `batches.json`, `sessions.json`, `current`, or `.lock`.
- **Compare Runs (`board compare <batchA> <batchB> [--md] [--json]`):** read-only side-by-side diff of two runs — kind/title/base pins, per-state lane counts, completed/failed totals, token rollups, elapsed time, decisions, and evidence SHAs — with shared repos/items flagged (`*`) and counted once instead of twice.
- **Cycle-Time Analytics (`board stats [--since V] [--until V] [--json]`):** read-only per-state cycle time (mean / median / p90 over closed intervals), lane throughput per day, stuck-lane counts at the 15-minute threshold, and a separate elapsed-so-far bucket for unfinished lanes.
- **Merge-Readiness (`board verify-base <batch> [--lane L]`):** advisory base-SHA check — read-only `git rev-parse` compares each done lane's pinned `<branch>@<sha>` base against the repo tip, records `lane.verify` evidence plus a `verify` history entry, and prints `WARN:` when the base moved after registration; never blocks `--done`/`A=e` and never mutates git. Done lanes with evidence appear in the batch view's **Ready to merge** queue.

---

## Architecture

Keep the **code repo** (`agent-monitor/`) separate from your workspace's **runtime state directory** (`.team-status/`):

```text
~/repos/agent-monitor/              # git repo (this project)
├── board                         # CLI + hardened HTTP server (stdlib Python 3)
├── index.html                    # Workspace Monitor + Single-Run Board UI
├── brief.html                    # Read-only brief viewer
├── adapters/                     # Zero-token harness watchers & hook adapter
├── README.md
└── tests/                        # Stdlib unittest suite

<workspace>/.team-status/         # runtime state only (not a git repo)
├── board -> ~/repos/agent-monitor/board
├── index.html -> ~/repos/agent-monitor/index.html
├── brief.html -> ~/repos/agent-monitor/brief.html
├── project.json                  # machine contract: issues/briefs/closeout roots
├── briefs -> <path/to/prompts>   # auto-created by `board serve`/`monitor`
├── worktrees -> <workspace>/.worktrees
├── batches.json                  # workspace-wide live index (atomic)
├── sessions.json                 # session ID -> batch ownership map
├── current                       # fallback for single-batch shells
├── .lock                         # flock serializing concurrent writers
├── archive/<batch-id>.json.gz   # gzipped status.json of batches retired by `board gc`
└── <batch-id>/status.json        # per-run state + lane event history
```

### State Directory Resolution

`board` / `agent-monitor` determines its runtime state directory (`ROOT`) in this order:
1. `AGENT_MONITOR_DIR` (or `BOARD_DIR`) environment variable, if set.
2. Parent directory of the invoked symlink (e.g. `<workspace>/.team-status/board` → `<workspace>/.team-status`).
3. When invoked via the installed `agent-monitor` CLI (or directly from the `agent-monitor` git repo), walks up from `cwd` looking for `.team-status/`, falling back to `<cwd>/.team-status` for installed CLIs.

Static UI assets (`index.html`, `brief.html`, `ui/*`) are served automatically from the packaged wheel assets (or the `agent-monitor` code directory in editable/symlink setups) even if only `board` is symlinked.

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `AGENT_MONITOR_DIR` / `BOARD_DIR` | Runtime state directory | Symlink parent / `<workspace>/.team-status` |
| `AGENT_MONITOR_PORTS` | Board server port search set: a single port (`9000`), comma-separated list (`9000,9100`), or inclusive range (`9000-9010`); also bounds `serve`/`monitor` `--port N` | `8765-8775` |
| `AGENT_MONITOR_BRIEFS` / `BOARD_BRIEFS` | Briefs directory linked as `briefs/` | `project.json` `briefs.dir`, then `<ROOT>/briefs-root` file, if present |
| `AGENT_MONITOR_WORKTREES` / `BOARD_WORKTREES` | Worktrees root linked as `worktrees/` | `<ROOT>/../.worktrees` |
| `AGENT_MONITOR_SESSION_ID` | Harness-agnostic session ownership key (also auto-reads `OPENCODE_SESSION_ID`, `CLAUDE_SESSION_ID`, `CODEX_SESSION_ID`, `ANTIGRAVITY_CONVERSATION_ID`) | *(unbound shell)* |
| `AGENT_MONITOR_WATCHER` | Harness watcher auto-started by `serve`/`monitor` (`opencode`, `claude-code`, `codex`, `antigravity`, `none`) | Serving session env, then first existing default store |
| `AGENT_MONITOR_NO_WATCHER` | Disable watcher auto-start (`1`/`true`/`yes`/`on`; same as `--no-watcher`) | *(unset)* |
| `AGENT_MONITOR_ITEM_REGEX` | Custom regex for extracting claimed item IDs | `\b([A-Z]{2,}(?:-[A-Z0-9]+)*)-(\d+)((?:\s*,\s*\d+)*)\b` |
| `BOARD_BATCH` | Explicit batch override (same as `--batch`) | *(unset)* |

### Machine-Readable Output & Dry-Run

Read commands accept `--json` and print exactly one JSON line on stdout (nothing else), so hooks and orchestrators can `json.loads(stdout)` safely:

- `board show [--md] [--json]` — `{"schema_version":1,"command":"show","batch",...,"lanes",...,"stats":{"lanes","states","items","repos"}}`. Lane objects, `decisions`, and `notes` are the verbatim `status.json` values; `budget`/`budget_cost`/`budget_state`/`usage` appear only when the batch has them. `--md` and `--json` are mutually exclusive.
- `board check [--items "..."] [--json]` — `{"schema_version":1,"command":"check","ok","active","stale","requested","conflicts","alerts"}`. The exit code is preserved (`1` on a live item conflict), and `ok` mirrors `not conflicts.items`.
- `board digest [--since V] [--until V] [--format standup|retro] [--all] [--json]` — `{"schema_version":1,"command":"digest","format","now","since","until","since_arg","until_arg","all","batch_filter","counts","batches"}`: the window-filtered batches with lanes (sorted by id), newest-first events (adjacent pulses collapsed to one row with `count`/`first_at`/`last_at`), lane/batch token deltas, and decisions/notes anchored to real timestamps. Strictly read-only.
- `board compare <batchA> <batchB> [--md] [--json]` — `{"schema_version":1,"command":"compare","now","batches":{"<a>":{...},"<b>":{...}},"shared":{"repos","items","base_conflicts"}}`. Each column carries kind/title/base pins, per-state counts, completed/failed totals, token rollups, elapsed time, decisions, evidence, and lanes; shared repos/items appear once under `shared`. Strictly read-only.
- `board stats [--since V] [--until V] [--json]` — `{"schema_version":1,"command":"stats","now","since","until","since_arg","until_arg","window_ms","batch_filter","counts","states","elapsed_so_far","throughput","stuck","batches"}`. `states` summarizes closed non-terminal intervals per state; unfinished lanes are reported only under `elapsed_so_far`. Strictly read-only.

Every mutation (`init`, `register`, `agent start|update|done|fail`, `retry`, `pulse`, `usage`, `use`, `index`, `gc`, and bare lane-token updates like `board A=r`) accepts `--dry-run`: all validation and ownership checks still run and fail closed, but `status.json`, `batches.json`, `sessions.json`, `current`, and `archive/` are never written (no `ROOT.mkdir`, no new `.lock`, no webhook alerts). Human mode prints the plan under `dry-run:`, and `--dry-run --json` prints one line:

```json
{"schema_version":1,"command":"init","dry_run":true,"applied":false,"writes":["batches.json","status.json:<batch>"],"plan":{...}}
```

`--json` on a mutating command is valid **only** with `--dry-run` (otherwise exit `2`). Errors stay prose on stderr (`board: <msg>`, exit `2`) with **empty stdout**, so a hook's `json.loads` fails loudly instead of silently succeeding. `project --json`, `health --json`, and `doctor --json` are unchanged.

### Standup & Retro Digest

`board digest` renders the recorded history of a time window as a standup or a retro. It is **strictly read-only**: no `status.json`/`batches.json`/`sessions.json`/`current` writes, no `.lock` creation, and no mtime churn, so it is safe next to live writers.

```bash
board digest                                   # standup, last 24h, live/open batches
board digest --since 7d --format retro         # weekly retro
board digest --since 2026-12-07 --until "2026-12-08 19:30"
board --batch <id> digest --since 2h           # one batch (ignores the done filter)
board digest --json                            # one parseable line (schema_version: 1)
```

- `--since`/`--until` accept a duration (`90m`, `24h`, `7d`, `2w`, `30s`) or a local ISO timestamp (`YYYY-MM-DD`, `YYYY-MM-DD HH:MM[:SS]`) and form an inclusive window (default: last 24 hours); `--until` must be after `--since`.
- Open/done filtering: batches marked done are skipped unless `--all`; an explicit `--batch` selects exactly that batch regardless of status. An empty window prints the header plus `_No activity in this window._` and exits `0`.
- Retro groups the same data into `## Summary`, `## Shipped`, `## Failed`, `## Decisions`, `## Still open`, and `## Notes` (empty sections print `- none`); `--json` emits the same windowed records with counts, windowed token deltas, newest-first events, and collapsed pulse runs.

### Cycle-Time Analytics

`board stats` aggregates recorded lane history into cycle-time analytics. It is **strictly read-only**: no state writes, no `.lock`, and no mtime churn.

```bash
board stats                                    # all history in every batch
board stats --since 7d                         # last week
board stats --since 2026-12-01 --until "2026-12-08 18:00"
board --batch <id> stats --since 24h           # one batch
board stats --json                             # one parseable line (schema_version: 1)
```

- `--since` defaults to `all` (the earliest selected batch) and `--until` to now; both accept the digest duration/ISO vocabulary and `--until` must be after `--since`.
- Per-state metrics (mean / median / p90, plus count and total) cover **closed** intervals only: pulses never count as transitions, and terminal states (`d`/`e`/`x`) are excluded so a retry does not distort cycle time.
- Throughput counts lanes whose latest `d` (completed) or `x` (failed) transition falls inside the window, normalized per day. Unfinished lanes are listed separately under **Elapsed so far** and never mixed into the state metrics.
- Stuck reporting uses the shared 15-minute threshold (`state.THRESHOLDS["stuck_ms"]`): open lanes past it and closed intervals at or above it. An empty window prints `_No completed state intervals in this window._` and exits `0`.

---

## Wiring Into a Workspace

### Install as a CLI (`uv` / `pipx` / `pip`)

`agent-monitor` is pure Python stdlib (`>=3.9`, zero runtime dependencies) and exposes the `agent-monitor` command with static UI assets bundled in the wheel:

```bash
uv tool install /path/to/agent-monitor    # or: pipx install /path/to/agent-monitor
# Editable install for local development:
pip install -e /path/to/agent-monitor

# Run from inside any workspace (uses ancestor .team-status/ or <cwd>/.team-status)
agent-monitor check
agent-monitor monitor
```

### 1. Link `agent-monitor` into your workspace

```bash
mkdir -p <workspace>/.team-status
# Required for direct invocation; `board init` / `board serve` also auto-link it
ln -sfn /path/to/agent-monitor/board <workspace>/.team-status/board

# Optional: static assets are served from the package, so these links are not required
ln -sfn /path/to/agent-monitor/index.html <workspace>/.team-status/index.html
ln -sfn /path/to/agent-monitor/brief.html <workspace>/.team-status/brief.html

# Optional: point briefs viewer at your prompts/briefs folder
echo "/path/to/prompts" > <workspace>/.team-status/briefs-root

# Start (or reuse) the server and print the Workspace Monitor URL
<workspace>/.team-status/board monitor
```

The server searches `8765-8775` by default; set `AGENT_MONITOR_PORTS` (single port, comma list, or inclusive range) to change the search set, and optionally select one port within it with `board monitor --port 9005` / `board serve --port 9005`.

### Project profile (`project.json`)

`<workspace>/.team-status/project.json` is the machine contract for one workspace. When present, `board project` reports the validated profile and `serve`/`monitor` resolve `briefs.dir` (for the `briefs/` link) and `worktrees.root` (for the `worktrees/` link) from it; the rest is consumed by the `/ship` and `/team` prompt stack instead of hardcoded per-project paths:

```json
{
  "schema_version": 1,
  "project": "<name>",
  "workspace_root": "<workspace>",
  "invariants_doc": null,
  "issues": {
    "adapter": "obsidian-frontmatter",
    "root": "<vault>/<project>",
    "layout": "flat",
    "state_field": "state",
    "open_states": ["open", "in-progress"],
    "index": null,
    "id_regex": null,
    "id_prefixes": null,
    "legacy_archives": null,
    "repo_dirs": null,
    "forbid_wikilinks": null
  },
  "briefs": {"dir": "<vault>/<project>/prompts", "archive_dir": "<vault>/<project>/prompts/_archive"},
  "closeout": {"adapter": "register-sync", "doc": null},
  "worktrees": {"root": "../.worktrees"},
  "board": {"root": ".team-status"},
  "repos": {
    "<repo>": {
      "path": "../<repo>",
      "base": "main@<sha>",
      "lint_gate": "python3 -m unittest discover -s tests",
      "test_gate": "python3 -m unittest discover -s tests",
      "test_gate_targeted": "python3 -m unittest discover -s tests -p 'test_<area>.py'",
      "count_regex": null,
      "min_tests": 1,
      "allow_unknown_count": false,
      "link_env": [".venv", ".env"],
      "readonly": false
    }
  }
}
```

- `board project` prints the resolved profile as aligned human lines; `board project --json` prints it as JSON. The JSON exposes `workspace_root`, `invariants_doc`, `board.root`, `worktrees.root`, `issues.state_field`/`open_states`/`index`/`id_regex`/`id_prefixes`/`legacy_archives`/`repo_dirs`/`forbid_wikilinks`, and `closeout.doc`. Path keys expand `~` and resolve relative paths against the resolved `workspace_root`. A missing or invalid profile exits `2` and lists every missing required key. `archive_dir` defaults to `<briefs.dir>/_archive` and `repos` defaults to `{}`.
- `workspace_root` defaults to `<workspace>`, `board.root` to `<workspace>/.team-status`, and `worktrees.root` to `<workspace>/.worktrees`. `issues.state_field` defaults to `state`, `open_states` accepts a comma string or list of strings and defaults to `["open", "in-progress"]`, and `issues.index`/`issues.id_regex` default to `null` (`index` expands `~` but is not resolved; `id_regex` is not compiled by `board`).
- `repos` values are normally objects: `path` (relative to the workspace), `base` (`<branch>@<sha>`), and the optional gate keys `lint_gate`, `test_gate`, `test_gate_targeted`, `count_regex`, `min_tests`, `allow_unknown_count`, and `link_env` (default `[".venv", ".env"]`), plus optional `readonly` (bool, default `false`). Both `board` and `wf` type-validate these keys (`path`/`base`/gate commands/`count_regex`: non-empty string or null; `min_tests`: non-negative integer; `allow_unknown_count`/`readonly`: boolean; `link_env`: list of non-empty strings) and exit `2` naming the offending key. The legacy string form `"<repo>": "main@<sha>"` is still valid for `wf preflight` base tracking; `wf gate` needs the object form. A `readonly: true` repo gets no implementation lane in a `/team` run: it is inspected read-only and findings are recorded in its issue note; `wf preflight` lists them on its `READONLY-REPOS:` line.
- `invariants_doc` (optional, default `null`) is a path to the project's architecture-invariants document; `~` expands and relative paths resolve against `workspace_root`. `wf preflight` prints it on its `INVARIANTS:` line (`(unset)` when absent) and the brief-writer folds it into each brief's `Do Not Change` section.
- Optional `issues` keys: `id_prefixes` (list of `"PREFIX[:floor]"` strings — comma-separated entries allowed — or `{"prefix": ..., "floor": ...}` objects; floors are non-negative integers and default to `0`; the grammar matches `register_locate.py`), `legacy_archives` (list of path strings for frozen legacy registers), `repo_dirs` (list of repo-name strings), and `forbid_wikilinks` (bool). All default to `null` and are exposed by `board project --json`.
- `closeout.adapter` is a free-form non-empty string; known values are `register-sync` (alias of `obsidian-frontmatter`), `obsidian-frontmatter`, `in-repo` (the issue record lives in the target repo per its `AGENTS.md`), and `none` (no issue-record edits anywhere). The optional `closeout.doc` (default `null`, same path resolution as `invariants_doc`) points at adapter instructions the close-out agent follows for the selected adapter.
- For `wf`, `worktrees.root` is the source of worktree paths (`~` expanded, relative resolved against the workspace). **When `workspace_root` differs from the discovered workspace** (the directory containing `.team-status/`), set `worktrees.root` to an absolute path: `board` resolves a relative value against `workspace_root`, while `wf` resolves it against the discovered workspace, so the two would point at different roots. `wf worktree add` refuses any path that resolves inside its repo, so relative `.worktrees/` paths are impossible. `board.root` overrides the default `<workspace>/.team-status`.
- `issues.layout` has exactly two values: `nested` = `<root>/<repo>/{bugs,ideas}` and `flat` = `<root>/{bugs,ideas}`. Any other value (including the retired `bugs-ideas`) is rejected, and the error names `flat, nested`.
- Briefs link precedence: `AGENT_MONITOR_BRIEFS`/`BOARD_BRIEFS` > `project.json` `briefs.dir` > the legacy `<ROOT>/briefs-root` file. When the profile supplies the directory and no `briefs-root` exists, `serve`/`monitor` write it for compatibility; an existing `briefs-root` is never overwritten. Worktrees link precedence: `AGENT_MONITOR_WORKTREES`/`BOARD_WORKTREES` > `project.json` `worktrees.root` > `<workspace>/.worktrees`.
- **SCOPE MISMATCH — stop and ask** if the target repo is neither the workspace root nor listed in `repos`, or if any write path falls outside the resolved profile's briefs/issues roots; never fall back to another project's vault. There is no fallback: a missing or invalid profile is a hard stop (exit `2`).

### 2. Wire multi-lane team orchestrators (e.g. `/team`)

Works with any agent harness (OpenCode, Claude Code, Codex, Antigravity, or custom orchestrators). In your coordinator/lead prompt:

- **Phase 0 (pre-flight):** run `.team-status/board check` before proposing lanes. Exclude items already claimed by an active run, and call out any shared-repo overlap.
- **Init before serve:**
  ```bash
  .team-status/board init --batch <YYYYMMDD-HHMM> --repo <repo> --base "<branch>@<sha>" --lanes "A=BUG-101; B=BUG-102"
  .team-status/board serve
  ```
  - Never pass `--restart` to `board serve` during normal runs (it bounces the shared server for other live runs).
  - If two leads start in the same minute, append a suffix (e.g. `-b`) instead of `--force`.
- **Lane transitions (one lane at a time, lead-driven):**
  - Launch brief-writer: `.team-status/board A=b --brief A prompts/BUG-101.md --session A <sid>`
  - Brief ready, implementer slot free: transition directly `A=r --worktree A <abs-path> --session A <impl-sid>`
  - Brief ready, implementer cap full: `A=w` (`brief-ready`; never use `d` for a finished brief)
  - Committed: `A=d:<short-sha>` (or `A=x --note A "<blocker>"`)
  - Merged into review: `A=e`
  - Decisions & standing notes: `--decision "<text>" --lane A`, `--standing "<text>"`
- **Lane sequencing is lead-managed:** `init --lanes` creates every lane at `q`, and every later transition (`A=b`, `A=w`, `A=r`) is an explicit CLI call by the orchestrator. The board never advances a lane because another lane reached `d`; a lane left at `q` stays at `q` until the lead promotes it. When lanes have a logical order, the lead starts the next one itself once the earlier lane is committed.
- **Subagents (`register-sync`):** always pass `--batch <batch>` explicitly (`.team-status/board --batch <batch> show --md`, `.team-status/board --batch <batch> --brief A prompts/_archive/...`) — never call `board use` or rely on `.team-status/current`.
- **Closing merge:** run `.team-status/board verify-base <batch>` first (advisory base-SHA check for every done lane), then verify `git rev-parse --short HEAD` still equals `<pinned-sha>` before merging `team/<batch>/review` into `<base-branch>`, then run `.team-status/board --done`.

### 3. Wire single-item workflows (e.g. `/ship`)

In your single-item shipper/worker prompt:

```bash
# 1. Pre-flight check for active item/repo claims
.team-status/board check --items "<ID>" --repo "<repo>"

# 2. Register the /ship run (auto-generates ship-YYYYMMDD-HHMM, binds session)
.team-status/board register --kind ship --repo "<repo>" --base "<branch>@<sha>" --items "<ID>"
.team-status/board serve

# 3. Update milestones
.team-status/board A=w --brief A prompts/<ID>.md
.team-status/board A=r --session A <impl-session-id>
.team-status/board A=d:<short-sha>
.team-status/board --add AUD "diff review" AUD=a --session AUD <rev-session-id>
.team-status/board AUD=d
.team-status/board --brief A prompts/_archive/<ID>.md --done
```

### 4. Wire Loose / Standalone Agents

For ad-hoc sessions (default `build` agent, debugging sessions, standalone scripts) that edit code outside `/team` and `/ship`, add a short rule in your global `AGENTS.md`:

```bash
# 1. Check active teams/ships/agents in the target repo
.team-status/board check --repo "<repo>" [--items "<ID>"]

# 2. Register on the monitor
.team-status/board agent start --repo "<repo>" --base "<branch>@<sha>" --task "<short summary>" [--items "<ID>"]

# 3. Optional progress updates
.team-status/board agent update --note "reproducing edge case in parser"

# Multi-lane batches: target a specific lane (default lane is A)
.team-status/board agent update --batch <id> --lane B --note "working lane B"

# 4. Close out (releases item/repo claims immediately)
.team-status/board agent done --evidence "<short-sha>" --note "fixed & tests green"
# or:
.team-status/board agent fail --note "<blocker>"
```

### 5. Optional Child Heartbeats (`board pulse`)

Canonical lane states (`q/b/w/r/a/v/d/x/e`) stay strictly parent-owned so subagents can never mark themselves done prematurely or hijack another lane. For mid-run visibility, a subagent — or a zero-token harness hook (e.g. Claude Code `PostToolUse` or an OpenCode plugin) — can emit a session-locked heartbeat:

```bash
# Auto-discovers batch + lane by caller session ID env var
.team-status/board pulse "running pytest on parser"

# Or from an external harness hook/watcher (no session env var set)
.team-status/board pulse --batch <id> --lane A --session <child-sid> "editing parser.py"
```

- **Session-locked:** only succeeds when the session ID matches `lane.session`; rejects mismatches, terminal lanes (`d`/`e`/`x`), and completed runs.
- **Non-intrusive:** updates `activity` + `heartbeat_at` (displayed under the state badge with staleness warning at `≥5m`) and appends deduplicated, bounded `pulse` entries (last 25) to lane history; cleared automatically when the parent transitions state or reassigns the lane.

#### Zero-Token Harness Adapters (`adapters/`)

All adapters are stdlib-only, consume **zero agent tokens**, require zero prompt changes, open source logs/DBs strictly read-only, never emit file contents or credentials, and delegate session-lock and lane-ownership enforcement to `board pulse` / `board usage` (sharing `adapters/_common.py`):

`board serve` / `board monitor` auto-start one poll watcher for the served workspace (harness selected by `AGENT_MONITOR_WATCHER`, then the serving process's session env, then the first existing default store). Opt out with `--no-watcher` or `AGENT_MONITOR_NO_WATCHER=1`; an operator-started instance (`<adapter> start --board <ws>/.team-status/board`, stopped with `stop` or SIGTERM) is reused rather than duplicated, since a single instance per workspace is enforced by `<ROOT>/.<harness>-watcher.pid` plus a cmdline check, and `board stop` only stops the HTTP server. Auto-started watchers exit after 900 s with no live batch, `--until-empty` uses 120 s, a standalone `run` never idles out, and an explicit `--idle-exit-after SEC` wins. Every `start`/`run` accepts repeated `--board PATH` flags to poll several workspaces from one process; a missing entry is skipped with a warning. When live lanes exist and no watcher runs for this workspace, `board serve` prints one stderr warning, both UI views banner `NO COLLECTOR` / `UNBOUND LANE`, and `board health` reports `collector: off` with the exact fix command — `stale` when the watcher runs but its last poll is older than 60 s, and `idle` when there is no live work. `status` names each workspace and its live batches, targets, and last effective poll:


```text
$ adapters/opencode_watcher.py status --board <workspace>/.team-status/board
running (pid 4242)
board: <workspace>
live: 2 batches · targets: 5 sessions
last poll: 4s ago · last effective: 4s ago
drift: none
```

**Support tiers.** Drift is loud, not silent: a harness format change makes the watcher print one `drift:` line on stderr (10 min cooldown per distinct problem) and persist `<state>/.<adapter>.drift.json`, which `status` prints in place of `drift: none`. Treat a drift warning as "refresh the fixture snapshot and bump `captured` / `harness_version` in `tests/fixtures/adapters/manifest.json`". Hooks are preferred wherever a harness ships stable lifecycle hooks (the payload contract is ours); on-disk watchers are the zero-config, zero-token fallback. Tier is the maintenance contract, and this table mirrors `manifest.json`:

<!-- adapter-tier-matrix:start -->
| Adapter | Tier | Tested upstream format |
| --- | --- | --- |
| `adapters/hook_adapter.py` | **Preferred** (contract is ours: board pulse/usage JSON) | harness-neutral; payload schema is ours |
| `adapters/opencode_watcher.py` | Dogfooded daily | `opencode 2.4.6` · schema captured 2026-12-08 |
| `adapters/antigravity_watcher.py` | Dogfooded daily | transcript format captured 2026-12-08 |
| `adapters/claude_code_watcher.py` | Best-effort (unverified) | format captured 2026-12-08 from fixtures; store absent on maintainer machine |
| `adapters/codex_watcher.py` | Best-effort (unverified) | format captured 2026-12-08 from fixtures; store absent on maintainer machine |
<!-- adapter-tier-matrix:end -->

- **OpenCode (`adapters/opencode_watcher.py`)** — read-only SQLite watcher for `~/.local/share/opencode/opencode.db`:
  ```bash
  /path/to/agent-monitor/adapters/opencode_watcher.py start  --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/opencode_watcher.py status --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/opencode_watcher.py stop   --board <workspace>/.team-status/board
  ```
  Polls active, non-terminal lanes with a recorded `session`, classifies tool calls into short secret-free milestones (`reading <file>`, `editing <file>`, `running tests`, `running lint gate`, `thinking`, `session error`), feeds them through `board pulse`, and syncs live `in` / `out` / `cache` / `reasoning` tokens plus cache-health metrics via `board usage`.

  Tracking is **session-keyed**, so a relaunched subagent must be recorded on its lane with `--session` (`board ... --session <lane> <child-sid>`); a bare state update cannot pick up the new child. As a narrow self-heal, when a lane is reopened after its recorded session went idle and exactly one unrecorded child of the batch lead started after that transition, the watcher adopts that child (rekeying through the board CLI, so it stays atomic and audited). Ambiguous cases — zero or several candidates, a still-busy recorded session, or a session already named by any lane in the batch — are left untouched and never rekeyed.

- **Claude Code (`adapters/claude_code_watcher.py`)** — read-only JSONL transcript watcher for `~/.claude/projects/<project>/<session-id>.jsonl`:
  ```bash
  /path/to/agent-monitor/adapters/claude_code_watcher.py start  --board <workspace>/.team-status/board [--projects ~/.claude/projects]
  /path/to/agent-monitor/adapters/claude_code_watcher.py status --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/claude_code_watcher.py stop   --board <workspace>/.team-status/board
  ```
  Deduplicates multi-block assistant messages by `message.id`, maps Anthropic `input_tokens` + `cache_creation_input_tokens` (uncached `in`) and `cache_read_input_tokens` (`cache`), and derives per-step cache-health metrics (`peak_ctx`, `cache_drops`, `cold_in`, `steps`).

- **Codex CLI (`adapters/codex_watcher.py`)** — read-only JSONL rollout watcher for `~/.codex/sessions/YYYY/MM/DD/rollout-*-<session-id>.jsonl`:
  ```bash
  /path/to/agent-monitor/adapters/codex_watcher.py start  --board <workspace>/.team-status/board [--sessions ~/.codex/sessions]
  /path/to/agent-monitor/adapters/codex_watcher.py status --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/codex_watcher.py stop   --board <workspace>/.team-status/board
  ```
  Locates rollouts by filename or `session_meta` header, classifies `function_call` / `custom_tool_call` / `apply_patch` (basename only) / `reasoning` / `task_complete` / `turn_aborted` / `error`, and maps `token_count` events (`in = input_tokens - cached_input_tokens`, `cache = cached_input_tokens`, `reasoning = reasoning_output_tokens`) plus per-step cache metrics.

- **Antigravity (`adapters/antigravity_watcher.py`)** — read-only JSONL transcript watcher for `~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` (or `$ANTIGRAVITY_APP_DATA_DIR/brain`):
  ```bash
  /path/to/agent-monitor/adapters/antigravity_watcher.py start  --board <workspace>/.team-status/board [--brain ~/.gemini/antigravity/brain]
  /path/to/agent-monitor/adapters/antigravity_watcher.py status --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/antigravity_watcher.py stop   --board <workspace>/.team-status/board
  ```
  Tracks `PLANNER_RESPONSE` tool calls, `GENERIC` running/error states, turn completion, deduplicated `step_index` token totals (`input_tokens`, `cache_read_tokens`, `output_tokens`), and per-step cache-health metrics.

- **Generic Hooks & Loopback Webhook (`adapters/hook_adapter.py`)** — maps JSON objects or JSON-lines (NDJSON) from stdin, a read-only file, or a loopback-only HTTP webhook to `board pulse` and `board usage`:
  ```bash
  # One-shot stdin ingest (Claude Code PreToolUse / PostToolUse / Stop hook)
  /path/to/agent-monitor/adapters/hook_adapter.py ingest --board <workspace>/.team-status/board

  # Antigravity hooks.json command (camelCase payloads; outputs valid JSON reply on stdout)
  /path/to/agent-monitor/adapters/hook_adapter.py ingest --reply-json --board <workspace>/.team-status/board

  # Read-only JSON-lines file ingest
  /path/to/agent-monitor/adapters/hook_adapter.py ingest --board <workspace>/.team-status/board --file events.jsonl

  # Hardened loopback-only webhook (127.0.0.1 / localhost / ::1 only; POST / or /hook; 64 KiB cap)
  /path/to/agent-monitor/adapters/hook_adapter.py start  --board <workspace>/.team-status/board --port 8765
  /path/to/agent-monitor/adapters/hook_adapter.py status --board <workspace>/.team-status/board
  /path/to/agent-monitor/adapters/hook_adapter.py stop   --board <workspace>/.team-status/board
  ```

### 6. Token Usage Tracking (`in / out`)

`agent-monitor` tracks cumulative input/output (plus optional cache-read and reasoning) tokens per session, rolling them up per lane (summing across brief-writer + implementer + fix passes without double-counting), per run, and across active runs on the Workspace Monitor.

> **Harness-agnosticism note:** The `board usage` / `board pulse --tokens-*` CLI, `status.json` schema, and dashboard UI are **harness-agnostic**. Automatic zero-token collection ships out of the box for **OpenCode** (`adapters/opencode_watcher.py`), **Claude Code** (`adapters/claude_code_watcher.py`), **Codex CLI** (`adapters/codex_watcher.py`), **Antigravity** (`adapters/antigravity_watcher.py`), and any harness emitting JSON-lines or local webhook events (`adapters/hook_adapter.py`). Custom orchestrators can also call `board usage` directly.

```bash
# Push token totals for any session belonging to a batch (child lane or LEAD)
.team-status/board usage --batch <id> --session <sid> --in 125000 --out 8400 --cache 900000 --reasoning 12000

# Optionally attach per-session context/cache-health metrics (all optional):
.team-status/board usage --batch <id> --session <sid> --in 125000 --out 8400 --cache 900000 \
  --peak-ctx 84000 --cache-drops 2 --cold-in 41000 --steps 22

# Or attach token totals directly to a child pulse
.team-status/board pulse --tokens-in 42000 --tokens-out 3100 "running tests"
```

`status.json` keeps the four legacy per-session keys (`in`, `out`, `cache`, `reasoning`) and accepts four **optional** cache-health keys without breaking older files: `peak_ctx` (max `input + cache_read` over the session's steps), `cache_drops` (steps where `cache_read` collapsed below 0.7× the previous context), `cold_in` (estimated extra uncached input caused by those drops), and `steps` (assistant step count). Roll-ups stay four-key when no session reports them, so external consumers of the documented shape see no drift; the dashboard only paints its cache-health warning when `cache_drops > 0` or when a record actually carries these metrics and its cache % is below 90.

Model attribution, cost, budgets, and burn rate are likewise optional and backward-compatible:

- `board usage/pulse --model <provider/id>` attributes a session's tokens to a model (the OpenCode watcher does this automatically from `session_v2.model`); usage records also keep a bounded ring of the last 8 `{at, in, out}` samples.
- Cost rollups: drop a per-workspace `.team-status/prices.json` (`{"<model>": {"in": 3, "out": 15, "cache": 0.3, "reasoning": 15}}`, USD per million tokens) and/or set inline JSON in `BOARD_TOKEN_PRICES` (merged per model key, env wins); the `tokens` rollup gains a `cost` key only when at least one record is priceable, and `batches.json` rows gain a `burn` rate (`tok/s` over the sample ring, plus `eta_ms` when a budget is set).
- Budgets: `board init/register --budget N --budget-cost X` (or the global `--budget`/`--budget-cost` flags, which re-arm crossing state) warn at 80% and hard-alert at 100% — lane history events plus `budget-warn`/`budget-hard` alert records on the monitor.

---

## Workflows (`workflows/`)

`workflows/` is an optional, git-tracked workflow stack: harness-neutral canonical specs for `/team` and `/ship` commands and seven roles, compile-time harness adapters (`opencode`, `antigravity`), and the `feature-brief` skill (scripts, templates, references, and tests). Versioning them here gives prompt and script changes commit history, review, and CI. `board` stays standalone — nothing under `workflows/` is required to use `board`, `index.html`, or `brief.html`.

```text
workflows/
├── canonical/
│   ├── commands/{team,ship}.md
│   └── roles/{brief-writer,explorer,implementer,lead,register-sync,reviewer,shipper}.md
├── adapters/
│   ├── __init__.py
│   ├── opencode.py
│   └── antigravity.py
├── skills/feature-brief/{SKILL.md,scripts/,resources/,references/,tests/}
├── install.py
├── wf.py
└── opencode.permissions.jsonc
```

### Install / check / uninstall

`workflows/install.py` is stdlib-only. It renders stamped regular files from `workflows/canonical/` using the selected harness adapter and symlinks `skills/feature-brief` and `wf.py` (as `wf`) into the target directory. It also links the two harness-neutral helper CLIs `register-locate` and `brief-check` by name into `~/.local/bin` (override with `--bin-dir`, skip with `--no-bin`), so every harness shares the same stable commands and skills can call them from any working directory.

```bash
python3 workflows/install.py --dry-run                             # show planned actions, write nothing
python3 workflows/install.py                                       # render + link into ~/.config/opencode
python3 workflows/install.py --harness antigravity                 # render + link into ~/.gemini/config/plugins/agent-monitor-workflows
python3 workflows/install.py --bin-dir /path/to/bin                # PATH directory for register-locate/brief-check (default ~/.local/bin)
python3 workflows/install.py --no-bin                              # skip the PATH CLIs entirely
python3 workflows/install.py --tier-model fast=openai/gpt-5-mini   # bind a model to a canonical tier (repeatable)
python3 workflows/install.py --check                               # verify rendered files (drift) and symlinks
python3 workflows/install.py --uninstall                           # remove only generated files and repo symlinks
python3 workflows/install.py --target /path/to/config              # alternate target
```

- **Harnesses & layouts:**
  - `opencode` (default target `~/.config/opencode`): writes `commands/*.md` and `agents/*.md`, and symlinks `skills/feature-brief` and `wf`.
  - `antigravity` (default target `~/.gemini/config/plugins/agent-monitor-workflows`): writes `plugin.json`, `skills/{team,ship}/SKILL.md`, and `agents/*.md`, and symlinks `skills/feature-brief` and `wf`.
- **PATH CLIs (harness-neutral, shared):** `register-locate` (issue/brief lookup, next-ID minting, `--check-partition`) and `brief-check` (one-shot brief checker) are linked straight at `workflows/skills/feature-brief/scripts/*.py` and shared by every harness, so canonical prompts and skill docs name the same commands and `{{SKILL_DIR_BINDING}}` survives only as a documented fallback. Both work from any cwd; `register-locate` uses explicit `--project-json`/`--vault-root` first, then `AGENT_MONITOR_DIR`/`BOARD_DIR`, then `.team-status/project.json` discovered upward from the current directory, and exits `2` when no workspace is found.
- **Compile-time runtime primitives:** Canonical prompts carry abstract `{{...}}` tokens for harness runtime APIs (board presentation, operator choice pickers, child Q&A continuation, worktree scoping, and `feature-brief` skill loading). Each adapter binds its concrete native primitives via `RuntimePrimitives` at render time (`opencode`: `browser.tabs.open`, `question`, `sessionID` resume, shell `workdir`, skill loader; `antigravity`: URL-only board, `ask_question`, `send_message`/`conversationId`, `run_command` + `cd`, `read_file` on `SKILL.md`; `fallback_primitives()` provides a portable baseline for harnesses without browser tabs, session resumption, or a picker).
- **Model tiers:** Canonical roles declare `tier: fast|default`. Adapters omit `model:` unless `--tier-model TIER=MODEL` is passed (repeatable for `fast` and `default`).
- **Generated stamps & backups:** Rendered markdown files carry an HTML comment stamp (`<!-- GENERATED BY agent-monitor workflows/install.py ... -->`) immediately after their frontmatter. Re-running install updates drifted generated files (`UPDATE`) in place without creating a backup; before replacing any unmanaged file, directory, or foreign/legacy symlink, the installer moves it to `<target>/.agent-monitor-backup-<YYYYMMDD-HHMMSS>/<relpath>`. It never touches unrelated files or `opencode.jsonc`.
- **Idempotent & drift checks:** Re-running install leaves up-to-date files and links untouched (`OK`) and creates no extra backups. `--check` reports `OK`, `MISSING`, `DRIFT`, `UNMANAGED`, `WRONG-TARGET`, or `REPO-INTERNAL`, exiting `0` only when all items match. `--uninstall` removes only generated files carrying the marker (or exact `plugin.json`) and symlinks resolving under `workflows/`, skipping user files, foreign symlinks, and backup directories.
- **Permissions are manual (OpenCode):** `workflows/opencode.permissions.jsonc` is a documented snippet for the `build` agent (deny all subagents, allow `explorer`). Merge it into your `opencode.jsonc` by hand; the installer never writes that file.

### `wf` CLI (preflight, gates, worktrees)

`wf.py` installs as `~/.config/opencode/wf` and replaces freehand git-worktree and gate plumbing. It reads `project.json` and never writes it; errors print `wf: <message>` and exit `2` for usage/profile problems, `1` for runtime/gate/merge failures.

```bash
python3 ~/.config/opencode/wf preflight --items "<ids>" --repo "<repo>"
python3 ~/.config/opencode/wf gate <repo> --targeted [--tail 0]
python3 ~/.config/opencode/wf worktree add <batch> <repo> <item> <pinned-sha> [--lane A]
python3 ~/.config/opencode/wf worktree merge <batch> <repo> <target> team/<batch>/<source> [...]
python3 ~/.config/opencode/wf worktree merge-base <batch> <repo> <base-branch> <pinned-sha> [--source <branch>]
python3 ~/.config/opencode/wf worktree prune <batch> [--repo <repo>] [--into <branch>] [--include-review]
python3 ~/.config/opencode/wf closeout --batch <batch> [--dry-run]
python3 ~/.config/opencode/wf audit-diff --at <worktree> [--range <base>..HEAD] [--brief <path>] [--json]
python3 ~/.config/opencode/wf handoff --batch <batch> --lane <lane> [--json]
python3 ~/.config/opencode/wf issue new --kind <bug|drift|idea> --title "<topic>" [--repo <repo>]
```

- `preflight` prints stable `KEY: value` facts plus appended `CLAIMS:` (`board check`) and `OPEN-ITEMS:` (`register_locate.py`) blocks. It never prints an all-clear line; a claim conflict is data (`CLAIMS-EXIT: 1`), not a preflight failure.
- `gate` always prints the exact command, exit code, and raw stdout/stderr tails, then `COUNT: <n|unknown> MIN: <n>` and `RESULT: PASS|FAIL`. `0` tests always fail; an unparsed count fails unless `--allow-unknown-count` (or `allow_unknown_count: true`) downgrades it to `COUNT-WARN`. Set `count_regex` per repo when the test runner's summary does not match the built-ins.
- `worktree add` derives its path only from `worktrees.root`, pins the resolved full SHA, links `link_env` files, and (with `--lane`) records the worktree on the board. `merge` aborts and lists conflicting paths on the first conflict; `merge-base` refuses a moved base or dirty tree and never stashes or forces, merging `team/<batch>/review` by default or the branch named by `--source` (a single-item `/ship` run) with the same pinned-SHA and clean-tree checks; `prune` only removes merged, clean worktrees with `git worktree remove` + lowercase `git branch -d`, keeps `team/<batch>/review` unless `--include-review`, and is batch-scoped, so a ship batch needs no review branch.
- `closeout` applies one deterministic Phase 4 pass for a `team` batch: it patches `state`/`branch`/`fix_commit`/`updated` in each resolved item's note, enforces zero wikilinks when `issues.forbid_wikilinks` is set, archives merged lane briefs under `briefs.archive_dir`, and refreshes the board `--brief` pointer. Archive moves re-check the destination at execute time, never overwrite an existing entry, fall back to copy+fsync+replace across filesystems, and refresh a lane's `--brief` pointer only to an archive path that exists. It dispatches on `closeout.adapter` (`obsidian-frontmatter`/`register-sync` patch notes; `in-repo`/`none` archive and refresh pointers only, leaving the issue record manual, reported as `skipped`). Items are resolved only when every owning lane is `e`, every `AUD` lane is `d`, and each owning lane has a non-empty `closeout/<lane>.md`; otherwise a `HOLD:` line leaves the note untouched. `--dry-run` prints the same classification plus one `PLAN:` line per mutation and writes nothing. Exit codes: `0` clean (HOLDs are data), `1` hard error (missing/ambiguous note, wikilinks, archive collision, board failure), `2` usage/profile/status, non-team batch, or unsupported adapter.
- `audit-diff` is a fail-only pre-review tripwire run before a diff reviewer: it reports a dirty working tree, added lines carrying a machine-local personal path or a secret, changed paths outside the brief's `Target Files`/`Test Files`/`Files` lists (only with `--brief` and `--range`), and in-repo issue/brief records unless `issues.adapter` starts with `in-repo`. A clean run prints nothing (no `PASS` line); `--json` is for machine use only and must never be pasted into the reviewer prompt. A line carrying `audit-diff: allow` is exempt from the personal-path and secret checks only. Exit codes: `0` clean, `1` violations (all printed), `2` usage/profile/`--at`/`--range`/brief problem.
- `handoff` prints a lane's mechanical coordinates from `project.json` + `<batch>/status.json` as stable `KEY: value` lines (`BATCH`/`LANE`/`ITEMS`/`REPO`/`WORKTREE`/`BRANCH`/`BASE-SHA`/`BRIEF`/`CLOSEOUT-FILE`/gates/`TEST-SCOPE`/`BASELINE`/`UPSTREAM`/`SLICE`): it derives defaults (`team/<batch>/<item>`, the pinned base) instead of retyping them, falls back to `.github/workflows` `run:` commands when a repo has no gate keys, and never emits design context or brief prose — the only brief read is a literal `TEST SCOPE:` line. `--json` is machine-only. Exit codes: `0` success, `2` usage/profile/status/unknown lane.
- `issue new` allocates the next ID from `issues.id_prefixes` plus legacy floors, renders the standard frontmatter/meta/skeleton and creates the note in exclusive mode, so an existing note is never overwritten (`refusing to overwrite existing note`, exit `1`); `--repo` is required for `nested` and rejected for `flat`; `--dry-run` prints `DRY-RUN <ID> <path>` plus the note and writes nothing, `--json` is machine-only; exit codes `0` success, `1` write/overwrite failure, `2` usage/profile.

### Workflow tests

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s workflows/skills/feature-brief/tests -v
```

The workflow skill tests are stdlib `unittest` (ported from the original pytest suite), so CI needs no extra dependencies.

---

## Cross-Agent Isolation Guardrails

1. **Session ownership (`sessions.json`):** every `init` / `register` / `agent start` binds the active session ID (`AGENT_MONITOR_SESSION_ID`, or auto-detected `OPENCODE_SESSION_ID` / `CLAUDE_SESSION_ID` / `CODEX_SESSION_ID` / `ANTIGRAVITY_CONVERSATION_ID`) to that run.
2. **Cross-session mutation block:** a session bound to run `A` is refused from mutating run `B`, even if `--batch B` is passed (read-only `show` / `check` remain allowed).
3. **Fail-closed `current` fallback:** if no session ID env var is set and no `--batch` is given, mutating commands refuse to guess `.team-status/current` whenever >1 live run is active.
4. **Safe `board use`:** refuses to rebind a session that already owns a live run, and never overwrites `.team-status/current` when a session ID env var is set.
5. **Active item claim lock:** `init`, `register`, `agent start`, and `--add` parse uppercase tracker IDs (`JIRA-42`, `GH-99`, `LIN-7`, `BUG-186`, `BUG-187,188`, `EX-IDEA-019`, etc., or `AGENT_MONITOR_ITEM_REGEX`) and hard-block collisions with live runs (`done: false` and updated `<12h` ago) unless `--allow-overlap` is explicitly passed. Stale open runs (`>12h`) warn instead of deadlocking.
6. **Protected `--force`:** `board init --force` refuses to overwrite a live run owned by another session.
7. **Shared-repo visibility:** concurrent live runs targeting the same repo trigger a stderr warning in `board` and an amber banner on the Workspace Monitor.

---

## States Reference

Each code describes one lane's own progress. The board stores no relation between
lanes and has no dependency model: nothing auto-advances when another lane reaches
`d`. Cross-lane sequencing is the orchestrator's job.

| Code | Label | Meaning |
|---|---|---|
| `q` | `queued` | Not started yet — the lead decides when to start it |
| `b` | `briefing` | Brief authoring in flight |
| `w` | `brief-ready` | Brief `READY` (or `BRIEF: direct`), waiting for an implementer slot |
| `r` | `implementing` | Implementation / active agent work in flight |
| `a` | `reviewing` | Diff/code audit in flight (`AUD` lanes); non-terminal |
| `v` | `revising` | Repair pass after an approved `NEEDS-FIX`; an `AUD` lane returns to `a` for re-audit |
| `d` | `done` | Implementation committed (or meta lane `INT`/`AUD`/`M-*`/`SYNC` complete) — never used for finished briefs |
| `x` | `failed` | Blocked or failed |
| `e` | `merged` | Merged into pair-merge or review branch |

Lanes at `d` with evidence appear in the batch view's **Ready to merge** queue (oldest first), showing their `board verify-base` status (`ok` / `moved` / `unknown` / never verified).

Failed lanes can be reset with `board retry LANE [--batch B] [--note T] [--keep-session]`: it moves `x` → `q`, clears stale `evidence`/`activity`/`heartbeat_at`/`session` (unless `--keep-session`), keeps `items`/`brief`/`branch`/`worktree`, and appends a `retry` history event — history is never truncated.

---

## Development & Testing

`AGENTS.md` documents the package size and dependency constraints enforced by
the test suite: every `board`/`agent_monitor/*.py` file must stay at or under 500
lines and use only stdlib imports. Files at the ceiling must be split into a new
module rather than appended to.

Run both unit test suites (matching `.github/workflows/test.yml`):

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s workflows/skills/feature-brief/tests -v
```

Lint runs in its own workflow (`.github/workflows/lint.yml`) on every pull
request: ruff (lint rules), codespell, and zizmor (GitHub Actions security
audit). Tool versions are pinned in the workflow; configuration lives in
`pyproject.toml` (`[tool.ruff]`) and `.github/zizmor.yml`. Run the same checks
locally:

```bash
ruff check .
codespell
zizmor --offline --min-confidence high .github/workflows
```

The ruff target is Python 3.9 with `E4,E7,E9,F,I,B,UP` selected; `E741`,
`E701`/`E702` (deliberate one-liners) and `E501` are not enforced yet. zizmor
allows version-tag action refs (`ref-pin`); SHA pinning is tracked under
CI-IDEA-007. Note that `agent_monitor/state.py` re-exports `LABELS`, `STATES`
and `TERMINAL_STATES` for other modules — never let `ruff --fix` strip them.

Measure subprocess-aware coverage locally (the `.github/coverage` bootstrap is
loaded by every interpreter, including the `board`/`wf` scripts the tests spawn;
coverage is a dev/CI tool only, never a runtime dependency, and the report
enforces `fail_under` from `.coveragerc`):

```bash
python3 -m pip install "coverage>=7.4,<8"
PYTHONPATH="$PWD/.github/coverage" COVERAGE_PROCESS_START="$PWD/.coveragerc" \
COVERAGE_FILE="$PWD/.coverage" python3 -m unittest discover -s tests
PYTHONPATH="$PWD/.github/coverage" COVERAGE_PROCESS_START="$PWD/.coveragerc" \
COVERAGE_FILE="$PWD/.coverage" python3 -m unittest discover -s workflows/skills/feature-brief/tests
python3 -m coverage combine && python3 -m coverage report
```

Commit messages referencing `BUG-NNN` or `EX-IDEA-NNN` point to items in the maintainer's private issue tracker rather than GitHub Issues.
