"""Tests for workflows/install.py and harness adapters (stdlib only)."""

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / "workflows"
INSTALLER = WORKFLOWS / "install.py"

if str(WORKFLOWS) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS))

from adapters import GENERATED_MARKER  # noqa: E402

_BIN_SENTINEL = object()


def expected_opencode_rendered():
    rels = [
        pathlib.Path("commands") / src.name
        for src in sorted((WORKFLOWS / "canonical" / "commands").glob("*.md"))
    ]
    rels.extend(
        pathlib.Path("agents") / src.name
        for src in sorted((WORKFLOWS / "canonical" / "roles").glob("*.md"))
    )
    return rels


def expected_antigravity_rendered():
    rels = [pathlib.Path("plugin.json")]
    rels.extend(
        pathlib.Path("skills") / src.stem / "SKILL.md"
        for src in sorted((WORKFLOWS / "canonical" / "commands").glob("*.md"))
    )
    rels.extend(
        pathlib.Path("agents") / src.name
        for src in sorted((WORKFLOWS / "canonical" / "roles").glob("*.md"))
    )
    return rels


def expected_symlinks():
    return {
        pathlib.Path("skills") / "feature-brief": WORKFLOWS / "skills" / "feature-brief",
        pathlib.Path("wf"): WORKFLOWS / "wf.py",
    }


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.target = pathlib.Path(self._td.name)
        # Never let a test write the real ~/.local/bin.
        self.bindir = self.target / "bin"

    def tearDown(self):
        self._td.cleanup()

    def run_installer(self, *args, bin_dir=_BIN_SENTINEL, cwd=None):
        cmd = [sys.executable, str(INSTALLER), "--target", str(self.target)]
        if bin_dir is _BIN_SENTINEL:
            bin_dir = self.bindir
        if bin_dir is not None:
            cmd.extend(["--bin-dir", str(bin_dir)])
        return subprocess.run(
            [*cmd, *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=cwd,
        )

    def expected_cli_links(self):
        return {"register-locate", "brief-check"}

    def backup_dirs(self):
        return sorted(self.target.glob(".agent-monitor-backup-*"))

    def test_fresh_install_renders_files_and_links_shared_entries(self):
        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for rel in expected_opencode_rendered():
            dest = self.target / rel
            self.assertTrue(dest.is_file(), rel)
            self.assertFalse(dest.is_symlink(), rel)
            text = dest.read_text(encoding="utf-8")
            self.assertIn(GENERATED_MARKER, text, rel)
            self.assertIn("harness: opencode", text, rel)
        for rel, src in expected_symlinks().items():
            dest = self.target / rel
            self.assertTrue(dest.is_symlink(), rel)
            self.assertEqual(dest.resolve(), src.resolve())
        self.assertEqual(self.backup_dirs(), [])
        self.assertIn("WRITE commands/team.md", proc.stdout)
        self.assertIn(f"LINK {self.target / 'wf'}", proc.stdout)
        for name in self.expected_cli_links():
            link = self.bindir / name
            self.assertTrue(link.is_symlink(), name)
            self.assertTrue(os.access(link, os.X_OK), name)
        lead_text = (self.target / "agents" / "lead.md").read_text(encoding="utf-8")
        self.assertIn("browser.tabs.open({url})", lead_text)
        self.assertIn("`sessionID`", lead_text)
        self.assertNotIn("ask_question", lead_text)

    def test_existing_file_and_legacy_symlink_are_backed_up(self):
        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("OLD TEAM", encoding="utf-8")
        unrelated = team.parent / "unrelated.md"
        unrelated.write_text("KEEP", encoding="utf-8")

        legacy_lead = self.target / "agents" / "lead.md"
        legacy_lead.parent.mkdir(parents=True)
        legacy_target = WORKFLOWS / "canonical" / "roles" / "lead.md"
        legacy_lead.symlink_to(legacy_target)

        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(team.is_symlink())
        self.assertIn(GENERATED_MARKER, team.read_text(encoding="utf-8"))
        self.assertFalse(legacy_lead.is_symlink())
        self.assertIn(GENERATED_MARKER, legacy_lead.read_text(encoding="utf-8"))

        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "commands" / "team.md").read_text(encoding="utf-8"), "OLD TEAM")
        backed_link = backups[0] / "agents" / "lead.md"
        self.assertTrue(backed_link.is_symlink())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "KEEP")

    def test_second_install_is_idempotent(self):
        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("OLD TEAM", encoding="utf-8")

        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(self.backup_dirs()), 1)

        second = self.run_installer()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.backup_dirs()), 1)
        self.assertNotIn("WRITE ", second.stdout)
        self.assertNotIn("UPDATE ", second.stdout)
        self.assertNotIn("LINK ", second.stdout)
        self.assertNotIn("BACKUP ", second.stdout)

    def test_drift_triggers_check_drift_and_update_without_backup(self):
        self.assertEqual(self.run_installer().returncode, 0)
        team = self.target / "commands" / "team.md"
        team.write_text(team.read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")

        chk = self.run_installer("--check")
        self.assertEqual(chk.returncode, 1)
        self.assertIn("DRIFT commands/team.md", chk.stdout)

        repair = self.run_installer()
        self.assertEqual(repair.returncode, 0, repair.stderr)
        self.assertIn("UPDATE commands/team.md", repair.stdout)
        self.assertNotIn("BACKUP ", repair.stdout)
        self.assertEqual(self.backup_dirs(), [])
        self.assertEqual(self.run_installer("--check").returncode, 0)

    def test_check_reports_missing_unmanaged_wrong_target_and_ok(self):
        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("CHECK: FAIL", proc.stdout)
        self.assertIn("MISSING commands/team.md", proc.stdout)

        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("USER FILE", encoding="utf-8")

        outside = self.target / "outside.py"
        outside.write_text("foreign", encoding="utf-8")
        wf_link = self.target / "wf"
        wf_link.symlink_to(outside)

        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("UNMANAGED commands/team.md", proc.stdout)
        self.assertIn(f"WRONG-TARGET {self.target / 'wf'}", proc.stdout)

        self.assertEqual(self.run_installer().returncode, 0)
        ok_proc = self.run_installer("--check")
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
        total = (
            len(expected_opencode_rendered())
            + len(expected_symlinks())
            + len(self.expected_cli_links())
        )
        self.assertIn(f"CHECK: OK ({total} items)", ok_proc.stdout)

    def test_relative_bin_dir_resolves_against_invocation_cwd(self):
        install_proc = self.run_installer(bin_dir="bin", cwd=self.target)
        self.assertEqual(install_proc.returncode, 0, install_proc.stderr)
        self.assertIn(f"LINK {self.bindir / 'register-locate'} -> ", install_proc.stdout)
        self.assertTrue((self.bindir / "register-locate").is_symlink())

        # Relative input is resolved once at install time, so the link is real;
        # a later invocation from another cwd must reach it by absolute path.
        elsewhere = self.target / "elsewhere"
        elsewhere.mkdir()
        check_proc = self.run_installer(
            "--check", bin_dir=self.bindir, cwd=elsewhere
        )
        self.assertEqual(
            check_proc.returncode, 0, check_proc.stdout + check_proc.stderr
        )
        total = (
            len(expected_opencode_rendered())
            + len(expected_symlinks())
            + len(self.expected_cli_links())
        )
        self.assertIn(f"CHECK: OK ({total} items)", check_proc.stdout)

        uninstall_proc = self.run_installer(
            "--uninstall", bin_dir=self.bindir, cwd=elsewhere
        )
        self.assertEqual(uninstall_proc.returncode, 0, uninstall_proc.stderr)
        self.assertIn(f"UNLINK {self.bindir / 'register-locate'}", uninstall_proc.stdout)
        self.assertFalse((self.bindir / "register-locate").is_symlink())

    def test_dry_run_changes_nothing(self):
        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("OLD TEAM", encoding="utf-8")

        proc = self.run_installer("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WRITE commands/team.md", proc.stdout)
        self.assertIn("BACKUP commands/team.md", proc.stdout)
        self.assertIn(f"LINK {self.target / 'wf'}", proc.stdout)
        self.assertEqual(team.read_text(encoding="utf-8"), "OLD TEAM")
        self.assertFalse((self.target / "commands" / "ship.md").exists())
        self.assertFalse((self.target / "agents").exists())
        self.assertEqual(self.backup_dirs(), [])
        self.assertFalse(self.bindir.exists())

    def test_uninstall_removes_only_managed_files_and_links(self):
        self.assertEqual(self.run_installer().returncode, 0)

        unrelated = self.target / "commands" / "custom.md"
        unrelated.write_text("KEEP", encoding="utf-8")
        user_lead = self.target / "agents" / "lead.md"
        user_lead.write_text("USER HANDWRITTEN LEAD", encoding="utf-8")
        outside = self.target / "outside.py"
        outside.write_text("foreign", encoding="utf-8")
        foreign_wf = self.target / "wf"
        foreign_wf.unlink()
        foreign_wf.symlink_to(outside)
        backup_marker = self.target / ".agent-monitor-backup-manual" / "note.txt"
        backup_marker.parent.mkdir()
        backup_marker.write_text("BACKUP", encoding="utf-8")

        proc = self.run_installer("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REMOVE commands/team.md", proc.stdout)
        self.assertIn("SKIP agents/lead.md", proc.stdout)
        self.assertIn(f"SKIP {self.target / 'wf'}", proc.stdout)
        self.assertIn(
            f"UNLINK {self.target / 'skills' / 'feature-brief'}", proc.stdout
        )
        self.assertIn(f"UNLINK {self.bindir / 'register-locate'}", proc.stdout)
        self.assertFalse((self.target / "commands" / "team.md").exists())
        self.assertFalse((self.target / "agents" / "implementer.md").exists())
        self.assertFalse((self.target / "skills" / "feature-brief").is_symlink())
        self.assertEqual(user_lead.read_text(encoding="utf-8"), "USER HANDWRITTEN LEAD")
        self.assertTrue(foreign_wf.is_symlink())
        self.assertEqual(foreign_wf.resolve(), outside.resolve())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "KEEP")
        self.assertEqual(backup_marker.read_text(encoding="utf-8"), "BACKUP")

    def test_parent_dir_symlink_into_workflows_is_refused(self):
        sys.path.insert(0, str(WORKFLOWS))
        import install

        fake_root = self.target / "fake-repo"
        fake_workflows = fake_root / "workflows"
        (fake_workflows / "canonical" / "commands").mkdir(parents=True)
        (fake_workflows / "canonical" / "roles").mkdir(parents=True)
        src_cmd = fake_workflows / "canonical" / "commands" / "team.md"
        src_cmd.write_text(
            "---\nname: team\ndescription: d\nentrypoint_role: lead\n---\nBody {{WF_CMD}} {{ARGUMENTS}}\n",
            encoding="utf-8",
        )
        target_commands = fake_workflows / "commands"
        target_commands.mkdir(parents=True)

        target = self.target / "config"
        target.mkdir()
        (target / "commands").symlink_to(target_commands, target_is_directory=True)

        old_workflows = install.WORKFLOWS
        old_repo_root = install.REPO_ROOT
        install.WORKFLOWS = fake_workflows
        install.REPO_ROOT = fake_root
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = install.install(target, False)
            self.assertEqual(rc, 1)
            self.assertIn("FAIL commands/team.md", err.getvalue())
            self.assertIn("target resolves inside workflows/", err.getvalue())
            self.assertEqual(list(target.glob(".agent-monitor-backup-*")), [])
            self.assertFalse((target_commands / "team.md").exists())

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = install.check(target)
            self.assertEqual(rc, 1)
            self.assertIn("REPO-INTERNAL commands/team.md", out.getvalue())
            self.assertNotIn("UNMANAGED commands/team.md", out.getvalue())
        finally:
            install.WORKFLOWS = old_workflows
            install.REPO_ROOT = old_repo_root

    def test_symlink_loop_at_managed_destination_is_handled(self):
        wf_dest = self.target / "wf"
        os.symlink("wf", wf_dest)

        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"WRONG-TARGET {self.target / 'wf'}", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)

        proc = self.run_installer("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"SKIP {self.target / 'wf'}", proc.stdout)
        self.assertTrue(wf_dest.is_symlink())
        self.assertEqual(os.readlink(wf_dest), "wf")

        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(wf_dest.resolve(), (WORKFLOWS / "wf.py").resolve())
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backed_up = backups[0] / "wf"
        self.assertTrue(backed_up.is_symlink())
        self.assertEqual(os.readlink(backed_up), "wf")

    def test_antigravity_layout_manifest_skills_and_agents(self):
        proc = self.run_installer("--harness", "antigravity")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        for rel in expected_antigravity_rendered():
            self.assertTrue((self.target / rel).is_file(), rel)

        manifest = json.loads((self.target / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-monitor-workflows")
        self.assertEqual(manifest["version"], "1.0.0")

        team_skill = (self.target / "skills" / "team" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: team", team_skill)
        self.assertIn(GENERATED_MARKER, team_skill)
        self.assertIn("harness: antigravity", team_skill)
        self.assertIn("agents/lead.md", team_skill)

        lead_agent = (self.target / "agents" / "lead.md").read_text(encoding="utf-8")
        self.assertIn("subagent: false", lead_agent)
        self.assertIn("mainAgent: true", lead_agent)
        self.assertIn("ask_question", lead_agent)
        self.assertIn("`send_message`", lead_agent)
        self.assertNotIn("browser.tabs.open", lead_agent)
        self.assertNotIn("sessionID", lead_agent)
        self.assertNotIn("model:", lead_agent)

        reviewer_agent = (self.target / "agents" / "reviewer.md").read_text(encoding="utf-8")
        self.assertIn("subagent: true", reviewer_agent)
        self.assertIn("mainAgent: false", reviewer_agent)
        self.assertIn("tools: [read_file, run_command]", reviewer_agent)

        chk = self.run_installer("--harness", "antigravity", "--check")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        total = (
            len(expected_antigravity_rendered())
            + len(expected_symlinks())
            + len(self.expected_cli_links())
        )
        self.assertIn(f"CHECK: OK ({total} items)", chk.stdout)

        uninst = self.run_installer("--harness", "antigravity", "--uninstall")
        self.assertEqual(uninst.returncode, 0, uninst.stderr)
        self.assertFalse((self.target / "plugin.json").exists())
        self.assertFalse((self.target / "skills" / "team" / "SKILL.md").exists())

    def test_tier_model_scoping_and_validation(self):
        proc = self.run_installer("--tier-model", "fast=openai/gpt-5-mini")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        explorer = (self.target / "agents" / "explorer.md").read_text(encoding="utf-8")
        register_sync = (self.target / "agents" / "register-sync.md").read_text(encoding="utf-8")
        lead = (self.target / "agents" / "lead.md").read_text(encoding="utf-8")

        self.assertIn("model: openai/gpt-5-mini", explorer)
        self.assertIn("model: openai/gpt-5-mini", register_sync)
        self.assertNotIn("model:", lead)

        for bad in ("fast", "unknown=m", "fast="):
            with self.subTest(bad=bad):
                err_proc = self.run_installer("--tier-model", bad)
                self.assertEqual(err_proc.returncode, 2)

    def test_unknown_harness_exits_2(self):
        proc = self.run_installer("--harness", "claude")
        self.assertEqual(proc.returncode, 2)

    def test_dry_run_with_check_is_rejected(self):
        proc = self.run_installer("--dry-run", "--check")
        self.assertEqual(proc.returncode, 2)

    def test_path_clis_link_and_run_from_foreign_cwd(self):
        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        foreign = self.target / "foreign-cwd"
        foreign.mkdir()

        checker = subprocess.run(
            [str(self.bindir / "brief-check"), "--help"],
            cwd=foreign,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(checker.returncode, 0, checker.stdout + checker.stderr)

        locate = subprocess.run(
            [
                str(self.bindir / "register-locate"),
                "--check-partition",
                "--requested",
                "BUG-1",
                "--lanes",
                "A=BUG-1",
            ],
            cwd=foreign,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(locate.returncode, 0, locate.stdout + locate.stderr)
        self.assertIn("PARTITION OK", locate.stdout)

    def test_no_bin_skips_path_links_and_conflicts_with_bin_dir(self):
        proc = self.run_installer("--no-bin", bin_dir=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.bindir.exists())

        chk = self.run_installer("--check", "--no-bin", bin_dir=None)
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        total = len(expected_opencode_rendered()) + len(expected_symlinks())
        self.assertIn(f"CHECK: OK ({total} items)", chk.stdout)

        conflict = self.run_installer(
            "--no-bin", "--bin-dir", str(self.bindir), bin_dir=None
        )
        self.assertEqual(conflict.returncode, 2)

    def test_check_reports_missing_cli_link(self):
        self.assertEqual(self.run_installer().returncode, 0)
        (self.bindir / "brief-check").unlink()

        chk = self.run_installer("--check")
        self.assertEqual(chk.returncode, 1)
        self.assertIn(f"MISSING {self.bindir / 'brief-check'}", chk.stdout)

    def test_uninstall_unlinks_clis_and_leaves_foreign_bin_file(self):
        self.assertEqual(self.run_installer().returncode, 0)
        foreign = self.bindir / "brief-check"
        foreign.unlink()
        foreign.write_text("foreign", encoding="utf-8")

        proc = self.run_installer("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"UNLINK {self.bindir / 'register-locate'}", proc.stdout)
        self.assertIn(f"SKIP {self.bindir / 'brief-check'}", proc.stdout)
        self.assertFalse((self.bindir / "register-locate").is_symlink())
        self.assertEqual(foreign.read_text(encoding="utf-8"), "foreign")


if __name__ == "__main__":
    unittest.main()
