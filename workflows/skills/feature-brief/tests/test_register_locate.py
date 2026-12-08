"""Tests for profile-driven register_locate discovery, IDs, briefs, and lookup."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from register_locate import (
    Profile,
    cmd_lookup,
    compute_next_ids,
    find_briefs,
    iter_issue_notes,
    main,
    scan_legacy_archives,
)


class Captured:
    def __init__(self, out: str, err: str) -> None:
        self.out = out
        self.err = err


@contextlib.contextmanager
def chdir(path: os.PathLike | str):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


@contextlib.contextmanager
def clean_board_env(**overrides: str):
    """Drop ambient discovery env vars so cwd-discovery tests stay deterministic."""
    keys = ("AGENT_BOARD_DIR", "BOARD_DIR")
    saved = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    os.environ.update(overrides)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def write_note(path: Path, item_id: str, **fields: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"id": item_id, "kind": "bug", "state": "open", "severity": "medium", "summary": "x"}
    fm.update(fields)
    body = "".join(f"{key}: {value}\n" for key, value in fm.items())
    path.write_text(f"---\n{body}---\n", encoding="utf-8")
    return path


class RegisterLocateTest(unittest.TestCase):
    def run_main(self, args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(args)
        return rc, Captured(out.getvalue(), err.getvalue())

    def test_nested_discovers_unlisted_repos(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_note(root / "acme" / "bugs" / "BUG-001 — a.md", "BUG-001")
            write_note(root / "beta" / "ideas" / "EX-IDEA-002 — b.md", "EX-IDEA-002")
            write_note(root / "_archive" / "BUG-999 — old.md", "BUG-999")
            ids = {fm["id"] for _, fm in iter_issue_notes(Profile(root))}
            self.assertEqual(ids, {"BUG-001", "EX-IDEA-002"})

    def test_nested_repos_override(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_note(root / "acme" / "bugs" / "BUG-001 — a.md", "BUG-001")
            write_note(root / "beta" / "bugs" / "BUG-002 — b.md", "BUG-002")
            ids = {fm["id"] for _, fm in iter_issue_notes(Profile(root, repos=("acme",)))}
            self.assertEqual(ids, {"BUG-001"})
            with self.assertRaises(SystemExit):
                iter_issue_notes(Profile(root, repos=("missing",)))

    def test_flat_layout_still_scans_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_note(root / "bugs" / "BUG-003 — c.md", "BUG-003")
            write_note(root / "ideas" / "EX-IDEA-004 — d.md", "EX-IDEA-004")
            ids = {fm["id"] for _, fm in iter_issue_notes(Profile(root, layout="flat"))}
            self.assertEqual(ids, {"BUG-003", "EX-IDEA-004"})

    def test_project_json_supplies_layout_state_briefs(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "workspace"
            state = workspace / ".team-status"
            state.mkdir(parents=True)
            write_note(
                workspace / "issues" / "bugs" / "BUG-001 — a.md",
                "BUG-001",
                state="triage",
            )
            briefs = workspace / "briefs"
            briefs.mkdir()
            (briefs / "BUG-001-a.md").write_text("brief\n", encoding="utf-8")
            profile = state / "project.json"
            profile.write_text(
                """
                {
                  "issues": {
                    "root": "issues",
                    "layout": "flat",
                    "state_field": "state",
                    "open_states": ["triage"]
                  },
                  "briefs": {"dir": "briefs"}
                }
                """,
                encoding="utf-8",
            )
            rc, cap = self.run_main(["--list-open", "--project-json", str(profile)])
            self.assertEqual(rc, 0, cap.err)
            self.assertIn("Open issues (1):", cap.out)
            self.assertIn("BUG-001", cap.out)
            self.assertIn("[brief: BUG-001-a.md]", cap.out)

    def test_find_briefs_custom_dir_and_archive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            briefs = root / "briefs"
            archive = root / "archive"
            briefs.mkdir()
            archive.mkdir()
            (briefs / "BUG-001-a.md").write_text("x", encoding="utf-8")
            (archive / "BUG-001-a.md").write_text("x", encoding="utf-8")
            profile = Profile(root, briefs_dir=briefs, archive_dir=archive)
            active, archived = find_briefs(profile, "BUG-001")
            self.assertEqual([p.name for p in active], ["BUG-001-a.md"])
            self.assertEqual([p.name for p in archived], ["BUG-001-a.md"])

    def test_next_id_zero_floor_observed_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_note(root / "acme" / "bugs" / "BUG-001 — a.md", "BUG-001")
            self.assertEqual(compute_next_ids(Profile(root)), [("BUG", "BUG-002")])

    def test_next_id_profile_floor_and_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            profile = Profile(root, id_prefixes=(("BUG", 152), ("EX-IDEA", 19)))
            self.assertEqual(
                compute_next_ids(profile),
                [("BUG", "BUG-153"), ("EX-IDEA", "EX-IDEA-020")],
            )
            rc, cap = self.run_main(
                ["--next-id", "--vault-root", str(root), "--id-prefixes", "TD:7"]
            )
            self.assertEqual(rc, 0, cap.err)
            self.assertIn("Next TD ID: TD-008", cap.out)

    def test_fail_closed_without_vault_or_profile(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as td, clean_board_env(), chdir(td):
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                main(["--next-id"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("pass --project-json or --vault-root", err.getvalue())

    def test_discovers_project_json_upward_from_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "workspace"
            state = workspace / ".team-status"
            state.mkdir(parents=True)
            write_note(workspace / "issues" / "bugs" / "BUG-001 — a.md", "BUG-001")
            (state / "project.json").write_text(
                json.dumps({"issues": {"root": "issues", "layout": "flat"}}),
                encoding="utf-8",
            )
            deep = workspace / "deep" / "nested"
            deep.mkdir(parents=True)
            with clean_board_env(), chdir(deep):
                rc, cap = self.run_main(["BUG-001"])
            self.assertEqual(rc, 0, cap.err)
            self.assertIn("[Issue Note]", cap.out)
            self.assertIn("BUG-001", cap.out)

    def test_agent_board_dir_env_wins_over_cwd_walk(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as other:
            workspace = Path(td)
            state = workspace / ".team-status"
            state.mkdir(parents=True)
            write_note(workspace / "issues" / "bugs" / "BUG-001 — a.md", "BUG-001")
            (state / "project.json").write_text(
                json.dumps({"issues": {"root": "issues", "layout": "flat"}}),
                encoding="utf-8",
            )
            for raw in (str(workspace), str(state)):
                with self.subTest(agent_board_dir=raw):
                    with clean_board_env(AGENT_BOARD_DIR=raw), chdir(other):
                        rc, cap = self.run_main(["BUG-001"])
                    self.assertEqual(rc, 0, cap.err)
                    self.assertIn("BUG-001", cap.out)

    def test_no_profile_outside_workspace_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            with clean_board_env(), chdir(td):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                    main(["--next-id"])
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("searched", err.getvalue())

    def test_next_id_empty_prefixes_returns_2(self):
        with tempfile.TemporaryDirectory() as td:
            rc, cap = self.run_main(["--next-id", "--vault-root", td])
            self.assertEqual(rc, 2)
            self.assertIn("No ID prefixes configured or observed", cap.err)

    def test_lookup_prints_generic_vault_label(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_note(root / "acme" / "bugs" / "BUG-001 — a.md", "BUG-001")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cmd_lookup(Profile(root), "BUG-001", None)
            self.assertEqual(rc, 0)
            lines = out.getvalue().splitlines()
            self.assertTrue(lines[0].startswith("Vault root:"), lines[0])
            self.assertTrue(lines[1].startswith("Briefs dir:"), lines[1])
            self.assertNotIn("example", out.getvalue().lower())

    def test_legacy_archives_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "_archive"
            archive.mkdir()
            (archive / "old.md").write_text("BUG-123 was moved here\n", encoding="utf-8")
            self.assertEqual(scan_legacy_archives(Profile(root), "BUG-123"), [])
            hits = scan_legacy_archives(
                Profile(root, legacy_archives=("_archive/*.md",)), "BUG-123"
            )
            self.assertEqual(len(hits), 1)
            path, lines = hits[0]
            self.assertEqual(path, archive / "old.md")
            self.assertIn("BUG-123", lines[0][1])

    def test_check_partition_runs_without_vault_config(self):
        rc, cap = self.run_main(
            ["--check-partition", "--requested", "BUG-1", "--lanes", "A=BUG-1"]
        )
        self.assertEqual(rc, 0, cap.err)
        self.assertIn("PARTITION OK", cap.out)

    def test_profile_paths_expand_env_vars(self):
        # EX-IDEA-030: issues.root / briefs.dir expand $ENV_VAR before ~ expansion.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workspace = root / "workspace"
            state = workspace / ".team-status"
            state.mkdir(parents=True)
            write_note(root / "vault" / "bugs" / "BUG-001 — a.md", "BUG-001")
            briefs = root / "briefs"
            briefs.mkdir()
            (briefs / "BUG-001-a.md").write_text("brief\n", encoding="utf-8")
            profile = state / "project.json"
            profile.write_text(
                json.dumps({
                    "issues": {"root": "$RL_VAULT", "layout": "flat"},
                    "briefs": {"dir": "$RL_BRIEFS"},
                }),
                encoding="utf-8",
            )
            os.environ["RL_VAULT"] = str(root / "vault")
            os.environ["RL_BRIEFS"] = str(briefs)
            try:
                rc, cap = self.run_main(["--list-open", "--project-json", str(profile)])
            finally:
                del os.environ["RL_VAULT"]
                del os.environ["RL_BRIEFS"]
            self.assertEqual(rc, 0, cap.err)
            self.assertIn("Open issues (1):", cap.out)
            self.assertIn("BUG-001", cap.out)
            self.assertIn("[brief: BUG-001-a.md]", cap.out)

    def test_unresolved_env_var_stays_literal(self):
        # An unset $VAR stays literal (standard shell semantics); the path then
        # simply does not exist, so lookup fails closed with a clear message.
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "workspace"
            state = workspace / ".team-status"
            state.mkdir(parents=True)
            profile = state / "project.json"
            profile.write_text(
                json.dumps({"issues": {"root": "$RL_UNSET_Vault", "layout": "flat"}}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as cm:
                main(["--next-id", "--project-json", str(profile)])
            self.assertIn("$RL_UNSET_Vault", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()
