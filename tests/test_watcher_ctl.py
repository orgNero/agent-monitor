import contextlib
import io
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_monitor import health, watcher_ctl


class _FakeProc:
    def __init__(self, output):
        self.output = output

    def communicate(self, timeout=None):
        return self.output, ""


class WatcherCtlTest(unittest.TestCase):
    def _code_dir(self, root, scripts=("opencode_watcher.py",)):
        code_dir = pathlib.Path(root) / "code"
        (code_dir / "adapters").mkdir(parents=True)
        (code_dir / "board").write_text("#!/usr/bin/env python3\n")
        for script in scripts:
            (code_dir / "adapters" / script).write_text("#!/usr/bin/env python3\n")
        return code_dir

    def test_split_no_watcher_and_disabled_env(self):
        rest, opted_out = watcher_ctl.split_no_watcher(["--no-watcher", "--restart"])
        self.assertEqual(rest, ["--restart"])
        self.assertTrue(opted_out)
        self.assertEqual(watcher_ctl.split_no_watcher(["--restart"]), (["--restart"], False))
        for value in ("1", "true", "YES", "on"):
            self.assertTrue(watcher_ctl.disabled({"AGENT_MONITOR_NO_WATCHER": value}))
        self.assertFalse(watcher_ctl.disabled({"AGENT_MONITOR_NO_WATCHER": "0"}))
        self.assertTrue(watcher_ctl.disabled({}, opted_out=True))

    def test_detect_precedence_and_unknown_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                self.assertEqual(
                    watcher_ctl.detect({"AGENT_MONITOR_WATCHER": "Claude-Code"}),
                    "claude-code",
                )
                self.assertIsNone(watcher_ctl.detect({"AGENT_MONITOR_WATCHER": "none"}))
                self.assertEqual(
                    watcher_ctl.detect({"CLAUDE_SESSION_ID": "ses-x"}), "claude-code")
                self.assertEqual(
                    watcher_ctl.detect({"OPENCODE_SESSION_ID": "a", "CLAUDE_SESSION_ID": "b"}),
                    "opencode",
                )
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertIsNone(watcher_ctl.detect({"AGENT_MONITOR_WATCHER": "bogus"}))
                self.assertIn("unknown AGENT_MONITOR_WATCHER", stderr.getvalue())
                (home / ".codex" / "sessions").mkdir(parents=True)
                self.assertEqual(watcher_ctl.detect({}), "codex")

    def test_ensure_watcher_disabled_no_store_and_missing_adapter(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            home.mkdir()
            state_root = root / "state"
            state_root.mkdir()
            code_dir = self._code_dir(root)
            calls = []

            def fake_popen(*args, **kwargs):
                calls.append((args, kwargs))
                return _FakeProc("")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    result = watcher_ctl.ensure_watcher(
                        state_root, env={"AGENT_MONITOR_NO_WATCHER": "1"},
                        popen=fake_popen, code_dir=code_dir)
                self.assertIsNone(result)
                self.assertIn("disabled", stderr.getvalue())
                self.assertEqual(calls, [])

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    result = watcher_ctl.ensure_watcher(
                        state_root, env={"AGENT_MONITOR_WATCHER": "opencode"},
                        popen=fake_popen, code_dir=code_dir)
                self.assertIsNone(result)
                self.assertIn("no opencode store", stderr.getvalue())
                self.assertIn("run: python3", stderr.getvalue())
                self.assertEqual(calls, [])

                store = home / ".local" / "share" / "opencode" / "opencode.db"
                store.parent.mkdir(parents=True)
                store.write_text("")
                bare_code_dir = self._code_dir(root / "bare", scripts=())
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    result = watcher_ctl.ensure_watcher(
                        state_root, env={"AGENT_MONITOR_WATCHER": "opencode"},
                        popen=fake_popen, code_dir=bare_code_dir)
                self.assertIsNone(result)
                self.assertIn("no opencode adapter", stderr.getvalue())
                self.assertEqual(calls, [])

    def test_ensure_watcher_starts_once_via_injected_popen(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            store = home / ".local" / "share" / "opencode" / "opencode.db"
            store.parent.mkdir(parents=True)
            store.write_text("")
            state_root = root / "workspace" / ".team-status"
            state_root.mkdir(parents=True)
            code_dir = self._code_dir(root)
            calls = []

            def fake_popen(*args, **kwargs):
                calls.append((args, kwargs))
                return _FakeProc("started opencode-watcher (pid 4242)\n")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                with contextlib.redirect_stderr(io.StringIO()):
                    result = watcher_ctl.ensure_watcher(
                        state_root, env={}, popen=fake_popen, code_dir=code_dir, window=900)
            self.assertEqual(
                result, {"name": "opencode", "pid": 4242, "action": "started"})
            called_args, called_kwargs = calls[0]
            self.assertEqual(
                called_args[0],
                [str(sys.executable),
                 str(code_dir / "adapters" / "opencode_watcher.py"),
                 "start", "--board", str(state_root / "board"),
                 "--idle-exit-after", "900"],
            )
            self.assertTrue(called_kwargs["text"])
            self.assertTrue(called_kwargs["start_new_session"])
            self.assertEqual(len(calls), 1)

    def test_ensure_watcher_is_idempotent_with_live_pid(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            store = home / ".local" / "share" / "opencode" / "opencode.db"
            store.parent.mkdir(parents=True)
            store.write_text("")
            state_root = root / "state"
            state_root.mkdir()
            (state_root / ".opencode-watcher.pid").write_text("4242\n")
            code_dir = self._code_dir(root)

            def must_not_spawn(*_args, **_kwargs):
                raise AssertionError("idempotent ensure_watcher must not spawn")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                    mock.patch.object(watcher_ctl.health, "_pid_alive", return_value=True):
                with contextlib.redirect_stderr(io.StringIO()):
                    result = watcher_ctl.ensure_watcher(
                        state_root, env={"AGENT_MONITOR_WATCHER": "opencode"},
                        popen=must_not_spawn, code_dir=code_dir)
            self.assertEqual(
                result, {"name": "opencode", "pid": 4242, "action": "already running"})

    def test_ensure_repo_links_creates_or_preserves_board(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            code_dir = self._code_dir(root)
            state_root = root / "workspace" / ".team-status"
            state_root.mkdir(parents=True)
            out = io.StringIO()
            self.assertTrue(watcher_ctl.ensure_repo_links(state_root, code_dir=code_dir, out=out))
            link = state_root / "board"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), (code_dir / "board").resolve())
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(watcher_ctl.ensure_repo_links(state_root, code_dir=code_dir, out=out))
            self.assertFalse((state_root / "index.html").exists())
            self.assertFalse((state_root / "brief.html").exists())

            real_state = root / "real" / ".team-status"
            real_state.mkdir(parents=True)
            existing = real_state / "board"
            existing.write_text("existing board")
            out = io.StringIO()
            self.assertTrue(watcher_ctl.ensure_repo_links(real_state, code_dir=code_dir, out=out))
            self.assertEqual(existing.read_text(), "existing board")
            self.assertEqual(out.getvalue(), "")

            blocked = root / "blocked" / ".team-status"
            out = io.StringIO()
            self.assertFalse(
                watcher_ctl.ensure_repo_links(blocked, code_dir=code_dir, out=out))
            text = out.getvalue()
            self.assertIn("ln -sfn", text)
            self.assertIn("warning", text)
            self.assertEqual(len(text.splitlines()), 2)

    def test_finish_init_prints_summary_and_links_board(self):
        with tempfile.TemporaryDirectory() as td:
            state_root = pathlib.Path(td) / ".team-status"
            state_root.mkdir()
            out = io.StringIO()
            err = io.StringIO()
            with mock.patch.object(watcher_ctl.state, "ROOT", state_root), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                watcher_ctl.finish_init("b1", 2, "team")
            self.assertEqual(out.getvalue().strip(), "board b1: 2 lanes (team)")
            self.assertTrue((state_root / "board").is_symlink())

    def test_watcher_summary_is_one_line(self):
        entries = [
            {"name": "opencode", "pid": 12, "running": True,
             "last_poll_ms": int(time.time() * 1000)},
            {"name": "codex", "pid": None, "running": False, "last_poll_ms": None},
        ]
        with mock.patch.object(health, "_watchers_section", return_value=entries):
            line = watcher_ctl.watcher_summary(pathlib.Path("/tmp/state"))
        self.assertNotIn("\n", line)
        self.assertTrue(line.startswith("watchers: opencode running (pid 12, last poll "))
        self.assertIn("codex stopped", line)


if __name__ == "__main__":
    unittest.main()
