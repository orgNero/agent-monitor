"""Tests for workflows/wf.py (stdlib only, no live services)."""

import contextlib
import errno
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WF = REPO_DIR / "workflows" / "wf.py"
BOARD = REPO_DIR / "board"

# In-process import for unit-level helpers (the CLI itself stays subprocess-only).
if str(REPO_DIR / "workflows") not in sys.path:
    sys.path.insert(0, str(REPO_DIR / "workflows"))
import closeout  # noqa: E402
import wf as wf_module  # noqa: E402
import audit_diff  # noqa: E402
import handoff  # noqa: E402


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
    )


def init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def commit_file(repo, rel, text, message):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "--short", "HEAD").stdout.strip()


class WfFixture(unittest.TestCase):
    """Shared temp workspace/profile fixtures; carries no tests of its own."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._td.name)
        self.ws = root / "ws"
        self.ws.mkdir()
        self.repo = init_repo(root / "repo")
        self.vault = root / "vault"
        self.vault.mkdir()
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        (self.state / "board").symlink_to(BOARD)
        self.wt = root / "worktrees"
        self.wt.mkdir()
        self.base_sha = git(self.repo, "rev-parse", "--short", "HEAD").stdout.strip()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("AGENT_MONITOR_DIR", "BOARD_DIR")
        }
        self.write_profile()

    def tearDown(self):
        self._td.cleanup()

    def write_profile(self, repos=None, worktrees=True, closeout_adapter="register-sync", forbid_wikilinks=None, issues_adapter="obsidian-frontmatter", link_env=None):
        if repos is None:
            repos = {"repo": {"path": str(self.repo), "base": f"main@{self.base_sha}"}}
        if link_env is not None:
            for entry in repos.values():
                if isinstance(entry, dict):
                    entry.setdefault("link_env", link_env)
        issues = {"adapter": issues_adapter, "root": str(self.vault), "layout": "flat"}
        if forbid_wikilinks is not None:
            issues["forbid_wikilinks"] = forbid_wikilinks
        data = {
            "schema_version": 1,
            "project": "proj",
            "issues": issues,
            "briefs": {"dir": str(self.ws / "prompts")},
            "closeout": {"adapter": closeout_adapter},
            "repos": repos,
        }
        if worktrees:
            data["worktrees"] = {"root": str(self.wt)}
        (self.ws / "prompts").mkdir(exist_ok=True)
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        return data

    def repo_entry(self, **overrides):
        entry = {
            "path": str(self.repo),
            "base": f"main@{self.base_sha}",
            "lint_gate": "echo lint-ok",
            "test_gate": "echo 'Ran 3 tests in 0.01s'",
        }
        entry.update(overrides)
        return entry

    def run_wf(self, *args, cwd=None, expect=None, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(WF), *args],
            capture_output=True,
            text=True,
            cwd=str(cwd or self.ws),
            env=env,
        )
        if expect is not None:
            self.assertEqual(
                proc.returncode,
                expect,
                f"args={args} rc={proc.returncode} want={expect}\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}",
            )
        return proc

    def run_board(self, *args, expect=None):
        env = dict(self.env)
        env["AGENT_MONITOR_DIR"] = str(self.state)
        proc = subprocess.run(
            [sys.executable, str(BOARD), *args],
            capture_output=True,
            text=True,
            cwd=str(self.ws),
            env=env,
        )
        if expect is not None:
            self.assertEqual(
                proc.returncode,
                expect,
                f"args={args} rc={proc.returncode} want={expect}\nOUT:\n{proc.stdout}\nERR:\n{proc.stderr}",
            )
        return proc

    def add_worktree(self, item, batch="b", lane=None):
        args = ["worktree", "add", batch, "repo", item, self.base_sha]
        if lane:
            args += ["--lane", lane]
        return self.run_wf(*args, expect=0)

    # ------------------------------------------------------------------
    # closeout fixtures
    # ------------------------------------------------------------------

    def init_batch(self, lanes="C=BUG-1; AUD=audit", batch="b"):
        self.run_board(
            "init", "--batch", batch, "--repo", "repo",
            "--base", f"main@{self.base_sha}", "--lanes", lanes, expect=0,
        )
        return batch

    def set_lane(self, lane, batch="b", **fields):
        for key, value in fields.items():
            self.run_board("--batch", batch, f"--{key}", lane, str(value), expect=0)

    def write_note(self, item, body="Body line.\n", state="open", frontmatter=True):
        path = self.vault / "ideas" / f"{item} — topic.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not frontmatter:
            path.write_text(body, encoding="utf-8")
            return path
        path.write_text(
            "---\n"
            f"id: {item}\n"
            "kind: idea\n"
            f"state: {state}\n"
            "severity: medium\n"
            "project: proj\n"
            "fix_commit:\n"
            "created: 2026-01-01 00:00\n"
            "updated: 2026-01-01 00:00\n"
            "---\n"
            "\n"
            f"{body}",
            encoding="utf-8",
        )
        return path

    def write_brief(self, name="BUG-1-brief.md", text="# brief\n"):
        path = self.ws / "prompts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_closeout(self, lane, batch="b", text="Reviewed: shipped mechanism.\n"):
        path = self.state / batch / "closeout" / f"{lane}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class WfTestCase(WfFixture):
    # ------------------------------------------------------------------
    # preflight
    # ------------------------------------------------------------------

    def test_preflight_missing_profile_exits_2(self):
        empty = pathlib.Path(self._td.name) / "empty"
        empty.mkdir()
        proc = self.run_wf("preflight", cwd=empty, expect=2)
        self.assertIn("no .team-status/project.json", proc.stderr)

    def test_preflight_invalid_profile_exits_2(self):
        data = json.loads((self.state / "project.json").read_text(encoding="utf-8"))
        data["schema_version"] = 2
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        proc = self.run_wf("preflight", expect=2)
        self.assertIn("schema_version must be the integer 1", proc.stderr)

    def test_preflight_prints_facts_dirty_and_claims(self):
        (self.repo / "dirty.txt").write_text("x", encoding="utf-8")
        proc = self.run_wf("preflight", expect=0)
        out = proc.stdout
        for key in (
            "PROFILE:", "PROJECT: proj", "WORKSPACE:", "BOARD:", "WORKTREES:",
            "STATE-FIELD: state", "OPEN-STATES: open, in-progress",
            "BRIEFS:", "ARCHIVE:", "CLOSEOUT: register-sync",
        ):
            self.assertIn(key, out)
        self.assertIn(f"ISSUES: {self.vault} [flat]", out)
        self.assertIn("REPO: repo", out)
        self.assertIn("ORIGIN: profile", out)
        self.assertIn("BRANCH: main", out)
        self.assertIn(f"DECLARED: main@{self.base_sha}", out)
        self.assertIn("BASE-MATCH: yes", out)
        self.assertIn("DIRTY: 1", out)
        self.assertIn("DIRTY-FILE: dirty.txt", out)
        self.assertIn("CLAIMS:", out)
        self.assertIn("CLAIMS-EXIT: 0", out)
        self.assertIn("OPEN-ITEMS:", out)
        self.assertIn("Open issues (0):", out)
        self.assertNotIn("all_clear", out.lower())

    def test_preflight_base_match_no_after_head_moves(self):
        commit_file(self.repo, "file.txt", "moved\n", "move")
        proc = self.run_wf("preflight", expect=0)
        self.assertIn("BASE-MATCH: no", proc.stdout)

    def test_preflight_base_match_no_on_unborn_head(self):
        unborn = pathlib.Path(self._td.name) / "unborn"
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(unborn)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.write_profile(
            repos={"repo": {"path": str(unborn), "base": "HEAD@abc1234"}}
        )
        proc = self.run_wf("preflight", expect=0)
        self.assertIn("BASE-MATCH: no", proc.stdout)

    def test_preflight_includes_workspace_repo(self):
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.ws)],
            check=True,
            capture_output=True,
            text=True,
        )
        git(self.ws, "config", "user.email", "test@example.com")
        git(self.ws, "config", "user.name", "Test")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-q", "-m", "workspace")
        proc = self.run_wf("preflight", expect=0)
        self.assertIn(f"REPO: {self.ws.name}", proc.stdout)
        self.assertIn("ORIGIN: workspace", proc.stdout)

    def test_preflight_non_git_declared_repo_exits_1(self):
        plain = pathlib.Path(self._td.name) / "plain"
        plain.mkdir()
        self.write_profile(repos={"repo": {"path": str(plain), "base": "main@abc1234"}})
        proc = self.run_wf("preflight", expect=1)
        self.assertIn("BRANCH: (not a git work tree)", proc.stdout)

    def test_preflight_readonly_and_invariants_lines(self):
        proc = self.run_wf("preflight", expect=0)
        self.assertIn("READONLY-REPOS: (none)", proc.stdout)
        self.assertIn("INVARIANTS: (unset)", proc.stdout)

        data = json.loads((self.state / "project.json").read_text(encoding="utf-8"))
        data["invariants_doc"] = "docs/invariants.md"
        data["repos"]["repo"]["readonly"] = True
        data["repos"]["other"] = {"path": str(self.repo), "readonly": True}
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        proc = self.run_wf("preflight", expect=0)
        self.assertIn("READONLY-REPOS: other, repo", proc.stdout)
        self.assertIn(
            f"INVARIANTS: {(self.ws / 'docs' / 'invariants.md').resolve()}",
            proc.stdout,
        )

    def test_loader_parity_invalid_profiles_name_same_key(self):
        # One invalid fixture per new key: board project and wf preflight must
        # both exit 2 and name the same key (the loaders cannot share code).
        base_issues = {
            "adapter": "obsidian-frontmatter",
            "root": str(self.vault),
            "layout": "flat",
        }
        cases = [
            ({"invariants_doc": 5}, "invariants_doc"),
            ({"invariants_doc": "   "}, "invariants_doc"),
            ({"issues": {**base_issues, "id_prefixes": "BUG"}}, "issues.id_prefixes"),
            ({"issues": {**base_issues, "id_prefixes": ["bad prefix"]}}, "issues.id_prefixes"),
            ({"issues": {**base_issues, "id_prefixes": ["BUG:x"]}}, "issues.id_prefixes"),
            ({"issues": {**base_issues, "id_prefixes": [{"prefix": "BUG", "floor": -1}]}}, "issues.id_prefixes"),
            ({"issues": {**base_issues, "id_prefixes": [5]}}, "issues.id_prefixes"),
            ({"issues": {**base_issues, "legacy_archives": "legacy.md"}}, "issues.legacy_archives"),
            ({"issues": {**base_issues, "repo_dirs": [5]}}, "issues.repo_dirs"),
            ({"issues": {**base_issues, "forbid_wikilinks": "yes"}}, "issues.forbid_wikilinks"),
            ({"closeout": {"adapter": "register-sync", "doc": 3}}, "closeout.doc"),
            ({"repos": {"repo": {"readonly": "yes"}}}, "repos.repo.readonly"),
            ({"repos": {"repo": {"min_tests": -1}}}, "repos.repo.min_tests"),
            ({"repos": {"repo": {"lint_gate": ""}}}, "repos.repo.lint_gate"),
            ({"repos": {"repo": {"allow_unknown_count": 1}}}, "repos.repo.allow_unknown_count"),
            ({"repos": {"repo": {"link_env": ".venv"}}}, "repos.repo.link_env"),
            ({"repos": {"repo": 5}}, "repos.repo"),
        ]
        for overrides, key in cases:
            with self.subTest(key=key, overrides=overrides):
                data = self.write_profile()
                data.update(overrides)
                (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
                wf_proc = self.run_wf("preflight", expect=2)
                board_proc = self.run_board("project", "--json", expect=2)
                self.assertIn(key, wf_proc.stderr)
                self.assertIn(key, board_proc.stderr)

    def test_loader_parity_valid_profile_with_new_keys(self):
        data = json.loads((self.state / "project.json").read_text(encoding="utf-8"))
        data["invariants_doc"] = "docs/invariants.md"
        data["issues"].update({
            "id_prefixes": ["BUG:100", {"prefix": "EX-IDEA", "floor": 7}],
            "legacy_archives": ["legacy/bugs.md"],
            "repo_dirs": ["repo"],
            "forbid_wikilinks": True,
        })
        data["closeout"]["doc"] = "docs/closeout.md"
        data["repos"]["repo"]["readonly"] = True
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        board_data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        proc = self.run_wf("preflight", expect=0)
        self.assertIn("READONLY-REPOS: repo", proc.stdout)
        self.assertIn(
            f"INVARIANTS: {(self.ws / 'docs' / 'invariants.md').resolve()}",
            proc.stdout,
        )
        self.assertEqual(
            board_data["issues"]["id_prefixes"],
            [{"prefix": "BUG", "floor": 100}, {"prefix": "EX-IDEA", "floor": 7}],
        )
        self.assertEqual(board_data["issues"]["legacy_archives"], ["legacy/bugs.md"])
        self.assertEqual(board_data["issues"]["repo_dirs"], ["repo"])
        self.assertTrue(board_data["issues"]["forbid_wikilinks"])
        self.assertEqual(
            board_data["closeout"]["doc"],
            str((self.ws / "docs" / "closeout.md").resolve()),
        )

    # ------------------------------------------------------------------
    # gate
    # ------------------------------------------------------------------

    def test_gate_pass_prints_command_exit_and_count(self):
        self.write_profile(repos={"repo": self.repo_entry()})
        proc = self.run_wf("gate", "repo", expect=0)
        self.assertIn("LINT-CMD: echo lint-ok", proc.stdout)
        self.assertIn("LINT-EXIT: 0", proc.stdout)
        self.assertIn("TEST-CMD:", proc.stdout)
        self.assertIn("TEST-EXIT: 0", proc.stdout)
        self.assertIn("COUNT: 3   MIN: 1", proc.stdout)
        self.assertIn("RESULT: PASS", proc.stdout)

    def test_gate_lint_fail_and_tests_pass_both_printed(self):
        self.write_profile(
            repos={"repo": self.repo_entry(lint_gate="echo bad; exit 2")}
        )
        proc = self.run_wf("gate", "repo", expect=1)
        self.assertIn("LINT-EXIT: 2", proc.stdout)
        self.assertIn("TEST-EXIT: 0", proc.stdout)
        self.assertIn("COUNT: 3", proc.stdout)
        self.assertIn("RESULT: FAIL", proc.stdout)

    def test_gate_zero_tests_always_fails(self):
        self.write_profile(
            repos={"repo": self.repo_entry(test_gate="echo 'Ran 0 tests in 0.00s'")}
        )
        proc = self.run_wf("gate", "repo", expect=1)
        self.assertIn("COUNT: 0", proc.stdout)
        self.assertIn("RESULT: FAIL", proc.stdout)

    def test_gate_unknown_count_fails_then_allow_passes(self):
        self.write_profile(
            repos={"repo": self.repo_entry(test_gate="echo no summary")}
        )
        failed = self.run_wf("gate", "repo", expect=1)
        self.assertIn("COUNT: unknown", failed.stdout)
        self.assertIn("COUNT-UNKNOWN:", failed.stdout)
        self.assertIn("repos.repo.count_regex", failed.stdout)
        allowed = self.run_wf("gate", "repo", "--allow-unknown-count", expect=0)
        self.assertIn("COUNT-WARN:", allowed.stdout)
        self.assertIn("RESULT: PASS", allowed.stdout)

    def test_gate_missing_config_exits_2(self):
        self.write_profile(repos={"repo": f"main@{self.base_sha}"})
        proc = self.run_wf("gate", "repo", expect=2)
        self.assertIn("must be an object", proc.stderr)

    def test_gate_targeted_falls_back_to_test_gate(self):
        self.write_profile(repos={"repo": self.repo_entry()})
        fallback = self.run_wf("gate", "repo", "--targeted", expect=0)
        self.assertIn("TARGETED: (not configured, using test_gate)", fallback.stdout)
        self.write_profile(
            repos={
                "repo": self.repo_entry(
                    test_gate_targeted="echo 'Ran 5 tests in 0.01s'"
                )
            }
        )
        targeted = self.run_wf("gate", "repo", "--targeted", expect=0)
        self.assertIn("COUNT: 5", targeted.stdout)
        self.assertNotIn("TARGETED:", targeted.stdout)

    def test_gate_lint_only_skips_tests(self):
        self.write_profile(repos={"repo": self.repo_entry(test_gate="exit 1")})
        proc = self.run_wf("gate", "repo", "--lint-only", expect=0)
        self.assertIn("LINT-EXIT: 0", proc.stdout)
        self.assertIn("COUNT: skipped", proc.stdout)
        self.assertNotIn("TEST-CMD:", proc.stdout)
        self.assertIn("RESULT: PASS", proc.stdout)

    def test_gate_custom_count_regex(self):
        self.write_profile(
            repos={
                "repo": self.repo_entry(
                    test_gate="echo TOTAL=4", count_regex=r"TOTAL=(\d+)"
                )
            }
        )
        proc = self.run_wf("gate", "repo", expect=0)
        self.assertIn("COUNT: 4", proc.stdout)

    def test_gate_at_worktree_uses_worktree_cwd(self):
        self.write_profile(repos={"repo": self.repo_entry(lint_gate="pwd")})
        self.add_worktree("A")
        path = (self.wt / "b" / "repo" / "A").resolve()
        proc = self.run_wf("gate", "repo", "--at", str(path), "--lint-only", expect=0)
        self.assertIn(f"PATH: {path}", proc.stdout)
        self.assertIn(str(path), proc.stdout)
        self.assertIn("RESULT: PASS", proc.stdout)

    def test_gate_at_rejects_non_git_path(self):
        self.write_profile(repos={"repo": self.repo_entry()})
        plain = pathlib.Path(self._td.name) / "plain"
        plain.mkdir()
        proc = self.run_wf("gate", "repo", "--at", str(plain), expect=2)
        self.assertIn("not a git work tree", proc.stderr)

    # ------------------------------------------------------------------
    # worktree add
    # ------------------------------------------------------------------

    def test_worktree_add_absolute_branch_and_env_link(self):
        (self.repo / ".venv").mkdir()
        full_sha = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        proc = self.run_wf("worktree", "add", "b", "repo", "A", self.base_sha, expect=0)
        path = self.wt / "b" / "repo" / "A"
        self.assertIn(f"WORKTREE: {path}", proc.stdout)
        self.assertIn("BRANCH: team/b/A", proc.stdout)
        self.assertIn(f"BASE: {full_sha}", proc.stdout)
        self.assertTrue(path.is_dir())
        self.assertTrue((path / ".venv").is_symlink())
        self.assertEqual((path / ".venv").resolve(), (self.repo / ".venv").resolve())
        branch = git(self.repo, "rev-parse", "--verify", "refs/heads/team/b/A")
        self.assertEqual(branch.returncode, 0)

    def test_worktree_add_rejects_dotdot_component(self):
        proc = self.run_wf("worktree", "add", "b", "repo", "../A", self.base_sha, expect=2)
        self.assertIn("invalid item", proc.stderr)

    def test_worktree_add_rejects_duplicate_branch(self):
        self.run_wf("worktree", "add", "b", "repo", "A", self.base_sha, expect=0)
        proc = self.run_wf("worktree", "add", "b", "repo", "A", self.base_sha, expect=1)
        self.assertIn("already exists", proc.stderr)

    def test_worktree_add_refuses_path_inside_repo(self):
        self.write_profile(
            repos={"repo": {"path": str(self.repo), "base": f"main@{self.base_sha}"}},
        )
        data = json.loads((self.state / "project.json").read_text(encoding="utf-8"))
        data["worktrees"] = {"root": str(self.repo / ".wt")}
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        proc = self.run_wf("worktree", "add", "b", "repo", "A", self.base_sha, expect=2)
        self.assertIn("resolves inside repo", proc.stderr)

    def test_worktree_add_records_board_lane(self):
        env = dict(self.env)
        env["AGENT_MONITOR_DIR"] = str(self.state)
        subprocess.run(
            [
                sys.executable, str(self.state / "board"), "init",
                "--batch", "b", "--repo", "repo",
                "--base", f"main@{self.base_sha}", "--lanes", "A=BUG-1",
            ],
            check=True, capture_output=True, text=True, cwd=str(self.ws), env=env,
        )
        self.run_wf("worktree", "add", "b", "repo", "A", self.base_sha, "--lane", "A", expect=0)
        status = json.loads((self.state / "b" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["lanes"][0]["worktree"], str(self.wt / "b" / "repo" / "A"))

    # ------------------------------------------------------------------
    # worktree merge
    # ------------------------------------------------------------------

    def test_worktree_merge_clean_two_parents(self):
        self.add_worktree("T")
        self.add_worktree("A")
        commit_file(self.wt / "b" / "repo" / "A", "file.txt", "A\n", "A change")
        proc = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/A", expect=0
        )
        self.assertIn("MERGED: team/b/A ->", proc.stdout)
        self.assertIn("HEAD:", proc.stdout)
        parents = git(self.wt / "b" / "repo" / "T", "rev-list", "--parents", "-n", "1", "HEAD")
        self.assertEqual(len(parents.stdout.split()), 3)

    def test_worktree_merge_conflict_aborts_and_lists_paths(self):
        self.add_worktree("T")
        self.add_worktree("A")
        self.add_worktree("B")
        commit_file(self.wt / "b" / "repo" / "A", "file.txt", "A\n", "A change")
        commit_file(self.wt / "b" / "repo" / "B", "file.txt", "B\n", "B change")
        self.run_wf("worktree", "merge", "b", "repo", "T", "team/b/A", expect=0)
        proc = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/B", expect=1
        )
        self.assertIn("CONFLICT: file.txt", proc.stdout)
        self.assertIn("MERGE: FAILED (aborted;", proc.stdout)
        merge_head = git(self.wt / "b" / "repo" / "T", "rev-parse", "-q", "--verify", "MERGE_HEAD")
        self.assertNotEqual(merge_head.returncode, 0)

    def test_worktree_merge_dirty_target_refused(self):
        self.add_worktree("T")
        self.add_worktree("A")
        (self.wt / "b" / "repo" / "T" / "untracked.txt").write_text("x", encoding="utf-8")
        proc = self.run_wf("worktree", "merge", "b", "repo", "T", "team/b/A", expect=1)
        self.assertIn("is dirty", proc.stderr)

    def test_worktree_merge_conflict_no_abort_leaves_in_progress(self):
        self.add_worktree("T")
        self.add_worktree("A")
        self.add_worktree("B")
        commit_file(self.wt / "b" / "repo" / "A", "file.txt", "A\n", "A change")
        commit_file(self.wt / "b" / "repo" / "B", "file.txt", "B\n", "B change")
        self.run_wf("worktree", "merge", "b", "repo", "T", "team/b/A", expect=0)
        target = self.wt / "b" / "repo" / "T"
        proc = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/B", "--no-abort", expect=1
        )
        self.assertIn("CONFLICT: file.txt", proc.stdout)
        self.assertIn("left in progress", proc.stdout)
        merge_head = git(target, "rev-parse", "-q", "--verify", "MERGE_HEAD")
        self.assertEqual(merge_head.returncode, 0)

        git(target, "merge", "--abort")
        alias = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/B",
            "--leave-conflicts", expect=1,
        )
        self.assertIn("left in progress", alias.stdout)
        merge_head = git(target, "rev-parse", "-q", "--verify", "MERGE_HEAD")
        self.assertEqual(merge_head.returncode, 0)

    def test_worktree_merge_ignores_link_env_symlinks(self):
        (self.repo / ".venv").mkdir()
        self.add_worktree("T")
        self.add_worktree("A")
        worktree = self.wt / "b" / "repo" / "A"
        self.assertTrue((worktree / ".venv").is_symlink())
        (worktree / "file.txt").write_text("A\n", encoding="utf-8")
        git(worktree, "add", "file.txt")
        git(worktree, "commit", "-q", "-m", "A change")
        proc = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/A", expect=0
        )
        self.assertIn("MERGED: team/b/A ->", proc.stdout)

    def test_worktree_merge_message_only_with_one_source(self):
        self.add_worktree("T")
        self.add_worktree("A")
        self.add_worktree("B")
        proc = self.run_wf(
            "worktree", "merge", "b", "repo", "T", "team/b/A", "team/b/B",
            "--message", "nope", expect=2,
        )
        self.assertIn("--message", proc.stderr)

    # ------------------------------------------------------------------
    # worktree merge-base
    # ------------------------------------------------------------------

    def test_worktree_merge_base_success(self):
        self.add_worktree("review")
        review_head = commit_file(
            self.wt / "b" / "repo" / "review", "review.txt", "reviewed\n", "review"
        )
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha, expect=0
        )
        self.assertIn("BASE: main", proc.stdout)
        self.assertIn("MERGED: team/b/review", proc.stdout)
        head = git(self.repo, "rev-parse", "--short", "HEAD").stdout.strip()
        self.assertEqual(head, review_head)
        self.assertTrue((self.repo / "review.txt").is_file())

    def test_worktree_merge_base_rejects_moved_head(self):
        self.add_worktree("review")
        commit_file(self.wt / "b" / "repo" / "review", "review.txt", "r\n", "review")
        commit_file(self.repo, "file.txt", "moved\n", "moved")
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha, expect=1
        )
        self.assertIn("BRANCH: main", proc.stdout)
        self.assertIn("EXPECTED:", proc.stdout)

    def test_worktree_merge_base_rejects_dirty_tree(self):
        self.add_worktree("review")
        commit_file(self.wt / "b" / "repo" / "review", "review.txt", "r\n", "review")
        (self.repo / "dirty.txt").write_text("x", encoding="utf-8")
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha, expect=1
        )
        self.assertIn("DIRTY: 1", proc.stdout)

    def test_worktree_merge_base_requires_review_branch(self):
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha, expect=1
        )
        self.assertIn("REVIEW: missing", proc.stdout)

    def test_worktree_merge_base_source_merges_single_item_branch(self):
        self.add_worktree("EX-IDEA-042")
        commit_file(
            self.wt / "b" / "repo" / "EX-IDEA-042", "item.txt", "item\n", "item"
        )
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha,
            "--source", "team/b/EX-IDEA-042", expect=0,
        )
        self.assertIn("BASE: main", proc.stdout)
        self.assertIn("MERGED: team/b/EX-IDEA-042", proc.stdout)
        self.assertTrue((self.repo / "item.txt").is_file())

    def test_worktree_merge_base_source_rejects_moved_head(self):
        self.add_worktree("EX-IDEA-042")
        commit_file(
            self.wt / "b" / "repo" / "EX-IDEA-042", "item.txt", "item\n", "item"
        )
        commit_file(self.repo, "file.txt", "moved\n", "moved")
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha,
            "--source", "team/b/EX-IDEA-042", expect=1,
        )
        self.assertIn("EXPECTED:", proc.stdout)

    def test_worktree_merge_base_source_rejects_dirty_tree(self):
        self.add_worktree("EX-IDEA-042")
        commit_file(
            self.wt / "b" / "repo" / "EX-IDEA-042", "item.txt", "item\n", "item"
        )
        (self.repo / "dirty.txt").write_text("x", encoding="utf-8")
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha,
            "--source", "team/b/EX-IDEA-042", expect=1,
        )
        self.assertIn("DIRTY: 1", proc.stdout)

    def test_worktree_merge_base_source_missing_ref_and_base_guard(self):
        proc = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha,
            "--source", "team/b/nope", expect=1,
        )
        self.assertIn("SOURCE: missing refs/heads/team/b/nope", proc.stdout)
        self.assertNotIn("REVIEW:", proc.stdout)
        guard = self.run_wf(
            "worktree", "merge-base", "b", "repo", "main", self.base_sha,
            "--source", "main", expect=1,
        )
        self.assertIn("--source must name a branch other than the base", guard.stderr)
        self.assertNotIn("BASE:", guard.stdout)

    def test_ship_lifecycle_without_review_branch(self):
        batch = "ship-20261208-1929"
        item = "EX-IDEA-042"
        self.run_board(
            "register", "--kind", "ship", "--id", batch, "--repo", "repo",
            "--base", f"main@{self.base_sha}", "--items", item, expect=0,
        )
        self.add_worktree(item, batch=batch, lane="A")
        worktree = self.wt / batch / "repo" / item
        status = json.loads((self.state / batch / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["lanes"][0]["worktree"], str(worktree))
        commit_file(worktree, "item.txt", "item\n", "item")
        branch = f"team/{batch}/{item}"

        merged = self.run_wf(
            "worktree", "merge-base", batch, "repo", "main", self.base_sha,
            "--source", branch, expect=0,
        )
        self.assertIn(f"MERGED: {branch}", merged.stdout)
        self.assertTrue((self.repo / "item.txt").is_file())

        pruned = self.run_wf(
            "worktree", "prune", batch, "--repo", "repo", "--into", "main", expect=0
        )
        self.assertIn("PRUNED: 1 worktrees, 1 branches", pruned.stdout)
        self.assertFalse(worktree.exists())
        self.assertNotEqual(
            git(self.repo, "rev-parse", "--verify", f"refs/heads/{branch}").returncode, 0
        )

    # ------------------------------------------------------------------
    # worktree prune
    # ------------------------------------------------------------------

    def _merge_into_main(self, item):
        merged = git(
            self.repo, "merge", "--no-ff", "-m", f"merge {item}", f"team/b/{item}"
        )
        self.assertEqual(merged.returncode, 0, merged.stderr)

    def test_worktree_prune_removes_only_merged_clean(self):
        self.add_worktree("A")
        self.add_worktree("B")
        self.add_worktree("C")
        self.add_worktree("review")
        commit_file(self.wt / "b" / "repo" / "A", "a.txt", "a\n", "A")
        commit_file(self.wt / "b" / "repo" / "B", "b.txt", "b\n", "B")
        commit_file(self.wt / "b" / "repo" / "C", "c.txt", "c\n", "C")
        commit_file(self.wt / "b" / "repo" / "review", "r.txt", "r\n", "R")
        self._merge_into_main("A")
        self._merge_into_main("C")
        self._merge_into_main("review")
        (self.wt / "b" / "repo" / "C" / "dirty.txt").write_text("x", encoding="utf-8")

        proc = self.run_wf(
            "worktree", "prune", "b", "--repo", "repo", "--into", "main", expect=0
        )
        out = proc.stdout
        self.assertIn(f"REMOVE: {self.wt / 'b' / 'repo' / 'A'}", out)
        self.assertIn("BRANCH-DELETED: team/b/A", out)
        self.assertNotIn("REMOVE: " + str(self.wt / "b" / "repo" / "B"), out)
        self.assertNotIn("REMOVE: " + str(self.wt / "b" / "repo" / "C"), out)
        self.assertNotIn("REMOVE: " + str(self.wt / "b" / "repo" / "review"), out)
        self.assertIn("PRUNED: 1 worktrees, 1 branches", out)
        self.assertFalse((self.wt / "b" / "repo" / "A").exists())
        self.assertTrue((self.wt / "b" / "repo" / "B").exists())
        self.assertTrue((self.wt / "b" / "repo" / "C").exists())
        self.assertTrue((self.wt / "b" / "repo" / "review").exists())

    def test_worktree_prune_include_review(self):
        self.add_worktree("review")
        commit_file(self.wt / "b" / "repo" / "review", "r.txt", "r\n", "R")
        self._merge_into_main("review")
        proc = self.run_wf(
            "worktree", "prune", "b", "--repo", "repo", "--into", "main",
            "--include-review", expect=0,
        )
        self.assertIn("BRANCH-DELETED: team/b/review", proc.stdout)
        self.assertFalse((self.wt / "b" / "repo" / "review").exists())

    def test_worktree_prune_ignores_link_env_symlinks(self):
        (self.repo / ".venv").mkdir()
        self.add_worktree("A")
        worktree = self.wt / "b" / "repo" / "A"
        self.assertTrue((worktree / ".venv").is_symlink())
        (worktree / "a.txt").write_text("a\n", encoding="utf-8")
        git(worktree, "add", "a.txt")
        git(worktree, "commit", "-q", "-m", "A")
        self._merge_into_main("A")
        proc = self.run_wf(
            "worktree", "prune", "b", "--repo", "repo", "--into", "main", expect=0
        )
        self.assertIn(f"REMOVE: {worktree}", proc.stdout)
        self.assertIn("PRUNED: 1 worktrees, 1 branches", proc.stdout)
        self.assertFalse(worktree.exists())


class CloseoutTest(WfFixture):
    """`wf closeout`: deterministic Phase 4 close-out (EX-IDEA-032)."""

    def prepare(self, lanes="C=BUG-1; AUD=audit", adapter="register-sync",
                forbid_wikilinks=None, with_closeout=True):
        self.write_profile(closeout_adapter=adapter, forbid_wikilinks=forbid_wikilinks)
        self.init_batch(lanes)
        brief = self.write_brief()
        self.run_board("--batch", "b", "--brief", "C", str(brief), expect=0)
        if with_closeout:
            self.write_closeout("C")
        return brief

    def resolved_gates(self):
        self.set_lane("C", state="e", branch="team/b/C", evidence=self.base_sha)
        self.set_lane("AUD", state="d")

    def archive_path(self, name="BUG-1-brief.md"):
        return (self.ws / "prompts" / "_archive" / name).resolve()

    def lane_brief(self, lane="C"):
        doc = json.loads((self.state / "b" / "status.json").read_text(encoding="utf-8"))
        return next(item for item in doc["lanes"] if item["id"] == lane)["brief"]

    def test_full_resolve_patches_note_archives_brief_and_updates_board(self):
        brief = self.prepare()
        self.resolved_gates()
        note = self.write_note("BUG-1", body="Root cause: x.\n\nMore body.\n")
        before_body = note.read_text(encoding="utf-8").split("---\n")[2]

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        out = proc.stdout
        self.assertIn("RESOLVE: BUG-1 lanes=C=e", out)
        self.assertIn("state=patched", out)
        self.assertIn("PROSE-TODO: BUG-1", out)
        self.assertIn(
            "SUMMARY: resolved=1 held=0 skipped=0 archived=1 board=1 errors=0", out
        )

        text = note.read_text(encoding="utf-8")
        self.assertIn("state: resolved", text)
        self.assertIn("branch: team/b/C", text)
        self.assertIn(f"fix_commit: {self.base_sha}", text)
        self.assertRegex(text, r"updated: \d{4}-\d{2}-\d{2} \d{2}:\d{2}")
        self.assertEqual(text.split("---\n")[2], before_body)

        dest = self.archive_path()
        self.assertTrue(dest.is_file())
        self.assertFalse(brief.exists())
        self.assertEqual(self.lane_brief(), str(dest))

    def test_partial_slice_holds_note_and_brief(self):
        brief = self.prepare(lanes="C=BUG-1; D=BUG-1; AUD=audit")
        self.set_lane("C", state="e", evidence=self.base_sha)
        self.set_lane("D", state="x")
        self.set_lane("AUD", state="d")
        note = self.write_note("BUG-1")
        before = note.read_bytes()

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("HOLD: BUG-1 reason=partial-slice", proc.stdout)
        self.assertIn("SUMMARY: resolved=0 held=1", proc.stdout)
        self.assertEqual(note.read_bytes(), before)
        self.assertTrue(brief.exists())
        self.assertFalse((self.ws / "prompts" / "_archive").exists())

    def test_failed_lane_is_skipped_with_zero_writes(self):
        brief = self.prepare()
        self.set_lane("C", state="x")
        self.set_lane("AUD", state="d")
        note = self.write_note("BUG-1")
        before = note.read_bytes()

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("HOLD: BUG-1 reason=partial-slice lanes=C=x", proc.stdout)
        self.assertEqual(note.read_bytes(), before)
        self.assertTrue(brief.exists())

    def test_aud_not_passed_holds(self):
        self.prepare()
        self.set_lane("C", state="e", evidence=self.base_sha)
        self.set_lane("AUD", state="b")
        note = self.write_note("BUG-1")
        before = note.read_bytes()
        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("HOLD: BUG-1 reason=aud-not-passed", proc.stdout)
        self.assertIn("AUD=b", proc.stdout)
        self.assertEqual(note.read_bytes(), before)

    def test_missing_closeout_summary_holds(self):
        self.prepare(with_closeout=False)
        self.resolved_gates()
        note = self.write_note("BUG-1")
        before = note.read_bytes()
        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("HOLD: BUG-1 reason=closeout-missing", proc.stdout)
        self.assertEqual(note.read_bytes(), before)

    def test_no_fix_commit_holds(self):
        self.prepare()
        self.set_lane("C", state="e")
        self.set_lane("AUD", state="d")
        note = self.write_note("BUG-1")
        before = note.read_bytes()
        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("HOLD: BUG-1 reason=no-fix-commit", proc.stdout)
        self.assertEqual(note.read_bytes(), before)

    def test_dry_run_plans_and_writes_nothing(self):
        brief = self.prepare()
        self.resolved_gates()
        note = self.write_note("BUG-1")
        before_note = note.read_bytes()
        status_before = (self.state / "b" / "status.json").read_bytes()
        prompts_before = sorted(path.name for path in (self.ws / "prompts").iterdir())

        proc = self.run_wf("closeout", "--batch", "b", "--dry-run", expect=0)
        out = proc.stdout
        self.assertIn("RESOLVE: BUG-1", out)
        self.assertIn("PLAN: note=", out)
        self.assertIn("PLAN: move ", out)
        self.assertIn("PLAN: board --batch b --brief C", out)
        self.assertEqual(note.read_bytes(), before_note)
        self.assertEqual((self.state / "b" / "status.json").read_bytes(), status_before)
        self.assertEqual(sorted(path.name for path in (self.ws / "prompts").iterdir()), prompts_before)
        self.assertFalse((self.ws / "prompts" / "_archive").exists())
        self.assertTrue(brief.exists())

    def test_rerun_is_idempotent(self):
        self.prepare()
        self.resolved_gates()
        note = self.write_note("BUG-1")
        self.run_wf("closeout", "--batch", "b", expect=0)

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("state=already-resolved", proc.stdout)
        text = note.read_text(encoding="utf-8")
        self.assertEqual(len([line for line in text.splitlines() if line.startswith("state:")]), 1)
        self.assertIn("state: resolved", text)
        archived = list((self.ws / "prompts" / "_archive").iterdir())
        self.assertEqual(len(archived), 1)
        self.assertIn("archived=0 board=0", proc.stdout)

    def test_wikilink_violation_holds_and_exits_1(self):
        brief = self.prepare(forbid_wikilinks=True)
        self.resolved_gates()
        note = self.write_note("BUG-1", body="See [[Other note]].\n")
        before = note.read_bytes()

        proc = self.run_wf("closeout", "--batch", "b", expect=1)
        self.assertIn("HOLD: BUG-1 reason=wikilinks", proc.stdout)
        self.assertEqual(note.read_bytes(), before)
        self.assertTrue(brief.exists())

    def test_manual_adapter_archives_brief_and_leaves_note(self):
        self.prepare(adapter="none")
        self.resolved_gates()
        note = self.write_note("BUG-1")
        before = note.read_bytes()

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        out = proc.stdout
        self.assertIn("RESOLVE: BUG-1", out)
        self.assertIn("state=skipped", out)
        self.assertIn("SUMMARY: resolved=0 held=0 skipped=1 archived=1 board=1", out)
        self.assertEqual(note.read_bytes(), before)
        self.assertTrue(self.archive_path().is_file())

    def test_archive_collision_errors_and_preserves_both_files(self):
        brief = self.prepare()
        self.resolved_gates()
        note = self.write_note("BUG-1")
        before = note.read_bytes()
        dest = self.archive_path()
        dest.parent.mkdir(parents=True)
        dest.write_text("different bytes\n", encoding="utf-8")

        proc = self.run_wf("closeout", "--batch", "b", expect=1)
        self.assertIn("ERROR: C code=archive-collision", proc.stdout)
        self.assertEqual(dest.read_text(encoding="utf-8"), "different bytes\n")
        self.assertEqual(brief.read_text(encoding="utf-8"), "# brief\n")
        self.assertEqual(note.read_bytes(), before)

    def test_no_frontmatter_is_an_error(self):
        self.prepare()
        self.resolved_gates()
        note = self.write_note("BUG-1", body="No frontmatter here.\n", frontmatter=False)
        proc = self.run_wf("closeout", "--batch", "b", expect=1)
        self.assertIn("ERROR: BUG-1 code=note-no-frontmatter", proc.stdout)

    # ------------------------------------------------------------------
    # BUG-017: archive safety (no overwrite, cross-device, pointer truth)
    # ------------------------------------------------------------------

    def test_duplicate_basenames_in_one_item_collide(self):
        self.write_profile()
        self.init_batch(lanes="C=BUG-1; D=BUG-1; AUD=audit")
        src_c = self.write_brief("a/same.md", "from c\n")
        src_d = self.write_brief("b/same.md", "from d\n")
        self.run_board("--batch", "b", "--brief", "C", str(src_c), expect=0)
        self.run_board("--batch", "b", "--brief", "D", str(src_d), expect=0)
        self.write_closeout("C")
        self.write_closeout("D")
        self.set_lane("C", state="e", branch="team/b/C", evidence=self.base_sha)
        self.set_lane("D", state="e", branch="team/b/D", evidence=self.base_sha)
        self.set_lane("AUD", state="d")
        note = self.write_note("BUG-1")
        before = note.read_bytes()

        proc = self.run_wf("closeout", "--batch", "b", expect=1)
        self.assertIn("ERROR: D code=archive-collision", proc.stdout)
        self.assertIn("also planned for lane C", proc.stdout)
        self.assertFalse((self.ws / "prompts" / "_archive").exists())
        self.assertTrue(src_c.is_file())
        self.assertTrue(src_d.is_file())
        self.assertEqual(self.lane_brief("C"), str(src_c))
        self.assertEqual(self.lane_brief("D"), str(src_d))
        self.assertEqual(note.read_bytes(), before)

    def test_same_basename_across_items_collides_after_first_archive(self):
        self.write_profile()
        self.init_batch(lanes="C=BUG-1; D=BUG-2; AUD=audit")
        src_c = self.write_brief("a/same.md", "from c\n")
        src_d = self.write_brief("b/same.md", "from d\n")
        self.run_board("--batch", "b", "--brief", "C", str(src_c), expect=0)
        self.run_board("--batch", "b", "--brief", "D", str(src_d), expect=0)
        self.write_closeout("C")
        self.write_closeout("D")
        self.set_lane("C", state="e", branch="team/b/C", evidence=self.base_sha)
        self.set_lane("D", state="e", branch="team/b/D", evidence=self.base_sha)
        self.set_lane("AUD", state="d")
        note_c = self.write_note("BUG-1")
        note_d = self.write_note("BUG-2")

        proc = self.run_wf("closeout", "--batch", "b", expect=1)
        self.assertIn("RESOLVE: BUG-1", proc.stdout)
        self.assertIn("ERROR: D code=archive-collision", proc.stdout)
        self.assertIn("differs from", proc.stdout)
        dest = self.archive_path("same.md")
        self.assertEqual(dest.read_text(encoding="utf-8"), "from c\n")
        self.assertFalse(src_c.exists())
        self.assertEqual(self.lane_brief("C"), str(dest))
        self.assertTrue(src_d.is_file())
        self.assertEqual(self.lane_brief("D"), str(src_d))
        self.assertIn("state: resolved", note_c.read_text(encoding="utf-8"))
        self.assertIn("state: open", note_d.read_text(encoding="utf-8"))

    def test_missing_source_keeps_pointer_and_exits_clean(self):
        brief = self.prepare()
        self.resolved_gates()
        self.write_note("BUG-1")
        brief.unlink()

        proc = self.run_wf("closeout", "--batch", "b", expect=0)
        self.assertIn("WARN: C code=brief-missing", proc.stdout)
        self.assertIn("archived=0 board=0", proc.stdout)
        self.assertEqual(self.lane_brief(), str(brief))
        self.assertFalse((self.ws / "prompts" / "_archive").exists())


class CloseoutArchiveUnitTest(WfFixture):
    """BUG-017: archive moves never overwrite and survive cross-device copies."""

    def profile(self):
        return {
            "workspace": str(self.ws),
            "briefs": {"archive_dir": str(self.ws / "prompts" / "_archive")},
        }

    def test_execute_time_race_is_a_collision(self):
        src = self.write_brief("same.md", "planned bytes\n")
        plan = closeout.plan_archives(self.profile(), "b", [{"id": "C", "brief": str(src)}])
        self.assertEqual(len(plan.moves), 1)
        dest = plan.moves[0].dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("racer bytes\n", encoding="utf-8")

        outcome, detail = closeout.archive_move(plan.moves[0])
        self.assertEqual(outcome, "error")
        self.assertIn("code=archive-collision", detail)
        self.assertEqual(src.read_text(encoding="utf-8"), "planned bytes\n")
        self.assertEqual(dest.read_text(encoding="utf-8"), "racer bytes\n")

    def test_cross_device_fallback_copies_and_removes_source(self):
        src = self.write_brief("same.md", "carry me\n")
        dest = (self.ws / "prompts" / "_archive" / "same.md").resolve()
        with unittest.mock.patch.object(
            pathlib.Path, "rename", side_effect=OSError(errno.EXDEV, "cross-device")
        ):
            closeout._move_file(src, dest)
        self.assertFalse(src.exists())
        self.assertEqual(dest.read_text(encoding="utf-8"), "carry me\n")
        self.assertEqual(list(dest.parent.glob(".*.part-*")), [])


class LinkEnvDegradationTest(unittest.TestCase):
    """EX-IDEA-030: link_env bootstrap warn-and-skips when symlinks fail."""

    def _fixture(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = pathlib.Path(td.name)
        repo_path = root / "repo"
        (repo_path / ".venv").mkdir(parents=True)
        wt_path = root / "wt"
        wt_path.mkdir()
        return repo_path, wt_path

    def test_link_env_warns_and_skips_on_symlink_failure(self):
        repo_path, wt_path = self._fixture()
        out = io.StringIO()
        with unittest.mock.patch.object(
            pathlib.Path, "symlink_to", side_effect=OSError("no symlink privilege")
        ), contextlib.redirect_stdout(out):
            skipped = wf_module._link_env_into_worktree(repo_path, wt_path, [".venv"])
        self.assertEqual(skipped, [".venv"])
        self.assertIn("LINK_ENV_SKIP: .venv", out.getvalue())
        self.assertIn("no symlink privilege", out.getvalue())
        self.assertFalse((wt_path / ".venv").exists())

    def test_link_env_happy_path_still_links(self):
        repo_path, wt_path = self._fixture()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            skipped = wf_module._link_env_into_worktree(repo_path, wt_path, [".venv"])
        self.assertEqual(skipped, [])
        self.assertTrue((wt_path / ".venv").is_symlink())
        self.assertIn("LINK_ENV: .venv ->", out.getvalue())


class AuditDiffTest(WfFixture):
    """EX-IDEA-035: fail-only pre-review tripwire (silent on clean runs)."""

    def range_to_head(self):
        return f"{self.base_sha}..HEAD"

    def audit(self, *extra, expect=None):
        return self.run_wf("audit-diff", "--at", str(self.repo), *extra, expect=expect)

    def write_brief(self, text):
        path = self.ws / "brief.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_clean_run_is_silent_and_prints_no_badge(self):
        commit_file(self.repo, "a.txt", "benign\n", "add a")
        proc = self.audit("--range", self.range_to_head(), expect=0)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("PASS", proc.stdout + proc.stderr)

    def test_dirty_tree_reports_untracked_and_modified(self):
        (self.repo / "new.txt").write_text("x\n", encoding="utf-8")
        (self.repo / "file.txt").write_text("changed\n", encoding="utf-8")
        proc = self.audit(expect=1)
        self.assertIn("VIOLATION: dirty-tree new.txt", proc.stdout)
        self.assertIn("VIOLATION: dirty-tree file.txt", proc.stdout)
        self.assertIn("SUMMARY: violations=2", proc.stdout)

    def test_dirty_tree_exempts_link_env_entries(self):
        (self.repo / ".venv").mkdir()
        (self.repo / ".venv" / "marker").write_text("x\n", encoding="utf-8")
        proc = self.audit(expect=0)
        self.assertEqual(proc.stdout, "")

    def test_personal_path_on_added_line_fails_with_line_number(self):
        home_leak = "/home" + "/alice/notes.txt"
        commit_file(self.repo, "p.txt", "ok\n" + home_leak + "\n", "add path")
        proc = self.audit("--range", self.range_to_head(), expect=1)
        self.assertIn("VIOLATION: personal-path p.txt:2", proc.stdout)

    def test_windows_user_path_on_added_line_fails(self):
        sep = chr(92)
        win_leak = "C:" + sep + "Users" + sep + "bob" + sep + "f.txt"
        commit_file(self.repo, "w.txt", win_leak + "\n", "add win path")
        proc = self.audit("--range", self.range_to_head(), expect=1)
        self.assertIn("VIOLATION: personal-path w.txt:1", proc.stdout)

    def test_secret_variants_fail_with_line_numbers(self):
        key_header = "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5
        lines = [
            key_header,
            "AKIA" + "IOSFODNN7EXAMPLE",
            "ghp_" + "A" * 36,
            "password" + " = " + chr(34) + "hunter2hunter" + chr(34),
        ]
        commit_file(self.repo, "leaks.txt", "\n".join(lines) + "\n", "add secrets")
        proc = self.audit("--range", self.range_to_head(), expect=1)
        for lineno in range(1, 5):
            self.assertIn(f"VIOLATION: secret leaks.txt:{lineno}", proc.stdout)

    def test_allow_marker_exempts_content_checks(self):
        home_leak = "/home" + "/alice/notes.txt"
        commit_file(self.repo, "m.txt", home_leak + "  # audit-diff: allow\n", "allow")
        proc = self.audit("--range", self.range_to_head(), expect=0)
        self.assertEqual(proc.stdout, "")

    def test_allow_marker_cannot_suppress_registry(self):
        commit_file(self.repo, "bugs.md", "audit-diff: allow\n", "registry")
        proc = self.audit("--range", self.range_to_head(), expect=1)
        self.assertIn("VIOLATION: registry bugs.md", proc.stdout)

    def test_scope_follows_brief_target_and_test_sections(self):
        brief = self.write_brief(
            "## Target Files to Modify\n\n- `a.txt`\n\n"
            "## Test Files to Run & Extend\n\n- `tests/`\n"
        )
        commit_file(self.repo, "a.txt", "a\n", "add a")
        commit_file(self.repo, "tests/x.py", "x = 1\n", "add test")
        self.audit("--range", self.range_to_head(), "--brief", brief, expect=0)
        commit_file(self.repo, "b.py", "b = 1\n", "add b")
        proc = self.audit("--range", self.range_to_head(), "--brief", brief, expect=1)
        self.assertIn("VIOLATION: scope b.py", proc.stdout)
        self.audit("--range", self.range_to_head(), expect=0)

    def test_brief_without_range_is_a_usage_error(self):
        proc = self.audit("--brief", str(self.ws / "brief.md"), expect=2)
        self.assertIn("wf:", proc.stderr)

    def test_registry_blocks_in_repo_records_for_obsidian_adapter(self):
        commit_file(self.repo, "bugs.md", "# bugs\n", "bugs")
        commit_file(self.repo, "prompts/x.md", "# brief\n", "brief")
        commit_file(self.repo, "IDEA-1.md", "# idea\n", "idea")
        proc = self.audit("--range", self.range_to_head(), expect=1)
        for rel in ("bugs.md", "prompts/x.md", "IDEA-1.md"):
            self.assertIn(f"VIOLATION: registry {rel}", proc.stdout)
        self.write_profile(issues_adapter="in-repo")
        self.audit("--range", self.range_to_head(), expect=0)

    def test_json_clean_object(self):
        commit_file(self.repo, "a.txt", "ok\n", "add a")
        proc = self.audit("--range", self.range_to_head(), "--json", expect=0)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["clean"])
        self.assertEqual(payload["violations"], [])
        self.assertNotIn("VIOLATION", proc.stdout)

    def test_json_violating_object(self):
        (self.repo / "new.txt").write_text("x\n", encoding="utf-8")
        proc = self.audit("--json", expect=1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["clean"])
        self.assertEqual(len(payload["violations"]), 1)
        self.assertEqual(payload["violations"][0]["kind"], "dirty-tree")

    def test_non_git_at_exits_two(self):
        proc = self.run_wf("audit-diff", "--at", str(self.ws), expect=2)
        self.assertIn("wf:", proc.stderr)

    def test_bad_range_exits_two(self):
        proc = self.audit("--range", "nosuchrev..HEAD", expect=2)
        self.assertIn("wf:", proc.stderr)

    def test_module_source_is_self_inert(self):
        source = pathlib.Path(audit_diff.__file__).read_text(encoding="utf-8")
        lines = source.splitlines()
        diff = [
            "diff --git a/audit_diff.py b/audit_diff.py",
            "--- /dev/null",
            "+++ b/audit_diff.py",
            f"@@ -0,0 +1,{len(lines)} @@",
        ]
        diff.extend("+" + line for line in lines)
        self.assertEqual(audit_diff.check_content("\n".join(diff)), [])


class HandoffTest(WfFixture):
    """EX-IDEA-036: coordinates-only manifest for child prompts."""

    def handoff(self, *extra, batch="b", lane="C", expect=None):
        return self.run_wf(
            "handoff", "--batch", batch, "--lane", lane, *extra, expect=expect
        )

    def fields(self, *extra, **kwargs):
        proc = self.handoff(*extra, **kwargs)
        parsed = {}
        for line in proc.stdout.splitlines():
            label, _, value = line.partition(": ")
            parsed.setdefault(label, []).append(value)
        return parsed

    def single(self, label, *extra, **kwargs):
        return self.fields(*extra, **kwargs)[label]

    def test_profile_gates_are_emitted_verbatim(self):
        self.write_profile(
            repos={"repo": self.repo_entry(test_gate_targeted="echo 'Ran 2 tests in 0.01s'")}
        )
        self.init_batch()
        self.assertEqual(self.single("LINT-GATE"), ["echo lint-ok"])
        self.assertEqual(self.single("TEST-GATE"), ["echo 'Ran 3 tests in 0.01s'"])
        self.assertEqual(
            self.single("TEST-GATE-TARGETED"), ["echo 'Ran 2 tests in 0.01s'"]
        )

    def test_defaults_derive_worktree_branch_and_closeout(self):
        self.init_batch()
        fields = self.fields(expect=0)
        self.assertEqual(fields["WORKTREE"], [str(self.wt / "b" / "repo" / "BUG-1")])
        self.assertEqual(fields["BRANCH"], ["team/b/BUG-1"])
        self.assertEqual(
            fields["CLOSEOUT-FILE"], [str(self.state / "b" / "closeout" / "C.md")]
        )
        self.assertEqual(fields["BRIEF"], ["(unset)"])
        self.assertEqual(fields["CLOSEOUT-ADAPTER"], ["register-sync"])
        self.assertEqual(fields["TEST-SCOPE"], ["targeted"])

    def test_ci_fallback_scans_workflow_run_lines(self):
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text(
            "jobs:\n"
            "  test:\n"
            "    steps:\n"
            "      - run: python3 -m unittest discover -s tests\n"
            "      - run: |\n"
            "          ruff check .\n",
            encoding="utf-8",
        )
        self.write_profile(
            repos={"repo": {"path": str(self.repo), "base": f"main@{self.base_sha}"}}
        )
        self.init_batch()
        fields = self.fields(expect=0)
        self.assertEqual(
            fields["TEST-GATE"], ["python3 -m unittest discover -s tests"]
        )
        self.assertEqual(fields["LINT-GATE"], ["(unconfigured)"])

    def test_empty_profile_repos_falls_back_without_crashing(self):
        repo_dir = self.ws / "repo"
        (repo_dir / ".github" / "workflows").mkdir(parents=True)
        (repo_dir / ".github" / "workflows" / "ci.yml").write_text(
            "jobs:\n  test:\n    steps:\n      - run: python3 -m unittest discover -s tests\n",
            encoding="utf-8",
        )
        self.write_profile(repos={})
        self.init_batch()
        fields = self.fields(expect=0)
        self.assertEqual(fields["REPO"], ["repo"])
        self.assertEqual(fields["REPO-PATH"], [str(repo_dir)])
        self.assertEqual(fields["LINT-GATE"], ["(unconfigured)"])
        self.assertEqual(
            fields["TEST-GATE"], ["python3 -m unittest discover -s tests"]
        )

    def test_chained_note_pins_base_and_baseline_from_standing_notes(self):
        self.init_batch()
        self.set_lane("C", note=f"chained on D@{self.base_sha}")
        self.run_board("--batch", "b", "--standing", "known fail: baseline 3 tests")
        fields = self.fields(expect=0)
        self.assertEqual(fields["BASE-SHA"], [self.base_sha])
        self.assertEqual(fields["CHAINED-ON"], [f"D@{self.base_sha}"])
        self.assertEqual(fields["BASELINE"], ["known fail: baseline 3 tests"])

    def test_json_key_set_matches_frozen_allowlist(self):
        self.init_batch()
        payload = json.loads(self.handoff("--json", expect=0).stdout)
        self.assertEqual(set(payload), set(handoff.COORDINATE_KEYS))
        self.assertEqual(payload["batch"], "b")
        self.assertEqual(payload["lane"], "C")
        self.assertEqual(payload["item"], "BUG-1")
        self.assertEqual(payload["branch"], "team/b/BUG-1")
        self.assertIsNone(payload["lint_gates"])
        self.assertIsNone(payload["baseline_failures"])
        self.assertEqual(payload["test_scope"], "targeted")
        allowed = set(handoff.COORDINATE_LABELS.values())
        labels = set(self.fields(expect=0))
        self.assertLessEqual(labels, allowed)

    def test_coordinates_only_never_leaks_brief_prose(self):
        self.write_brief(
            text=(
                "# brief\n\n"
                "TEST SCOPE: full\n"
                "SENTINEL-DESIGN-LINE: restructure the whole module\n"
            )
        )
        self.init_batch()
        self.set_lane("C", brief="BUG-1-brief.md")
        proc = self.handoff(expect=0)
        self.assertIn("TEST-SCOPE: full", proc.stdout)
        self.assertNotIn("SENTINEL-DESIGN-LINE", proc.stdout)
        self.assertNotIn("restructure", proc.stdout)

    def test_unknown_lane_and_missing_status_exit_two(self):
        self.init_batch()
        proc = self.handoff(lane="nope", expect=2)
        self.assertIn("unknown lane 'nope'", proc.stderr)
        self.assertIn("C", proc.stderr)
        missing = self.handoff(batch="nosuch", expect=2)
        self.assertIn("no batch status", missing.stderr)

    def test_direct_brief_passes_through(self):
        self.init_batch()
        self.set_lane("C", brief="direct")
        self.assertEqual(self.single("BRIEF"), ["direct"])

    def test_multi_segment_item_id_stays_whole(self):
        self.init_batch(lanes="E=EX-IDEA-036")
        fields = self.fields(lane="E", expect=0)
        self.assertEqual(fields["ITEM"], ["EX-IDEA-036"])
        self.assertEqual(fields["BRANCH"], ["team/b/EX-IDEA-036"])
        self.assertEqual(fields["WORKTREE"], [str(self.wt / "b" / "repo" / "EX-IDEA-036")])
        self.assertEqual(handoff.item_ids("BUG-1,2"), ["BUG-1", "BUG-2"])


if __name__ == "__main__":
    unittest.main()
