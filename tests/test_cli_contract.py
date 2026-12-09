"""Single-place CLI output contract for `board` / `wf` (stdlib only).

Every row below pins one public surface to its producer anchor and the README
prose it mirrors. Assertions use literals (or per-test runtime paths), never
module constants, so renaming a key, label, or usage string fails here.

    surface                       producer                            README
    board zero-arg usage          cli.py:main() L58-62                L86-99
    board subcommand usage        commands.py:_parse_flags L47-67     L86-99
    board --json key sets         show.py:_payload L8-33              L86-99
    project --json shape          profile.py:load_project_profile     L86-99
    wf handoff text/json          handoff.py L57-85, L374-425         L463-482
    wf preflight label order      wf.py:cmd_preflight L524-611        L463-482
    batches.json row schema       state.py:rebuild_index L175-244     L86-99
    exit-code matrix              state.py:die L74-76, wf.py:die L73  L99, L463, L478

`board` has no argparse: a zero-arg invocation exits 2 with `cli.__doc__` on
stderr, and every subcommand treats `--help` as an unknown flag (exit 2). Only
`wf` (argparse) answers `--help` with exit 0. Both warts are pinned as-is.
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD = REPO_DIR / "board"
WF = REPO_DIR / "workflows" / "wf.py"

# board's leading command tokens in cli.__doc__ (21 subcommands, no help action).
COMMAND_TOKENS = {
    "monitor", "serve", "stop", "health", "doctor", "check", "index", "gc",
    "project", "verify-base", "init", "register", "agent", "retry", "pulse",
    "usage", "use", "show", "digest", "compare", "stats",
}

PROJECT_KEYS = [
    "schema_version", "project", "profile", "workspace_root", "invariants_doc",
    "board", "issues", "briefs", "closeout", "worktrees", "repos",
]
ISSUES_KEYS = [
    "adapter", "root", "layout", "state_field", "open_states", "index",
    "id_regex", "id_prefixes", "legacy_archives", "repo_dirs", "forbid_wikilinks",
]

# handoff.py:COORDINATE_LABELS; the --json key set and the text line order/labels.
HANDOFF_KEYS = [
    "batch", "lane", "items", "item", "repo", "repo_path", "worktree", "branch",
    "base_sha", "chained_on", "brief", "closeout_file", "closeout_adapter",
    "lint_gates", "test_gates", "test_gate_targeted", "test_scope",
    "baseline_failures", "upstream", "slice",
]
HANDOFF_LABELS = [
    "BATCH", "LANE", "ITEMS", "ITEM", "REPO", "REPO-PATH", "WORKTREE", "BRANCH",
    "BASE-SHA", "CHAINED-ON", "BRIEF", "CLOSEOUT-FILE", "CLOSEOUT-ADAPTER",
    "LINT-GATE", "TEST-GATE", "TEST-GATE-TARGETED", "TEST-SCOPE", "BASELINE",
    "UPSTREAM", "SLICE",
]

# state.py:rebuild_index() row, in insertion order; optional keys follow.
ROW_KEYS = [
    "batch", "kind", "title", "done", "live", "created", "ts", "updated", "repo", "base",
    "repos", "lane_count", "states", "items", "note", "evidence", "lead_sessions",
]
ROW_TYPES = {
    "batch": str, "kind": str, "title": str, "done": bool, "live": bool,
    "created": int, "ts": int, "updated": str, "repo": str, "base": str, "repos": dict,
    "lane_count": int, "states": dict, "items": list, "note": str,
    "evidence": str, "lead_sessions": list,
}
ROW_OPTIONAL = {"tokens", "burn", "budget", "budget_cost", "meta"}
# status.json-only fields that must never leak into an index row.
ROW_FORBIDDEN = {"usage", "budget_state", "history"}
META_KEYS = {"priorities", "tags", "owners", "merge_status"}

PREFILIGHT_ORDER = [
    "PROFILE", "PROJECT", "WORKSPACE", "BOARD", "WORKTREES", "ISSUES",
    "STATE-FIELD", "OPEN-STATES", "BRIEFS", "ARCHIVE", "CLOSEOUT",
    "READONLY-REPOS", "INVARIANTS",
]

# argv -> stderr fragment, verbatim at base. All exit 2 with empty stdout.
USAGE_ROWS = [
    (["init", "--help"], "unknown init flag '--help'; use [--batch B]"),
    (["register", "--help"], "unknown register flag '--help'; use [--kind ship|agent]"),
    (["agent", "--help"], "unknown agent subcommand '--help'; use start, update, done, or fail"),
    (["agent", "start", "--help"], "unknown agent start flag '--help'; use [--repo R]"),
    (["agent", "update", "--help"], "unknown agent update flag '--help'; use [--batch B]"),
    (["pulse", "--help"], "unknown pulse flag '--help'; use [--batch B]"),
    (["usage", "--help"], "unknown usage argument '--help'; use [--batch B]"),
    (["retry", "--help"],
     "retry needs a lane id: board retry LANE [--batch B] [--note T] [--keep-session]"),
    (["gc", "--help"], "unknown gc flag '--help'; use [--older-than DAYS] [--session SID] [--batch ID] [--dry-run]"),
    (["gc", "--session"], "--session needs a value"),
    (["gc", "--batch"], "--batch needs a value"),
    (["index", "--help"], "bad index argument --help; use [--if-stale]"),
    (["project", "--help"], "unknown project flag '--help'; use [--json]"),
    (["health", "--help"], "unknown health flag '--help'; use board health [--json]"),
    (["doctor", "--help"], "unknown doctor flag '--help'; use board doctor [--json]"),
    (["check", "--help"],
     "bad check argument '--help'; use [--items \"...\"] [--repo r1,r2] [--exclude <batch>]"),
    (["digest", "--help"],
     "unknown digest flag '--help'; use [--since V] [--until V] [--format standup|retro] "
     "[--all] [--json]"),
    (["stats", "--help"], "unknown stats flag '--help'; use [--since V] [--until V] [--json]"),
    (["compare", "--help"],
     "unknown compare flag '--help'; use compare <batchA> <batchB> [--md] [--json]"),
    (["use", "--help"], "no board at"),
    (["verify-base", "--help"], "no board at"),
]

# (runner, argv, rc, case, stdout-detail-or-None, why)
EXIT_CODES = [
    ("board", ["project", "--json"], 0, "valid", None, "read command on a valid profile"),
    ("board", ["show", "--json"], 0, "valid", None, "show on a bound batch"),
    ("board", ["check", "--json"], 0, "valid", None, "no item/repo conflicts"),
    ("board", ["doctor", "--json"], 0, "valid", None, "clean temp workspace"),
    ("wf", ["preflight"], 0, "valid", None, "all profile facts and claims resolve"),
    ("wf", ["handoff", "--batch", "20261208-1200", "--lane", "A", "--json"], 0, "valid",
     None, "lane coordinates on a valid batch"),
    ("board", ["check", "--items", "BUG-1", "--json"], 1, "valid", '"ok": false',
     "live batch already claims the item"),
    ("wf", ["gate", "repo"], 1, "gate-fail", "RESULT: FAIL", "failing test gate"),
    ("board", ["doctor", "--json"], 1, "doctor-error", '"severity": "error"',
     "lane worktree path missing on disk"),
    ("board", [], 2, "valid", None, "no args prints usage"),
    ("board", ["--nope"], 2, "valid", None, "unknown flag is a usage error"),
    ("board", ["-h"], 2, "valid", None, "board has no help action"),
    ("board", ["project", "--json"], 2, "noprofile", None, "no project.json"),
    ("board", ["init", "--batch", "x2", "--repo", "repo", "--base", "main@aaa111",
               "--lanes", "A=BUG-7", "--json"], 2, "valid", None,
     "--json on a mutation requires --dry-run"),
    ("board", ["--batch", "20261208-1200", "show", "--md", "--json"], 2, "valid", None,
     "--md and --json are mutually exclusive"),
    ("wf", ["handoff", "--batch", "20261208-1200", "--lane", "nope"], 2, "valid", None,
     "unknown lane"),
    ("wf", ["preflight"], 2, "noprofile", None, "no profile from a bare temp dir"),
]

BATCH = "20261208-1200"

_SCRUBBED_ENV = (
    "AGENT_MONITOR_SESSION_ID", "OPENCODE_SESSION_ID", "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "BOARD_BATCH",
    "AGENT_MONITOR_DIR", "BOARD_DIR", "AGENT_MONITOR_BRIEFS",
    "BOARD_BRIEFS", "AGENT_MONITOR_WORKTREES", "BOARD_WORKTREES",
    "AGENT_MONITOR_ITEM_REGEX", "AGENT_MONITOR_WATCHER",
    "AGENT_MONITOR_NO_WATCHER",
)


def _env(state_dir, extra_env=None):
    env = {key: value for key, value in os.environ.items() if key not in _SCRUBBED_ENV}
    env["AGENT_MONITOR_DIR"] = str(state_dir)
    env["AGENT_MONITOR_NO_WATCHER"] = "1"
    if extra_env:
        env.update(extra_env)
    return env


def _run(script, args, cwd, state_dir, extra_env=None):
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env=_env(state_dir, extra_env),
    )


def _run_board(args, cwd, state_dir, extra_env=None):
    return _run(BOARD, args, cwd, state_dir, extra_env)


def _run_wf(args, cwd, state_dir, extra_env=None):
    return _run(WF, args, cwd, state_dir, extra_env)


def _init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True,
                   capture_output=True, text=True)
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True,
                       capture_output=True, text=True)
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "base"], check=True,
                   capture_output=True, text=True)
    proc = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
                          check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class _Fixture(unittest.TestCase):
    """Temp workspace with a symlinked board helper and its own board state."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._td.name)
        self.ws = root / "ws"
        self.ws.mkdir()
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        (self.state / "board").symlink_to(BOARD)
        self.wt = root / "worktrees"
        self.wt.mkdir()
        self.vault = root / "vault"
        self.vault.mkdir()
        (self.ws / "prompts").mkdir()

    def tearDown(self):
        self._td.cleanup()

    def write_profile(self, repos=None):
        data = {
            "schema_version": 1,
            "project": "proj",
            "issues": {"adapter": "obsidian-frontmatter", "root": str(self.vault),
                       "layout": "flat"},
            "briefs": {"dir": str(self.ws / "prompts")},
            "closeout": {"adapter": "register-sync"},
            "worktrees": {"root": str(self.wt)},
            "repos": repos or {},
        }
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        return data

    def board(self, *args, expect=None):
        r = _run_board(list(args), self.ws, self.state)
        if expect is not None:
            self.assertEqual(
                r.returncode, expect,
                f"args={args} rc={r.returncode} want={expect}\nout={r.stdout}\nerr={r.stderr}",
            )
        return r

    def wf(self, *args, expect=None):
        r = _run_wf(list(args), self.ws, self.state)
        if expect is not None:
            self.assertEqual(
                r.returncode, expect,
                f"args={args} rc={r.returncode} want={expect}\nout={r.stdout}\nerr={r.stderr}",
            )
        return r

    def init_team(self, batch=BATCH, repo="demo", base="main@aaa111",
                  lanes="A=BUG-1; B=BUG-2", refs=None):
        args = ["init", "--batch", batch]
        if refs:
            args += ["--repos", refs]
        else:
            args += ["--repo", repo, "--base", base]
        args += ["--lanes", lanes]
        return self.board(*args, expect=0)


class UsageContractTests(_Fixture):
    def test_zero_args_prints_docstring_on_stderr(self):
        r = self.board(expect=2)
        self.assertEqual(r.stdout, "")
        self.assertTrue(r.stderr.startswith(
            "board: Workspace-wide agent status board CLI and hardened read-only HTTP server."))
        tokens = set(re.findall(r"(?m)^  board ([a-z][a-z-]*)\b", r.stderr))
        self.assertEqual(tokens, COMMAND_TOKENS)
        for flag in ("--batch", "--brief", "--decision", "--standing", "--priority",
                     "--done", "--dry-run", "AGENT_MONITOR_PORTS"):
            self.assertIn(flag, r.stderr)

    def test_per_command_help_is_an_unknown_flag(self):
        for argv, fragment in USAGE_ROWS:
            with self.subTest(argv=argv):
                r = self.board(*argv)
                self.assertEqual(r.returncode, 2, f"{argv}: {r.stderr}")
                self.assertEqual(r.stdout, "")
                self.assertTrue(r.stderr.startswith("board: "), r.stderr)
                self.assertIn(fragment, r.stderr)

    def test_show_help_without_a_batch(self):
        r = self.board("show", "--help", expect=2)
        self.assertEqual(r.stdout, "")
        self.assertIn("no batch for this shell", r.stderr)

    def test_show_help_with_a_batch(self):
        self.init_team()
        r = self.board("--batch", BATCH, "show", "--help", expect=2)
        self.assertEqual(r.stdout, "")
        self.assertIn("unknown show flag '--help'; use [--md] [--json]", r.stderr)

    def test_stop_help_is_a_noop_success(self):
        r = self.board("stop", "--help", expect=0)
        self.assertIn("no tracked board server running", r.stdout)
        self.assertEqual(r.stderr, "")

    def test_wf_help_surface(self):
        r = self.wf("--help", expect=0)
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].startswith("usage: wf "))
        match = re.search(r"\{([a-z,-]+)\}", lines[0])
        self.assertIsNotNone(match)
        self.assertEqual(
            set(match.group(1).split(",")),
            {"preflight", "gate", "worktree", "closeout", "audit-diff", "handoff", "issue"},
        )
        self.wf("preflight", "--help", expect=0)
        self.wf("handoff", "--help", expect=0)


class JsonContractTests(_Fixture):
    def test_project_json_minimal_profile(self):
        self.write_profile()
        r = self.board("project", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(list(data), PROJECT_KEYS)
        self.assertEqual(list(data["issues"]), ISSUES_KEYS)
        self.assertEqual(
            {key: type(value) for key, value in data.items()},
            {"schema_version": int, "project": str, "profile": str,
             "workspace_root": str, "invariants_doc": type(None), "board": dict,
             "issues": dict, "briefs": dict, "closeout": dict, "worktrees": dict,
             "repos": dict},
        )
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["project"], "proj")
        self.assertEqual(data["profile"], str(self.state / "project.json"))
        self.assertEqual(data["workspace_root"], str(self.ws))
        self.assertIsNone(data["invariants_doc"])
        self.assertEqual(data["board"], {"root": str(self.state)})
        self.assertEqual(data["worktrees"], {"root": str(self.wt)})
        self.assertEqual(data["briefs"], {"dir": str(self.ws / "prompts"),
                                          "archive_dir": str(self.ws / "prompts" / "_archive")})
        self.assertEqual(data["closeout"], {"adapter": "register-sync", "doc": None})
        self.assertEqual(data["repos"], {})
        issues = data["issues"]
        self.assertEqual(issues["adapter"], "obsidian-frontmatter")
        self.assertEqual(issues["root"], str(self.vault))
        self.assertEqual(issues["layout"], "flat")
        self.assertEqual(issues["state_field"], "state")
        self.assertEqual(issues["open_states"], ["open", "in-progress"])
        for key in ("index", "id_regex", "id_prefixes", "legacy_archives",
                    "repo_dirs", "forbid_wikilinks"):
            self.assertIsNone(issues[key], key)

    def test_show_md_single_repo_table(self):
        self.write_profile()
        self.init_team()
        r = self.board("show", "--md", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0], "| # | Items | State | Brief | Branch | Evidence | Note |")
        self.assertEqual(lines[1], "|---|---|---|---|---|---|---|")
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[2].count("|"), 8)
        self.assertEqual(
            [cell.strip() for cell in lines[2].split("|")[1:-1]],
            ["A", "BUG-1", "queued", "—", "—", "—", "—"],
        )
        self.assertEqual(
            [cell.strip() for cell in lines[3].split("|")[1:-1]],
            ["B", "BUG-2", "queued", "—", "—", "—", "—"],
        )

    def test_show_md_multi_repo_table(self):
        self.write_profile()
        self.init_team(refs="a=main@x; b=main@y")
        r = self.board("show", "--md", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual(
            lines[0], "| # | Repo | Items | State | Brief | Branch | Evidence | Note |")
        self.assertEqual(lines[1], "|---|---|---|---|---|---|---|---|")
        self.assertEqual(len(lines), 4)
        for line in lines[2:]:
            self.assertEqual(line.count("|"), 9)
            self.assertEqual(
                [cell.strip() for cell in line.split("|")[1:-1]],
                [line.split("|")[1].strip(), "—", line.split("|")[3].strip(), "queued",
                 "—", "—", "—", "—"],
            )

    def test_show_md_and_json_are_mutually_exclusive(self):
        self.write_profile()
        self.init_team()
        r = self.board("--batch", BATCH, "show", "--md", "--json", expect=2)
        self.assertEqual(r.stdout, "")
        self.assertIn("show --md and --json are mutually exclusive", r.stderr)

    def test_wf_handoff_json_contract(self):
        self.write_profile()
        self.init_team(lanes="A=BUG-1")
        r = self.wf("handoff", "--batch", BATCH, "--lane", "A", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(set(data), set(HANDOFF_KEYS))
        self.assertEqual(len(data), len(HANDOFF_KEYS))
        for key, value in data.items():
            if isinstance(value, list):
                self.assertTrue(all(isinstance(entry, str) for entry in value), key)
            else:
                self.assertTrue(value is None or isinstance(value, str), key)
        self.assertEqual(data["batch"], BATCH)
        self.assertEqual(data["lane"], "A")
        self.assertEqual(data["items"], "BUG-1")
        self.assertEqual(data["item"], "BUG-1")
        self.assertEqual(data["repo"], "demo")
        self.assertEqual(data["base_sha"], "aaa111")
        self.assertEqual(data["branch"], f"team/{BATCH}/BUG-1")
        self.assertEqual(data["worktree"], str(self.wt / BATCH / "demo" / "BUG-1"))
        self.assertEqual(data["closeout_file"],
                         str(self.state / BATCH / "closeout" / "A.md"))
        self.assertEqual(data["closeout_adapter"], "register-sync")
        self.assertEqual(data["test_scope"], "targeted")
        for key in ("repo_path", "chained_on", "brief", "lint_gates", "test_gates",
                    "test_gate_targeted", "baseline_failures", "upstream", "slice"):
            self.assertIsNone(data[key], key)

    def test_wf_handoff_text_labels(self):
        self.write_profile()
        self.init_team(lanes="A=BUG-1")
        r = self.wf("handoff", "--batch", BATCH, "--lane", "A", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), len(HANDOFF_KEYS))
        for line in lines:
            self.assertRegex(line, r"^[A-Z][A-Z-]+: ")
        self.assertEqual([line.split(":", 1)[0] for line in lines], HANDOFF_LABELS)
        for placeholder in ("(unset)", "(none)", "(none recorded)", "(unconfigured)"):
            self.assertTrue(
                any(line.endswith(f": {placeholder}") for line in lines), placeholder)

    def test_wf_preflight_label_order(self):
        sha = _init_git_repo(pathlib.Path(self._td.name) / "repo")
        self.write_profile(repos={"repo": {"path": str(pathlib.Path(self._td.name) / "repo"),
                                          "base": f"main@{sha}"}})
        r = self.wf("preflight", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual([line.split(":", 1)[0] for line in lines[:13]], PREFILIGHT_ORDER)
        for line in lines:
            if not line.startswith("  "):
                self.assertRegex(line, r"^[A-Z][A-Z-]*:( |$)")
        labels = [line.split(":", 1)[0] for line in lines]
        self.assertLess(labels.index("INVARIANTS"), labels.index("CLAIMS"))
        self.assertLess(labels.index("CLAIMS"), labels.index("CLAIMS-EXIT"))
        self.assertLess(labels.index("CLAIMS-EXIT"), labels.index("OPEN-ITEMS"))
        claims_exit = next(line for line in lines if line.startswith("CLAIMS-EXIT: "))
        self.assertIn(claims_exit.split(": ", 1)[1], {"0", "1"})
        self.assertNotIn("PASS", lines)
        self.assertNotIn("OK", lines)


class BatchesIndexSchemaTests(_Fixture):
    def test_batches_index_plain_row_schema(self):
        self.write_profile()
        self.init_team()
        self.board("register", "--kind", "ship", "--repo", "demo", "--items", "BUG-9",
                   "--id", "ship-1", expect=0)
        self.board("index", expect=0)
        payload = json.loads((self.state / "batches.json").read_text())
        self.assertEqual(list(payload), ["ts", "updated", "batches", "thresholds", "alerts"])
        self.assertIsInstance(payload["ts"], int)
        self.assertGreater(payload["ts"], 0)
        self.assertRegex(payload["updated"], r"^\d\d:\d\d$")
        self.assertIsInstance(payload["batches"], list)
        self.assertEqual(len(payload["batches"]), 2)
        self.assertEqual(
            payload["thresholds"],
            {"stale_ms": 43200000, "heartbeat_warn_ms": 300000, "stuck_ms": 900000},
        )
        for key, value in payload["thresholds"].items():
            self.assertIsInstance(value, int, key)
        self.assertIsInstance(payload["alerts"], list)

        rows = {row["batch"]: row for row in payload["batches"]}
        self.assertEqual(sorted(rows), ["20261208-1200", "ship-1"])
        expected_items = {"20261208-1200": ["BUG-1", "BUG-2"], "ship-1": ["BUG-9"]}
        for batch, row in rows.items():
            self.assertEqual([key for key in row if key in ROW_KEYS], ROW_KEYS, batch)
            self.assertLessEqual(set(row) - set(ROW_KEYS), ROW_OPTIONAL, batch)
            for key, kind in ROW_TYPES.items():
                self.assertIsInstance(row[key], kind, f"{batch}.{key}")
            self.assertEqual(row["lane_count"], sum(row["states"].values()), batch)
            self.assertEqual(row["items"], expected_items[batch])
            self.assertEqual(row["items"], sorted(row["items"]), batch)
            self.assertTrue(all(isinstance(k, str) and isinstance(v, int)
                                for k, v in row["states"].items()), batch)
            self.assertTrue(all(isinstance(k, str) and isinstance(v, str)
                                for k, v in row["repos"].items()), batch)
            self.assertTrue(all(isinstance(item, str) for item in row["lead_sessions"]))
            self.assertFalse(ROW_FORBIDDEN & set(row), batch)
            for key in ("tokens", "burn", "budget", "budget_cost", "meta"):
                self.assertNotIn(key, row, f"{batch} unexpectedly carries {key}")
        self.assertEqual(rows["20261208-1200"]["kind"], "team")
        self.assertEqual(rows["ship-1"]["kind"], "ship")
        self.assertEqual(rows["20261208-1200"]["base"], "main@aaa111")
        self.assertEqual(rows["20261208-1200"]["repos"], {"demo": "main@aaa111"})

    def test_batches_index_metadata_rollup(self):
        self.write_profile()
        self.init_team()
        self.board("index", expect=0)
        plain = json.loads((self.state / "batches.json").read_text())["batches"][0]
        self.assertNotIn("meta", plain)

        self.board("--batch", BATCH, "--priority", "A", "p1", "--tags", "A", "ui,cli",
                   "--owner", "A", "alice", "--merge-status", "A", "merged", expect=0)
        self.board("index", expect=0)
        row = next(item for item in json.loads(
            (self.state / "batches.json").read_text())["batches"] if item["batch"] == BATCH)
        self.assertEqual(
            row["meta"],
            {"priorities": ["p1"], "tags": ["cli", "ui"], "owners": ["alice"],
             "merge_status": {"merged": 1}},
        )
        self.assertLessEqual(set(row["meta"]), META_KEYS)
        self.assertFalse(ROW_FORBIDDEN & set(row))
        if "tokens" in row:
            self.assertIsInstance(row["tokens"]["in"], int)
            self.assertIsInstance(row["tokens"]["out"], int)
        if "burn" in row:
            self.assertIsInstance(row["burn"]["rate"], float)
            if "eta_ms" in row["burn"]:
                self.assertIsInstance(row["burn"]["eta_ms"], int)


class ExitCodeMatrixTests(unittest.TestCase):
    """0 = success, 1 = findings, 2 = usage or state problem (README L99, L463)."""

    def _case(self, case, root):
        ws = root / "ws"
        ws.mkdir()
        state = ws / ".team-status"
        state.mkdir()
        (state / "board").symlink_to(BOARD)
        wt = root / "worktrees"
        wt.mkdir()
        (ws / "prompts").mkdir()
        if case == "noprofile":
            return ws, state
        repos = {}
        sha = "aaa111"
        if case != "doctor-error":
            sha = _init_git_repo(root / "repo")
            repos = {"repo": {"path": str(root / "repo"), "base": f"main@{sha}",
                              "lint_gate": "true",
                              "test_gate": "python3 -c 'import sys; sys.exit(1)'"}}
        profile = {
            "schema_version": 1,
            "project": "proj",
            "issues": {"adapter": "obsidian-frontmatter", "root": str(root / "vault"),
                       "layout": "flat"},
            "briefs": {"dir": str(ws / "prompts")},
            "closeout": {"adapter": "register-sync"},
            "worktrees": {"root": str(wt)},
            "repos": repos,
        }
        (root / "vault").mkdir()
        (state / "project.json").write_text(json.dumps(profile), encoding="utf-8")
        init = _run_board(["init", "--batch", BATCH, "--repo", "repo",
                           "--base", f"main@{sha}", "--lanes", "A=BUG-1; B=BUG-2"],
                          ws, state)
        self.assertEqual(init.returncode, 0, init.stderr)
        if case == "doctor-error":
            broken = _run_board(["--batch", BATCH, "--worktree", "A",
                                 str(root / "does-not-exist")], ws, state)
            self.assertEqual(broken.returncode, 0, broken.stderr)
        return ws, state

    def test_exit_code_matrix(self):
        for runner, argv, want, case, detail, why in EXIT_CODES:
            with self.subTest(argv=argv, want=want, why=why):
                with tempfile.TemporaryDirectory() as td:
                    ws, state = self._case(case, pathlib.Path(td))
                    if runner == "board":
                        r = _run_board(argv, ws, state)
                    else:
                        r = _run_wf(argv, ws, state)
                    self.assertEqual(
                        r.returncode, want,
                        f"{runner} {argv} -> {r.returncode} (want {want}, {why})\n"
                        f"out={r.stdout}\nerr={r.stderr}",
                    )
                    if want == 2:
                        self.assertEqual(r.stdout, "", f"{runner} {argv}")
                        prefix = "board: " if runner == "board" else "wf: "
                        self.assertTrue(r.stderr.startswith(prefix), r.stderr)
                    if detail:
                        self.assertIn(detail, r.stdout)


if __name__ == "__main__":
    unittest.main()
