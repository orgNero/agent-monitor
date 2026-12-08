"""Tests for workflows/issue_new.py (the `wf issue new` CLI, stdlib only)."""

import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WF = REPO_DIR / "workflows" / "wf.py"
ISSUE_NEW = REPO_DIR / "workflows" / "issue_new.py"
REGISTER_LOCATE = (
    REPO_DIR / "workflows" / "skills" / "feature-brief" / "scripts" / "register_locate.py"
)
EM = "\u2014"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


class Die(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


class StubWf:
    def __init__(self, profile):
        self.profile = profile

    def get_profile(self):
        return self.profile

    def declared_base(self, profile, name):
        return None

    def die(self, message, code=2):
        raise Die(message, code)


class IssueNewTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._td.name)
        self.ws = root / "ws"
        self.ws.mkdir()
        self.vault = root / "vault"
        self.vault.mkdir()
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        (self.ws / "prompts").mkdir()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("AGENT_MONITOR_DIR", "BOARD_DIR")
        }
        self.profile = self.write_profile()

    def tearDown(self):
        self._td.cleanup()

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def write_profile(
        self,
        *,
        layout="flat",
        project="proj",
        prefixes=("IDEA:48",),
        repo_dirs=(),
        forbid_wikilinks=None,
        repos=None,
    ):
        issues = {
            "adapter": "obsidian-frontmatter",
            "root": str(self.vault),
            "layout": layout,
        }
        if prefixes is not None:
            issues["id_prefixes"] = list(prefixes)
        if repo_dirs:
            issues["repo_dirs"] = list(repo_dirs)
        if forbid_wikilinks is not None:
            issues["forbid_wikilinks"] = forbid_wikilinks
        data = {
            "schema_version": 1,
            "project": project,
            "issues": issues,
            "briefs": {"dir": str(self.ws / "prompts")},
            "closeout": {"adapter": "register-sync"},
            "repos": dict(repos or {}),
        }
        (self.state / "project.json").write_text(json.dumps(data), encoding="utf-8")
        self.profile = data
        return data

    def note(self, rel, note_id=None):
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if note_id:
            path.write_text(
                f"---\nid: {note_id}\nkind: idea\nstate: open\n---\n\nseed\n",
                encoding="utf-8",
            )
        else:
            path.write_text("# scratch\n\nno frontmatter here\n", encoding="utf-8")
        return path

    def run_issue(self, *args, stdin=None, expect=None):
        proc = subprocess.run(
            [sys.executable, str(WF), "issue", "new", *args],
            capture_output=True,
            text=True,
            cwd=str(self.ws),
            env=dict(self.env),
            input=stdin,
        )
        if expect is not None:
            self.assertEqual(
                proc.returncode,
                expect,
                f"args={args} rc={proc.returncode} want={expect}\n"
                f"OUT:\n{proc.stdout}\nERR:\n{proc.stderr}",
            )
        return proc

    def frontmatter(self, path):
        lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "---")
        end = lines.index("---", 1)
        return "\n".join(lines[1:end])

    def note_paths(self):
        return sorted(str(p) for p in self.vault.rglob("*.md"))

    # ------------------------------------------------------------------
    # allocation + rendering
    # ------------------------------------------------------------------

    def test_flat_idea_allocates_above_seeded_and_legacy(self):
        self.note(f"ideas/IDEA-050 {EM} seeded.md", "IDEA-050")
        self.note(f"ideas/EX-IDEA-047 {EM} old.md", "EX-IDEA-047")
        proc = self.run_issue("--kind", "idea", "--title", "Parallel lanes", expect=0)
        self.assertIn("CREATED IDEA-051", proc.stdout)
        path = self.vault / "ideas" / f"IDEA-051 {EM} Parallel lanes.md"
        self.assertTrue(path.is_file())
        fm = self.frontmatter(path)
        self.assertIn("\nid: IDEA-051\n", "\n" + fm + "\n")
        self.assertIn("\nkind: idea\n", "\n" + fm + "\n")
        self.assertIn("\nstate: open\n", "\n" + fm + "\n")
        self.assertIn("\nproject: proj\n", "\n" + fm + "\n")
        self.assertNotIn("\nrepo:", "\n" + fm + "\n")
        self.assertIn("\nfix_commit:\n", "\n" + fm + "\n")
        self.assertIn(
            "tags:\n  - projects\n  - proj\n  - feature-tracker\n"
            "cssclasses:\n  - mermaid-100",
            fm,
        )

    def test_nested_bug_uses_repo_and_declared_base_branch(self):
        (self.vault / "repo").mkdir()
        self.write_profile(
            layout="nested",
            prefixes=("BUG:0",),
            repo_dirs=("repo",),
            repos={"repo": {"path": str(self.ws / "repo"), "base": "main@abc1234"}},
        )
        proc = self.run_issue("--kind", "bug", "--title", "Nested bug", "--repo", "repo", expect=0)
        self.assertIn("CREATED BUG-001", proc.stdout)
        path = self.vault / "repo" / "bugs" / f"BUG-001 {EM} Nested bug.md"
        self.assertTrue(path.is_file())
        fm = self.frontmatter(path)
        self.assertIn("\nrepo: repo\n", "\n" + fm + "\n")
        self.assertNotIn("\nproject:", "\n" + fm + "\n")
        self.assertIn("\nbranch: main\n", "\n" + fm + "\n")
        text = path.read_text(encoding="utf-8")
        self.assertIn(f"- **Project / Branch:** `repo` @ `main`", text)

    def test_legacy_floor_and_filename_fallback(self):
        self.write_profile(prefixes=("IDEA:0",))
        self.note(f"ideas/EX-IDEA-047 {EM} old.md", "EX-IDEA-047")
        proc = self.run_issue("--kind", "idea", "--title", "First", expect=0)
        self.assertIn("CREATED IDEA-048", proc.stdout)
        self.note(f"ideas/IDEA-049 {EM} x.md")  # id-less: filename fallback only
        proc = self.run_issue("--kind", "idea", "--title", "Second", expect=0)
        self.assertIn("CREATED IDEA-050", proc.stdout)

    def test_filename_sanitizer(self):
        proc = self.run_issue("--kind", "idea", "--title", 'A/B: "q" #1', expect=0)
        self.assertIn("CREATED IDEA-049", proc.stdout)
        path = self.vault / "ideas" / f"IDEA-049 {EM} A B q 1.md"
        self.assertTrue(path.is_file())
        self.assertIn(f"# IDEA-049 {EM} A/B: \"q\" #1", path.read_text(encoding="utf-8"))

    def test_epic_is_metadata_only(self):
        proc = self.run_issue(
            "--kind", "idea", "--title", "Child idea", "--epic", "idea-012", expect=0
        )
        path = self.vault / "ideas" / f"IDEA-049 {EM} Child idea.md"
        self.assertTrue(path.is_file())
        self.assertIn("CREATED IDEA-049", proc.stdout)
        fm = self.frontmatter(path)
        self.assertIn("\nepic: IDEA-012\n", "\n" + fm + "\n")
        self.assertIn("\n  - idea-012\n", "\n" + fm + "\n")

    # ------------------------------------------------------------------
    # body handling
    # ------------------------------------------------------------------

    def test_body_stdin_replaces_skeleton(self):
        self.run_issue(
            "--kind", "idea", "--title", "Notes", "--body-stdin",
            stdin="## Custom\n\nhello\n\n",
            expect=0,
        )
        text = (self.vault / "ideas" / f"IDEA-049 {EM} Notes.md").read_text(encoding="utf-8")
        self.assertIn("## Custom\n\nhello\n", text)
        self.assertNotIn("## 1. Motivation & Context", text)
        self.assertTrue(text.endswith("hello\n"))

    def test_body_file_replaces_skeleton(self):
        self.write_profile(prefixes=("IDEA:48", "BUG:0"))
        body = self.ws / "body.md"
        body.write_text("line one\r\nline two\r\n\r\n", encoding="utf-8", newline="")
        self.run_issue("--kind", "bug", "--title", "From file", "--body-file", str(body), expect=0)
        text = (self.vault / "bugs" / f"BUG-001 {EM} From file.md").read_text(encoding="utf-8")
        self.assertNotIn("\r", text)
        self.assertTrue(text.endswith("line two\n"))
        self.assertNotIn("## 1. Observation & Evidence", text)

    def test_body_flags_are_mutually_exclusive(self):
        body = self.ws / "body.md"
        body.write_text("x\n", encoding="utf-8")
        proc = self.run_issue(
            "--kind", "idea", "--title", "Both", "--body-file", str(body), "--body-stdin",
            stdin="y\n",
            expect=2,
        )
        self.assertIn("wf:", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_empty_body_exits_2(self):
        proc = self.run_issue("--kind", "idea", "--title", "Empty", "--body-stdin", stdin="\n\n", expect=2)
        self.assertIn("wf:", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    # ------------------------------------------------------------------
    # wikilink guard
    # ------------------------------------------------------------------

    def test_wikilink_guard_blocks_body(self):
        self.write_profile(forbid_wikilinks=True)
        proc = self.run_issue(
            "--kind", "idea", "--title", "Linked", "--body-stdin",
            stdin="See [[BUG-001]] for details.\n",
            expect=2,
        )
        self.assertIn("wikilink", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_wikilink_guard_allows_fenced_example(self):
        self.write_profile(forbid_wikilinks=True)
        proc = self.run_issue(
            "--kind", "idea", "--title", "Fenced", "--body-stdin",
            stdin="```\n[[BUG-001]] inside a fence\n```\n",
            expect=0,
        )
        self.assertIn("CREATED IDEA-049", proc.stdout)
        self.assertEqual(len(self.note_paths()), 1)

    # ------------------------------------------------------------------
    # collision guard (in-process: allocation always steps past existing names)
    # ------------------------------------------------------------------

    def test_collision_refuses_to_overwrite(self):
        module = load_module("issue_new_under_test", ISSUE_NEW)
        target = self.vault / "ideas" / f"IDEA-042 {EM} Locked.md"
        target.parent.mkdir(parents=True)
        target.write_text("original bytes\n", encoding="utf-8")
        module.configure(StubWf(self.profile))
        module._allocate = lambda *args, **kwargs: "IDEA-042"
        args = argparse.Namespace(
            kind="idea",
            title="Locked",
            severity="medium",
            summary=None,
            repo=None,
            epic=None,
            component="",
            branch=None,
            repro_commit="",
            tag=None,
            body_file=None,
            body_stdin=False,
            dry_run=False,
            json=False,
        )
        with self.assertRaises(Die) as caught:
            module.cmd_issue_new(args)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("refusing to overwrite", str(caught.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "original bytes\n")

    # ------------------------------------------------------------------
    # dry-run / json
    # ------------------------------------------------------------------

    def test_dry_run_writes_nothing_but_prints_note(self):
        proc = self.run_issue("--kind", "idea", "--title", "Preview", "--dry-run", expect=0)
        self.assertTrue(proc.stdout.startswith("DRY-RUN IDEA-049 "), proc.stdout)
        self.assertIn(f"# IDEA-049 {EM} Preview", proc.stdout)
        self.assertTrue(proc.stdout.endswith("\n"))
        self.assertEqual(self.note_paths(), [])

    def test_json_reports_same_id_and_path_as_dry_run(self):
        preview = self.run_issue("--kind", "idea", "--title", "Json note", "--dry-run", "--json", expect=0)
        payload = json.loads(preview.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["path"].endswith(f"IDEA-049 {EM} Json note.md"))
        self.assertIn("content", payload)
        self.assertEqual(self.note_paths(), [])

        proc = self.run_issue("--kind", "idea", "--title", "Json note", "--json", expect=0)
        created = json.loads(proc.stdout)
        self.assertFalse(created["dry_run"])
        self.assertEqual(created["id"], payload["id"])
        self.assertEqual(created["path"], payload["path"])
        self.assertTrue(pathlib.Path(created["path"]).is_file())
        self.assertEqual(proc.stderr, "")

    # ------------------------------------------------------------------
    # usage / profile errors
    # ------------------------------------------------------------------

    def test_nested_requires_repo(self):
        self.write_profile(layout="nested", prefixes=("BUG:0",))
        proc = self.run_issue("--kind", "bug", "--title", "No repo", expect=2)
        self.assertIn("--repo is required", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_repo_rejected_on_flat_layout(self):
        (self.vault / "repo").mkdir()
        proc = self.run_issue("--kind", "idea", "--title", "Flat repo", "--repo", "repo", expect=2)
        self.assertIn("--repo is only valid", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_missing_prefix_in_profile_exits_2(self):
        self.write_profile(prefixes=("IDEA:0",))
        proc = self.run_issue("--kind", "bug", "--title", "No BUG prefix", expect=2)
        self.assertIn("declares no BUG", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_empty_title_exits_2(self):
        proc = self.run_issue("--kind", "idea", "--title", "   ", expect=2)
        self.assertIn("--title", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    def test_unknown_kind_exits_2(self):
        proc = self.run_issue("--kind", "task", "--title", "Nope", expect=2)
        self.assertIn("wf:", proc.stderr)
        self.assertEqual(self.note_paths(), [])

    # ------------------------------------------------------------------
    # round-trip through register_locate
    # ------------------------------------------------------------------

    def test_round_trip_frontmatter(self):
        self.run_issue("--kind", "idea", "--title", "Round trip", "--summary", "One line.", expect=0)
        path = self.vault / "ideas" / f"IDEA-049 {EM} Round trip.md"
        self.assertTrue(path.is_file())
        register_locate = load_module("register_locate_under_test", REGISTER_LOCATE)
        fm = register_locate.parse_frontmatter(path)
        self.assertEqual(fm["id"], "IDEA-049")
        self.assertEqual(fm["kind"], "idea")
        self.assertEqual(fm["state"], "open")
        self.assertEqual(fm["summary"], "One line.")


if __name__ == "__main__":
    unittest.main()
