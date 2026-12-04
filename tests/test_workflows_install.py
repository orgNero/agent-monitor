"""Tests for workflows/install.py (stdlib only)."""

import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
INSTALLER = REPO / "workflows" / "install.py"
WORKFLOWS = REPO / "workflows"


def expected_links():
    links = {}
    for src in sorted((WORKFLOWS / "commands").glob("*.md")):
        links[pathlib.Path("commands") / src.name] = src
    for src in sorted((WORKFLOWS / "agents").glob("*.md")):
        links[pathlib.Path("agents") / src.name] = src
    links[pathlib.Path("skills") / "feature-brief"] = WORKFLOWS / "skills" / "feature-brief"
    links[pathlib.Path("wf")] = WORKFLOWS / "wf.py"
    return links


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.target = pathlib.Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def run_installer(self, *args):
        return subprocess.run(
            [sys.executable, str(INSTALLER), "--target", str(self.target), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def backup_dirs(self):
        return sorted(self.target.glob(".agent-board-backup-*"))

    def test_fresh_install_links_every_managed_file(self):
        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for rel, src in expected_links().items():
            dest = self.target / rel
            self.assertTrue(dest.is_symlink(), rel)
            self.assertEqual(dest.resolve(), src.resolve())
            self.assertIn(str(WORKFLOWS), str(dest.resolve()))
        self.assertEqual(self.backup_dirs(), [])
        self.assertIn("LINK commands/team.md", proc.stdout)

    def test_existing_file_is_backed_up_and_unrelated_file_untouched(self):
        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("OLD TEAM", encoding="utf-8")
        unrelated = team.parent / "unrelated.md"
        unrelated.write_text("KEEP", encoding="utf-8")

        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(team.resolve(), (WORKFLOWS / "commands" / "team.md").resolve())
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backup = backups[0] / "commands" / "team.md"
        self.assertEqual(backup.read_text(encoding="utf-8"), "OLD TEAM")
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
        self.assertNotIn("LINK ", second.stdout)
        self.assertNotIn("BACKUP ", second.stdout)

    def test_check_fails_on_empty_and_wrong_target(self):
        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("CHECK: FAIL", proc.stdout)
        self.assertIn("MISSING commands/team.md", proc.stdout)

        lead = self.target / "agents" / "lead.md"
        lead.parent.mkdir(parents=True)
        outside = self.target / "outside.md"
        outside.write_text("foreign", encoding="utf-8")
        lead.symlink_to(outside)

        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("WRONG-TARGET agents/lead.md", proc.stdout)

    def test_check_ok_after_install(self):
        self.assertEqual(self.run_installer().returncode, 0)
        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("CHECK: OK", proc.stdout)
        self.assertIn(f"({len(expected_links())} links)", proc.stdout)

    def test_dry_run_changes_nothing(self):
        team = self.target / "commands" / "team.md"
        team.parent.mkdir(parents=True)
        team.write_text("OLD TEAM", encoding="utf-8")

        proc = self.run_installer("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LINK commands/team.md", proc.stdout)
        self.assertIn("BACKUP commands/team.md", proc.stdout)
        self.assertEqual(team.read_text(encoding="utf-8"), "OLD TEAM")
        self.assertFalse((self.target / "commands" / "ship.md").exists())
        self.assertFalse((self.target / "agents").exists())
        self.assertEqual(self.backup_dirs(), [])

    def test_uninstall_removes_only_managed_links(self):
        self.assertEqual(self.run_installer().returncode, 0)

        unrelated = self.target / "commands" / "custom.md"
        unrelated.write_text("KEEP", encoding="utf-8")
        outside = self.target / "outside.md"
        outside.write_text("foreign", encoding="utf-8")
        foreign = self.target / "agents" / "lead.md"
        foreign.unlink()
        foreign.symlink_to(outside)
        backup_marker = self.target / ".agent-board-backup-manual" / "note.txt"
        backup_marker.parent.mkdir()
        backup_marker.write_text("BACKUP", encoding="utf-8")

        proc = self.run_installer("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("UNLINK commands/team.md", proc.stdout)
        self.assertIn("SKIP agents/lead.md", proc.stdout)
        self.assertFalse((self.target / "commands" / "team.md").is_symlink())
        self.assertFalse((self.target / "agents" / "implementer.md").is_symlink())
        self.assertFalse((self.target / "skills" / "feature-brief").is_symlink())
        self.assertTrue(foreign.is_symlink())
        self.assertEqual(foreign.resolve(), outside.resolve())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "KEEP")
        self.assertEqual(backup_marker.read_text(encoding="utf-8"), "BACKUP")

    def test_parent_dir_symlink_into_workflows_is_refused(self):
        sys.path.insert(0, str(REPO / "workflows"))
        import install

        fake_root = self.target / "fake-repo"
        fake_workflows = fake_root / "workflows"
        fake_commands = fake_workflows / "commands"
        fake_commands.mkdir(parents=True)
        (fake_workflows / "agents").mkdir()
        src = fake_commands / "team.md"
        src.write_text("FAKE TEAM", encoding="utf-8")

        target = self.target / "config"
        target.mkdir()
        (target / "commands").symlink_to(fake_commands, target_is_directory=True)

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
            self.assertEqual(list(target.glob(".agent-board-backup-*")), [])
            self.assertTrue(src.is_file())
            self.assertFalse(src.is_symlink())
            self.assertEqual(src.read_text(encoding="utf-8"), "FAKE TEAM")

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
        dest = self.target / "agents" / "lead.md"
        dest.parent.mkdir(parents=True)
        os.symlink("lead.md", dest)

        proc = self.run_installer("--check")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("WRONG-TARGET agents/lead.md", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)

        proc = self.run_installer("--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SKIP agents/lead.md", proc.stdout)
        self.assertTrue(dest.is_symlink())
        self.assertEqual(os.readlink(dest), "lead.md")

        proc = self.run_installer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(dest.resolve(), (WORKFLOWS / "agents" / "lead.md").resolve())
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backed_up = backups[0] / "agents" / "lead.md"
        self.assertTrue(backed_up.is_symlink())
        self.assertEqual(os.readlink(backed_up), "lead.md")

    def test_unknown_harness_exits_2(self):
        proc = self.run_installer("--harness", "claude")
        self.assertEqual(proc.returncode, 2)

    def test_dry_run_with_check_is_rejected(self):
        proc = self.run_installer("--dry-run", "--check")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
