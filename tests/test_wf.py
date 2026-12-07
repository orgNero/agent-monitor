"""Tests for workflows/wf.py (stdlib only, no live services)."""

import contextlib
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
import wf as wf_module  # noqa: E402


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


class WfTestCase(unittest.TestCase):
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
            if key not in ("AGENT_BOARD_DIR", "BOARD_DIR")
        }
        self.write_profile()

    def tearDown(self):
        self._td.cleanup()

    def write_profile(self, repos=None, worktrees=True):
        if repos is None:
            repos = {"repo": {"path": str(self.repo), "base": f"main@{self.base_sha}"}}
        data = {
            "schema_version": 1,
            "project": "proj",
            "issues": {"adapter": "obsidian-frontmatter", "root": str(self.vault), "layout": "flat"},
            "briefs": {"dir": str(self.ws / "prompts")},
            "closeout": {"adapter": "register-sync"},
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
        env["AGENT_BOARD_DIR"] = str(self.state)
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
        env["AGENT_BOARD_DIR"] = str(self.state)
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


if __name__ == "__main__":
    unittest.main()
