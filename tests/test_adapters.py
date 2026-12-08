import contextlib
import importlib.util
import io
import json
import os
import pathlib
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"
ADAPTERS_DIR = REPO_DIR / "adapters"
COMMON_BIN = ADAPTERS_DIR / "_common.py"
DRIFT_BIN = ADAPTERS_DIR / "drift.py"
OPENCODE_WATCHER_BIN = ADAPTERS_DIR / "opencode_watcher.py"
CLAUDE_WATCHER_BIN = ADAPTERS_DIR / "claude_code_watcher.py"
CODEX_WATCHER_BIN = ADAPTERS_DIR / "codex_watcher.py"
ANTIGRAVITY_WATCHER_BIN = ADAPTERS_DIR / "antigravity_watcher.py"
HOOK_ADAPTER_BIN = ADAPTERS_DIR / "hook_adapter.py"
FIXTURES_DIR = REPO_DIR / "tests" / "fixtures" / "adapters"


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_board_env(sid_env=None):
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("AGENT_MONITOR_SESSION_ID", "OPENCODE_SESSION_ID",
                     "CLAUDE_SESSION_ID", "CODEX_SESSION_ID",
                     "ANTIGRAVITY_CONVERSATION_ID", "BOARD_BATCH",
                     "AGENT_MONITOR_DIR", "BOARD_DIR")
    }
    if sid_env:
        env.update(sid_env)
    return env


class AdapterCommonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = _load_module("adapter_common_under_test", COMMON_BIN)

    def test_classify_tool_across_harnesses_is_secret_free(self):
        c = self.common
        self.assertEqual(
            c.classify_tool("Edit", {"file_path": "/home/secret/repo/src/parser.py"}),
            "editing parser.py",
        )
        self.assertEqual(
            c.classify_tool("Read", {"file_path": "/private/creds/config.yaml"}),
            "reading config.yaml",
        )
        self.assertEqual(
            c.classify_tool("Bash", {"command": "API_KEY=supersecret pytest -q tests/"}),
            "running tests",
        )
        self.assertNotIn("supersecret", c.classify_tool("Bash", {"command": "API_KEY=supersecret curl https://secret"}))
        self.assertEqual(
            c.classify_tool("exec_command", {"cmd": ["bash", "-lc", "ruff check ."]}),
            "running lint gate",
        )
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: /home/secret/app/auth.py\n"
            "@@ -1 +1 @@\n"
            "-TOKEN='topsecret'\n"
            "+TOKEN='redacted'\n"
            "*** End Patch\n"
        )
        res = c.classify_tool("apply_patch", patch_text)
        self.assertEqual(res, "editing auth.py")
        self.assertNotIn("topsecret", res)
        self.assertEqual(c.classify_tool("AskUserQuestion", {"question": "secret?"}), "waiting on question")
        self.assertEqual(c.classify_tool("Agent", {"prompt": "secret"}), "delegating subagent")
        self.assertEqual(c.classify_tool("WebFetch", {"url": "https://x/?token=abc"}), "fetching web")
        self.assertEqual(c.classify_tool("Read", {"file_path": "a.py"}, "error"), "reading a.py (error)")
        self.assertEqual(c.classify_tool("edit_file", {"Path": "/secret/dir/board.py"}), "editing board.py")
        self.assertEqual(c.classify_tool("read_file", {"Path": "/secret/dir/README.md"}), "reading README.md")
        self.assertEqual(c.classify_tool("invoke_subagent", {"Prompt": "secret"}), "delegating subagent")
        self.assertEqual(c.classify_tool("update_steps", {"steps": []}), "updating plan")
        self.assertEqual(c.classify_tool("send_message", {"Message": "secret"}), "messaging agent")

    def test_normalize_activity_caps_at_160_and_collapses_whitespace(self):
        c = self.common
        raw = "  hello\n\t   world   " + ("x" * 200)
        norm = c.normalize_activity(raw)
        self.assertEqual(len(norm), 160)
        self.assertTrue(norm.startswith("hello world "))
        self.assertNotIn("\n", norm)
        self.assertNotIn("\t", norm)

    def test_collect_targets_uses_emitted_thresholds_with_default_fallback(self):
        c = self.common
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            now_ms = int(time.time() * 1000)
            for bid, age_ms in (("fresh-1h", 3600 * 1000), ("old-13h", 13 * 3600 * 1000)):
                bdir = state_dir / bid
                bdir.mkdir()
                (bdir / "status.json").write_text(json.dumps({
                    "batch": bid,
                    "ts": now_ms - age_ms,
                    "lanes": [{"id": "A", "session": "ses_" + bid, "state": "r"}],
                }))
            # Emitted stale_ms=24h: the 13h-old batch is live, the 1h-old one too
            (state_dir / "batches.json").write_text(json.dumps(
                {"thresholds": {"stale_ms": 24 * 3600 * 1000}}))
            pulse, _, _, _ = c.collect_targets(state_dir)
            self.assertEqual(sorted(p[0] for p in pulse), ["fresh-1h", "old-13h"])
            # Emitted stale_ms=30m: the 1h-old batch is stale and drops out
            (state_dir / "batches.json").write_text(json.dumps(
                {"thresholds": {"stale_ms": 30 * 60 * 1000}}))
            pulse, _, _, _ = c.collect_targets(state_dir)
            self.assertEqual(pulse, [])
            # Absent batches.json: documented 12h fallback applies (only 1h batch is live)
            (state_dir / "batches.json").unlink()
            pulse, _, _, _ = c.collect_targets(state_dir)
            self.assertEqual(sorted(p[0] for p in pulse), ["fresh-1h"])
            # Malformed thresholds fail open to the 12h default
            (state_dir / "batches.json").write_text(json.dumps(
                {"thresholds": {"stale_ms": "not-an-int"}}))
            pulse, _, _, _ = c.collect_targets(state_dir)
            self.assertEqual(sorted(p[0] for p in pulse), ["fresh-1h"])

    def test_extract_usage_tokens_handles_canonical_anthropic_and_openai(self):
        c = self.common
        self.assertEqual(
            c.extract_usage_tokens({"in": 100, "out": 20, "cache": 500, "reasoning": 5}),
            (100, 20, 500, 5),
        )
        self.assertEqual(
            c.extract_usage_tokens({
                "input_tokens": 200,
                "cache_creation_input_tokens": 800,
                "cache_read_input_tokens": 5000,
                "output_tokens": 150,
            }),
            (1000, 150, 5000, 0),
        )
        self.assertEqual(
            c.extract_usage_tokens({
                "input_tokens": 10000,
                "cached_input_tokens": 8000,
                "output_tokens": 300,
                "reasoning_output_tokens": 120,
            }),
            (2000, 300, 8000, 120),
        )
        self.assertEqual(
            c.extract_usage_tokens({
                "input_tokens": 2100,
                "cache_read_tokens": 45000,
                "output_tokens": 410,
            }),
            (2100, 410, 45000, 0),
        )
        self.assertIsNone(c.extract_usage_tokens({"unrelated": 1}))
        self.assertIsNone(c.extract_usage_tokens("not a dict"))

    def test_compute_step_metrics(self):
        c = self.common
        self.assertIsNone(c.compute_step_metrics([]))
        metrics = c.compute_step_metrics([(10000, 50000), (2000, 61000), (30000, 5000)])
        self.assertEqual(
            metrics,
            {"peak_ctx": 63000, "cache_drops": 1, "cold_in": 30000, "steps": 3},
        )

    def test_build_pulse_and_usage_cli_args(self):
        c = self.common
        pcmd = c.build_pulse_cmd(
            BOARD_BIN, "ses_1", "  running\ttests  ",
            batch="b1", lane="A", tokens=(10, 2, 50, 1),
        )
        self.assertEqual(
            pcmd,
            [
                sys.executable, str(BOARD_BIN), "pulse",
                "--batch", "b1", "--lane", "A", "--session", "ses_1",
                "--tokens-in", "10", "--tokens-out", "2",
                "--tokens-cache", "50", "--tokens-reasoning", "1",
                "running tests",
            ],
        )
        ucmd = c.build_usage_cmd(
            BOARD_BIN, "ses_1", 100, 20, 500, 5,
            batch="b1", lane="A",
            metrics={"peak_ctx": 600, "cache_drops": 1, "cold_in": 200, "steps": 3},
        )
        self.assertEqual(
            ucmd,
            [
                sys.executable, str(BOARD_BIN), "usage",
                "--batch", "b1", "--lane", "A", "--session", "ses_1",
                "--in", "100", "--out", "20", "--cache", "500", "--reasoning", "5",
                "--peak-ctx", "600", "--cache-drops", "1", "--cold-in", "200", "--steps", "3",
            ],
        )
        # Optional batch/lane omitted when not given (auto-discovery mode)
        pcmd_min = c.build_pulse_cmd(BOARD_BIN, "ses_1", "working")
        self.assertEqual(
            pcmd_min,
            [sys.executable, str(BOARD_BIN), "pulse", "--session", "ses_1", "working"],
        )
        # Model attribution appended after --session; absent when model is None
        ucmd_model = c.build_usage_cmd(BOARD_BIN, "ses_1", 100, 20, model="anthropic/claude-x")
        self.assertEqual(
            ucmd_model,
            [
                sys.executable, str(BOARD_BIN), "usage",
                "--session", "ses_1", "--model", "anthropic/claude-x",
                "--in", "100", "--out", "20", "--cache", "0", "--reasoning", "0",
            ],
        )
        ucmd_nomodel = c.build_usage_cmd(BOARD_BIN, "ses_1", 100, 20)
        self.assertNotIn("--model", ucmd_nomodel)

    def test_run_daemon_loop_writes_lastpoll(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            pid_name = ".test-watcher.pid"
            calls = {"n": 0}

            def step_fn():
                calls["n"] += 1
                if calls["n"] > 1:
                    raise SystemExit(0)

            with self.assertRaises(SystemExit):
                c.run_daemon_loop(state_dir, pid_name, step_fn, 0.05)
            lastpoll = state_dir / (pid_name + ".lastpoll")
            self.assertTrue(lastpoll.exists(), "lastpoll file should be written after step_fn")
            ts = int(lastpoll.read_text().strip())
            self.assertLess(abs(int(time.time() * 1000) - ts), 10000)
            self.assertFalse((state_dir / pid_name).exists(), "pid file should be cleaned up")

    def test_parse_watcher_args_supports_repeated_boards_and_idle_flags(self):
        c = self.common
        opts = c.parse_watcher_args(
            ["--board", "/a/.team-status/board", "--board", "/b/board",
             "--until-empty", "--idle-exit-after", "30", "--once"],
            source_flag="--db", source_default="/default", prog="adapter",
        )
        self.assertEqual(opts["boards"], ["/a/.team-status/board", "/b/board"])
        self.assertEqual(opts["board"], "/a/.team-status/board")
        self.assertEqual(opts["idle_exit_after"], 30.0)
        self.assertTrue(opts["until_empty"])
        self.assertTrue(opts["once"])
        for bad in ("-1", "abc"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                c.parse_watcher_args(
                    ["--idle-exit-after", bad], source_flag="--db",
                    source_default="/default", prog="adapter",
                )

    def test_resolve_boards_and_state_skips_missing_entries_and_dies_when_all_missing(self):
        c = self.common
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            good = root / "good" / ".team-status" / "board"
            good.parent.mkdir(parents=True)
            good.write_text("#!/usr/bin/env python3\n")
            missing = root / "missing" / ".team-status" / "board"
            pairs, warnings = c.resolve_boards_and_state(
                [str(good), str(missing)], prog="adapter")
            self.assertEqual(pairs, [(good, good.parent)])
            self.assertEqual(len(warnings), 1)
            self.assertIn("skipping board", warnings[0])
            self.assertEqual(c.workspace_slug(good.parent), "good")
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                c.resolve_boards_and_state([str(missing)], prog="adapter")

    def test_run_daemon_loop_idle_exit_uses_injected_clock_and_keeps_state(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            status = state_dir / "status.json"
            status.write_text('{"untouched": true}')
            clock = {"t": 1000.0}
            calls = {"n": 0}

            def step_fn():
                calls["n"] += 1

            c.run_daemon_loop(
                state_dir, ".idle.pid", step_fn, 30, idle_exit_after=120,
                live_fn=lambda: 0,
                sleep_fn=lambda sec: clock.__setitem__("t", clock["t"] + sec),
                now_fn=lambda: clock["t"],
            )
            self.assertGreaterEqual(calls["n"], 4)
            self.assertFalse((state_dir / ".idle.pid").exists())
            self.assertTrue((state_dir / ".idle.pid.lastpoll").exists())
            self.assertFalse((state_dir / ".idle.pid.lasteffective").exists())
            self.assertEqual(status.read_text(), '{"untouched": true}')

    def test_run_daemon_loop_never_exits_while_live(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            clock = {"t": 0.0}
            calls = {"n": 0}

            def step_fn():
                calls["n"] += 1
                if calls["n"] > 3:
                    raise SystemExit(0)

            with self.assertRaises(SystemExit):
                c.run_daemon_loop(
                    state_dir, ".live.pid", step_fn, 30, idle_exit_after=120,
                    live_fn=lambda: 1,
                    sleep_fn=lambda sec: clock.__setitem__("t", clock["t"] + sec),
                    now_fn=lambda: clock["t"],
                )
            self.assertEqual(calls["n"], 4)
            self.assertFalse((state_dir / ".live.pid").exists())

    def test_run_daemon_loop_multi_dir_stamps_and_live_counts(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            first = root / "first"
            second = root / "second"
            for path in (first, second):
                path.mkdir()
                batch = path / "b1"
                batch.mkdir()
                (batch / "status.json").write_text(json.dumps({
                    "batch": "b1", "ts": int(time.time() * 1000),
                    "lanes": [{"id": "A", "session": "s-" + path.name, "state": "r"}],
                }))
            clock = {"t": 0.0}
            calls = {"n": 0}

            def step_fn():
                calls["n"] += 1
                return {str(first): 2, str(second): 0}

            c.run_daemon_loop(
                [first, second], ".multi.pid", step_fn, 60, idle_exit_after=60,
                live_fn=lambda: 0,
                sleep_fn=lambda sec: clock.__setitem__("t", clock["t"] + sec),
                now_fn=lambda: clock["t"],
            )
            self.assertEqual(calls["n"], 2)
            for path in (first, second):
                self.assertTrue((path / ".multi.pid.lastpoll").exists())
            self.assertTrue((first / ".multi.pid.lasteffective").exists())
            self.assertFalse((second / ".multi.pid.lasteffective").exists())
            self.assertEqual(c.count_live_batches(first), 1)
            self.assertEqual(c.count_live_batches(second), 1)

    def test_status_daemon_keeps_first_line_and_names_workspaces(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            states = []
            for name, sessions in (("alpha", ["s1"]), ("beta", ["s2", "s3"])):
                state_dir = root / name / ".team-status"
                state_dir.mkdir(parents=True)
                (state_dir / "board").write_text("#!/usr/bin/env python3\n")
                batch = state_dir / "b1"
                batch.mkdir()
                (batch / "status.json").write_text(json.dumps({
                    "batch": "b1", "ts": int(time.time() * 1000),
                    "lanes": [{"id": "A", "session": sid, "state": "r"} for sid in sessions],
                }))
                states.append(state_dir)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                c.status_daemon(states, ".test.pid", "test_marker")
            lines = out.getvalue().splitlines()
            self.assertEqual(lines[0], "stopped")
            self.assertIn("board: alpha", lines)
            self.assertIn("live: 1 batches · targets: 1 sessions", lines)
            self.assertIn("board: beta", lines)
            self.assertIn("live: 1 batches · targets: 2 sessions", lines)
            self.assertIn("last poll: never · last effective: never", lines)

            now_ms = int(time.time() * 1000)
            (states[0] / ".test.pid.lastpoll").write_text(str(now_ms))
            (states[0] / ".test.pid.lasteffective").write_text(str(now_ms))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                c.status_daemon(states[0], ".test.pid", "test_marker")
            self.assertIn("last poll: 0s ago · last effective: 0s ago", out.getvalue())

    def test_daemon_loop_ticks_board_index(self):
        c = self.common
        with tempfile.TemporaryDirectory() as td:
            state_dir = pathlib.Path(td)
            board = state_dir / "board"
            board.write_text('#!/bin/sh\necho "$@" >> "$(dirname "$0")/calls.log"\n')
            board.chmod(0o755)
            pid_name = ".test-watcher.pid"
            calls = {"n": 0}

            def step_fn():
                calls["n"] += 1
                if calls["n"] > 1:
                    raise SystemExit(0)

            old_tick = c.INDEX_TICK_SEC
            c.INDEX_TICK_SEC = 0.0
            try:
                with self.assertRaises(SystemExit):
                    c.run_daemon_loop(state_dir, pid_name, step_fn, 0.05)
            finally:
                c.INDEX_TICK_SEC = old_tick
            self.assertIn("index --if-stale", (state_dir / "calls.log").read_text())


class _BoardFixtureMixin:
    def _setup_board(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)

    def _teardown_board(self):
        # Ensure any read-only test fixtures can be cleaned up cleanly (never follow symlinks)
        for root, dirs, files in os.walk(self.ws):
            os.chmod(root, 0o755)
            for d in dirs:
                p = os.path.join(root, d)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, 0o755)
                    except OSError:
                        pass
            for f in files:
                p = os.path.join(root, f)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, 0o644)
                    except OSError:
                        pass
        self._td.cleanup()

    def _run_board(self, *args, sid_env=None):
        return subprocess.run(
            [sys.executable, str(self.board), *args],
            capture_output=True, text=True,
            env=_clean_board_env(sid_env), check=True,
        )

    def _batch_doc(self, batch):
        return json.loads((self.state / batch / "status.json").read_text())

    def _lanes(self, batch):
        return {lane["id"]: lane for lane in self._batch_doc(batch)["lanes"]}


class ClaudeCodeWatcherTest(_BoardFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._setup_board()
        self.projects_dir = self.ws / "claude_projects"
        self.proj = self.projects_dir / "-home-dev-app"
        self.proj.mkdir(parents=True)

    def tearDown(self):
        self._teardown_board()

    def _write_jsonl(self, sid, lines):
        p = self.proj / f"{sid}.jsonl"
        p.write_text("\n".join(json.dumps(item) for item in lines) + "\n")
        return p

    def test_claude_watcher_milestones_deduped_usage_and_read_only(self):
        batch = "20261206-1100"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=EX-IDEA-017; B=BUG-1; C=BUG-2",
            sid_env={"CLAUDE_SESSION_ID": "cc_lead"},
        )
        self._run_board("A=r", "--session", "A", "cc_a", sid_env={"CLAUDE_SESSION_ID": "cc_lead"})
        self._run_board("B=r", "--session", "B", "cc_b", sid_env={"CLAUDE_SESSION_ID": "cc_lead"})
        self._run_board("C=d:abc123", "--session", "C", "cc_c", sid_env={"CLAUDE_SESSION_ID": "cc_lead"})

        # Session A: streamed message id repeated twice (must NOT double count),
        # cache drop on step 3, active Bash test tool with secret in command.
        self._write_jsonl("cc_a", [
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:00:01Z",
                "message": {
                    "id": "msg_1",
                    "content": [{"type": "thinking", "thinking": "private"}],
                    "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 8000, "cache_read_input_tokens": 50000, "output_tokens": 100},
                },
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:00:02Z",
                "message": {
                    "id": "msg_1",
                    "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "/secret/path/board.py"}}],
                    "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 8000, "cache_read_input_tokens": 50000, "output_tokens": 250},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:03Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_1", "is_error": False}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:00:04Z",
                "message": {
                    "id": "msg_2",
                    "content": [{"type": "tool_use", "id": "tu_2", "name": "Edit", "input": {"file_path": "/secret/path/parser.py"}}],
                    "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 61000, "output_tokens": 400},
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:05Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_2", "is_error": False}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:00:06Z",
                "message": {
                    "id": "msg_3",
                    "content": [{"type": "tool_use", "id": "tu_3", "name": "Bash", "input": {"command": "TOKEN=shhh pytest -q tests/"}}],
                    "usage": {"input_tokens": 30000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 5000, "output_tokens": 350},
                },
            },
        ])
        # Session B: finished turn
        self._write_jsonl("cc_b", [
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:01:00Z",
                "message": {
                    "id": "msg_b1",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "all done"}],
                    "usage": {"input_tokens": 500, "cache_read_input_tokens": 1000, "output_tokens": 80},
                },
            },
        ])
        # Session C: terminal lane gets no pulse, still gets usage
        self._write_jsonl("cc_c", [
            {
                "type": "assistant",
                "timestamp": "2026-12-06T10:01:00Z",
                "message": {
                    "id": "msg_c1",
                    "content": [{"type": "tool_use", "id": "tu_c", "name": "Edit", "input": {"file_path": "/tmp/x.py"}}],
                    "usage": {"input_tokens": 1200, "cache_read_input_tokens": 3000, "output_tokens": 90},
                },
            },
        ])

        # Enforce read-only source directory & files
        for p in self.proj.iterdir():
            os.chmod(p, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(self.proj, 0o555)
        os.chmod(self.projects_dir, 0o555)

        subprocess.run(
            [sys.executable, str(CLAUDE_WATCHER_BIN), "run", "--once",
             "--board", str(self.board), "--projects", str(self.projects_dir)],
            capture_output=True, text=True, check=True,
        )

        doc = self._batch_doc(batch)
        lanes = self._lanes(batch)
        self.assertEqual(lanes["A"]["activity"], "running tests")
        self.assertNotIn("shhh", lanes["A"]["activity"])
        self.assertEqual(lanes["B"]["activity"], "finished turn (awaiting lead)")
        self.assertNotIn("activity", lanes["C"])

        # Usage for cc_a: msg_1 (10000, 250, 50000) + msg_2 (2000, 400, 61000) + msg_3 (30000, 350, 5000)
        ua = doc["usage"]["cc_a"]
        self.assertEqual(ua["in"], 42000)
        self.assertEqual(ua["out"], 1000)
        self.assertEqual(ua["cache"], 116000)
        self.assertEqual(ua["peak_ctx"], 63000)
        self.assertEqual(ua["cache_drops"], 1)
        self.assertEqual(ua["cold_in"], 30000)
        self.assertEqual(ua["steps"], 3)
        self.assertEqual(doc["usage"]["cc_c"]["in"], 1200)
        self.assertEqual(doc["usage"]["cc_c"]["out"], 90)

    def test_claude_watcher_handles_tool_errors_api_errors_and_malformed_lines(self):
        mod = _load_module("claude_watcher_under_test", CLAUDE_WATCHER_BIN)
        p = self.proj / "cc_err.jsonl"
        p.write_text("\n".join([
            "{broken-json",
            json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-06T10:00:01Z",
                "message": {
                    "id": "m1",
                    "content": [{"type": "tool_use", "id": "tu_1", "name": "Edit", "input": {"file_path": "/a/b/foo.py"}}],
                },
            }),
            json.dumps({
                "type": "user",
                "timestamp": "2026-12-06T10:00:02Z",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_1", "is_error": True}]},
            }),
        ]) + "\n")
        snap = mod.parse_session_transcript(p)
        self.assertEqual(snap["activity"], "editing foo.py (error)")
        self.assertFalse(snap["is_running"])

        p.write_text(json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-06T10:00:03Z",
            "isApiErrorMessage": True,
        }) + "\n")
        snap2 = mod.parse_session_transcript(p)
        self.assertEqual(snap2["activity"], "session error")

    def test_claude_watcher_start_status_stop_lifecycle(self):
        st0 = subprocess.run(
            [sys.executable, str(CLAUDE_WATCHER_BIN), "status", "--board", str(self.board)],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(st0.stdout.splitlines()[0], "stopped")

        try:
            start = subprocess.run(
                [sys.executable, str(CLAUDE_WATCHER_BIN), "start",
                 "--board", str(self.board), "--projects", str(self.projects_dir),
                 "--interval", "0.5"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("started claude-code-watcher", start.stdout)

            st1 = subprocess.run(
                [sys.executable, str(CLAUDE_WATCHER_BIN), "status", "--board", str(self.board)],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(st1.stdout.splitlines()[0].startswith("running (pid "))
        finally:
            stop = subprocess.run(
                [sys.executable, str(CLAUDE_WATCHER_BIN), "stop", "--board", str(self.board)],
                capture_output=True, text=True, check=True,
            )
        self.assertIn("stopped claude-code-watcher", stop.stdout)
        st2 = subprocess.run(
            [sys.executable, str(CLAUDE_WATCHER_BIN), "status", "--board", str(self.board)],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(st2.stdout.splitlines()[0], "stopped")


class CodexWatcherTest(_BoardFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._setup_board()
        self.sessions_dir = self.ws / "codex_sessions"
        self.day_dir = self.sessions_dir / "2026" / "12" / "06"
        self.day_dir.mkdir(parents=True)

    def tearDown(self):
        self._teardown_board()

    def test_codex_watcher_rollouts_meta_fallback_and_read_only(self):
        batch = "20261206-1110"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=EX-IDEA-017; B=BUG-10",
            sid_env={"CODEX_SESSION_ID": "cx_lead"},
        )
        self._run_board("A=r", "--session", "A", "cx_a", sid_env={"CODEX_SESSION_ID": "cx_lead"})
        self._run_board("B=r", "--session", "B", "cx_b", sid_env={"CODEX_SESSION_ID": "cx_lead"})

        # Session A: standard rollout filename containing sid, apply_patch + token_count
        rollout_a = self.day_dir / "rollout-2026-12-06T10-00-00-cx_a.jsonl"
        rollout_a.write_text("\n".join(json.dumps(x) for x in [
            {"type": "session_meta", "timestamp": "2026-12-06T10:00:00Z", "payload": {"id": "cx_a"}},
            {
                "type": "event_msg", "timestamp": "2026-12-06T10:00:01Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 60000, "cached_input_tokens": 50000, "output_tokens": 200, "reasoning_output_tokens": 50},
                        "last_token_usage": {"input_tokens": 60000, "cached_input_tokens": 50000, "output_tokens": 200, "reasoning_output_tokens": 50},
                    },
                },
            },
            # Duplicate snapshot should not add an extra step
            {
                "type": "event_msg", "timestamp": "2026-12-06T10:00:02Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 60000, "cached_input_tokens": 50000, "output_tokens": 200, "reasoning_output_tokens": 50},
                        "last_token_usage": {"input_tokens": 60000, "cached_input_tokens": 50000, "output_tokens": 200, "reasoning_output_tokens": 50},
                    },
                },
            },
            {
                "type": "event_msg", "timestamp": "2026-12-06T10:00:03Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 95000, "cached_input_tokens": 55000, "output_tokens": 500, "reasoning_output_tokens": 120},
                        "last_token_usage": {"input_tokens": 35000, "cached_input_tokens": 5000, "output_tokens": 300, "reasoning_output_tokens": 70},
                    },
                },
            },
            {
                "type": "response_item", "timestamp": "2026-12-06T10:00:04Z",
                "payload": {
                    "type": "custom_tool_call",
                    "call_id": "call_1",
                    "name": "apply_patch",
                    "input": "*** Begin Patch\n*** Update File: /secret/dir/codex_watcher.py\n-PASSWORD=123\n+PASSWORD=456\n*** End Patch\n",
                },
            },
        ]) + "\n")

        # Session B: filename does NOT include sid -> discovered via session_meta header
        rollout_b = self.day_dir / "rollout-2026-12-06T10-05-00-opaque.jsonl"
        rollout_b.write_text("\n".join(json.dumps(x) for x in [
            {"type": "session_meta", "timestamp": "2026-12-06T10:05:00Z", "payload": {"id": "cx_b"}},
            {"type": "event_msg", "timestamp": "2026-12-06T10:05:02Z", "payload": {"type": "turn_aborted"}},
        ]) + "\n")

        os.chmod(rollout_a, 0o444)
        os.chmod(rollout_b, 0o444)
        os.chmod(self.day_dir, 0o555)

        subprocess.run(
            [sys.executable, str(CODEX_WATCHER_BIN), "run", "--once",
             "--board", str(self.board), "--sessions", str(self.sessions_dir)],
            capture_output=True, text=True, check=True,
        )

        doc = self._batch_doc(batch)
        lanes = self._lanes(batch)
        self.assertEqual(lanes["A"]["activity"], "editing codex_watcher.py")
        self.assertNotIn("PASSWORD", lanes["A"]["activity"])
        self.assertEqual(lanes["B"]["activity"], "session aborted")

        # OpenAI total_token_usage: input=95000, cached=55000 -> uncached in=40000
        ua = doc["usage"]["cx_a"]
        self.assertEqual(ua["in"], 40000)
        self.assertEqual(ua["out"], 500)
        self.assertEqual(ua["cache"], 55000)
        self.assertEqual(ua["reasoning"], 120)
        self.assertEqual(ua["peak_ctx"], 60000)
        self.assertEqual(ua["cache_drops"], 1)
        self.assertEqual(ua["cold_in"], 30000)
        self.assertEqual(ua["steps"], 2)

    def test_codex_watcher_handles_function_call_errors_and_task_complete(self):
        mod = _load_module("codex_watcher_under_test", CODEX_WATCHER_BIN)
        p = self.day_dir / "rollout-cx_err.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in [
            {"type": "response_item", "timestamp": "2026-12-06T10:00:01Z",
             "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command",
                         "arguments": json.dumps({"cmd": "SECRET=1 pytest -q"})}},
            {"type": "response_item", "timestamp": "2026-12-06T10:00:02Z",
             "payload": {"type": "function_call_output", "call_id": "c1",
                         "output": json.dumps({"output": "SECRET=1 fail", "metadata": {"exit_code": 1}})}},
        ]) + "\n")
        snap = mod.parse_rollout(p)
        self.assertEqual(snap["activity"], "running tests (error)")
        self.assertNotIn("SECRET", snap["activity"])

        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "event_msg", "timestamp": "2026-12-06T10:00:03Z",
                "payload": {"type": "task_complete"},
            }) + "\n")
        snap2 = mod.parse_rollout(p)
        self.assertEqual(snap2["activity"], "finished turn (awaiting lead)")


class AntigravityWatcherTest(_BoardFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._setup_board()
        self.brain_dir = self.ws / "antigravity_brain"
        self.brain_dir.mkdir(parents=True)

    def tearDown(self):
        self._teardown_board()

    def _write_transcript(self, sid, lines):
        logs_dir = self.brain_dir / sid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        p = logs_dir / "transcript.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        return p

    def test_antigravity_watcher_milestones_deduped_usage_and_read_only(self):
        batch = "20261206-1325"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=EX-IDEA-017; B=BUG-20; C=BUG-21",
            sid_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_lead"},
        )
        self._run_board("A=r", "--session", "A", "ag_a", sid_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_lead"})
        self._run_board("B=r", "--session", "B", "ag_b", sid_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_lead"})
        self._run_board("C=d:def456", "--session", "C", "ag_c", sid_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_lead"})

        # Session A: duplicate step_index (must not double-count), cache drop on step 3,
        # meta tool update_focus alongside run_command with secret in CommandLine.
        p_a = self._write_transcript("ag_a", [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-06T12:00:00Z"},
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "RUNNING",
                "created_at": "2026-12-06T12:00:01Z",
                "input_tokens": 10000, "cache_read_tokens": 50000, "output_tokens": 120,
                "tool_calls": [{"name": "read_file", "args": {"Path": "/secret/repo/board.py"}}],
            },
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:00:02Z",
                "input_tokens": 10000, "cache_read_tokens": 50000, "output_tokens": 250,
                "tool_calls": [{"name": "read_file", "args": {"Path": "/secret/repo/board.py"}}],
            },
            {
                "step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:00:03Z",
                "input_tokens": 2000, "cache_read_tokens": 61000, "output_tokens": 300,
                "tool_calls": [{"name": "edit_file", "args": {"Path": "/secret/repo/parser.py"}}],
            },
            {
                "step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:00:04Z",
                "input_tokens": 30000, "cache_read_tokens": 5000, "output_tokens": 450,
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "API_SECRET=xyz pytest -q tests/"}},
                    {"name": "update_focus", "args": {"focus": "Running tests"}},
                ],
            },
            {"step_index": 6, "type": "GENERIC", "status": "RUNNING", "created_at": "2026-12-06T12:00:05Z"},
        ])
        # Session B: finished turn without tool_calls
        p_b = self._write_transcript("ag_b", [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:01:00Z",
                "input_tokens": 600, "cache_read_tokens": 2000, "output_tokens": 90,
                "content": "Completed the change.",
            },
        ])
        # Session C: terminal lane gets no pulse, still gets final usage
        p_c = self._write_transcript("ag_c", [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:01:00Z",
                "input_tokens": 1100, "cache_read_tokens": 4000, "output_tokens": 75,
                "tool_calls": [{"name": "edit_file", "args": {"Path": "/tmp/x.py"}}],
            },
        ])

        for p in (p_a, p_b, p_c):
            os.chmod(p, 0o444)
            os.chmod(p.parent, 0o555)

        subprocess.run(
            [sys.executable, str(ANTIGRAVITY_WATCHER_BIN), "run", "--once",
             "--board", str(self.board), "--brain", str(self.brain_dir)],
            capture_output=True, text=True, check=True,
        )

        doc = self._batch_doc(batch)
        lanes = self._lanes(batch)
        self.assertEqual(lanes["A"]["activity"], "running tests")
        self.assertNotIn("API_SECRET", lanes["A"]["activity"])
        self.assertEqual(lanes["B"]["activity"], "finished turn (awaiting lead)")
        self.assertNotIn("activity", lanes["C"])

        ua = doc["usage"]["ag_a"]
        self.assertEqual(ua["in"], 42000)
        self.assertEqual(ua["out"], 1000)
        self.assertEqual(ua["cache"], 116000)
        self.assertEqual(ua["peak_ctx"], 63000)
        self.assertEqual(ua["cache_drops"], 1)
        self.assertEqual(ua["cold_in"], 30000)
        self.assertEqual(ua["steps"], 3)
        self.assertEqual(doc["usage"]["ag_c"]["in"], 1100)
        self.assertEqual(doc["usage"]["ag_c"]["out"], 75)

    def test_antigravity_watcher_handles_errors_cancellations_and_malformed_lines(self):
        mod = _load_module("antigravity_watcher_under_test", ANTIGRAVITY_WATCHER_BIN)
        p = self._write_transcript("ag_err", [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-12-06T12:00:01Z",
                "tool_calls": [{"name": "edit_file", "args": {"Path": "/a/b/foo.py"}}],
            },
            {"step_index": 2, "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-06T12:00:02Z"},
        ])
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("{corrupt-json\n")
        snap = mod.parse_transcript(p)
        self.assertEqual(snap["activity"], "editing foo.py (error)")
        self.assertFalse(snap["is_running"])

        p2 = self._write_transcript("ag_abort", [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "CANCELED", "created_at": "2026-12-06T12:00:03Z"},
        ])
        self.assertEqual(mod.parse_transcript(p2)["activity"], "session aborted")


class HookAdapterTest(_BoardFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._setup_board()
        self.batch = "20261206-1120"
        self._run_board(
            "init", "--batch", self.batch, "--repo", "app",
            "--lanes", "A=EX-IDEA-017; B=BUG-99",
            sid_env={"AGENT_MONITOR_SESSION_ID": "lead_hook"},
        )
        self._run_board("A=r", "--session", "A", "hook_a", sid_env={"AGENT_MONITOR_SESSION_ID": "lead_hook"})
        self._run_board("B=r", "--session", "B", "hook_b", sid_env={"AGENT_MONITOR_SESSION_ID": "lead_hook"})

    def tearDown(self):
        self._teardown_board()

    def test_ingest_claude_code_hook_stdin_and_session_lock(self):
        payload = json.dumps({
            "session_id": "hook_a",
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "SECRET_TOKEN=xyz python3 -m unittest discover -s tests"},
        })
        r = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest", "--board", str(self.board)],
            input=payload, capture_output=True, text=True, check=True,
        )
        self.assertIn("ingested 1 pulse(s), 0 usage(s)", r.stdout)
        lane_a = self._lanes(self.batch)["A"]
        self.assertEqual(lane_a["activity"], "running tests")
        self.assertNotIn("SECRET_TOKEN", lane_a["activity"])

        # Mismatched session attempting to target lane B must be rejected by board lock
        bad = json.dumps({
            "session_id": "hook_a",
            "batch": self.batch,
            "lane": "B",
            "activity": "hijack attempt",
        })
        r2 = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest", "--board", str(self.board)],
            input=bad, capture_output=True, text=True, check=True,
        )
        self.assertIn("ingested 0 pulse(s), 0 usage(s)", r2.stdout)
        self.assertNotIn("activity", self._lanes(self.batch)["B"])

    def test_ingest_ndjson_file_with_usage_and_activity_cap(self):
        ndjson_path = self.ws / "events.jsonl"
        long_act = "   custom\nmilestone   " + ("a" * 200)
        ndjson_path.write_text("\n".join([
            json.dumps({
                "session_id": "hook_a",
                "hook_event_name": "PostToolUseFailure",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/tmp/x/app.py"},
            }),
            json.dumps({
                "session_id": "hook_b",
                "activity": long_act,
                "usage": {"in": 1500, "out": 250, "cache": 9000, "reasoning": 40},
                "metrics": {"peak_ctx": 10500, "cache_drops": 0, "cold_in": 0, "steps": 2},
            }),
        ]) + "\n")
        os.chmod(ndjson_path, 0o444)

        r = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest",
             "--board", str(self.board), "--file", str(ndjson_path)],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("ingested 2 pulse(s), 1 usage(s)", r.stdout)
        lanes = self._lanes(self.batch)
        self.assertEqual(lanes["A"]["activity"], "editing app.py (error)")
        self.assertEqual(len(lanes["B"]["activity"]), 160)
        self.assertTrue(lanes["B"]["activity"].startswith("custom milestone "))
        ub = self._batch_doc(self.batch)["usage"]["hook_b"]
        self.assertEqual(ub["in"], 1500)
        self.assertEqual(ub["out"], 250)
        self.assertEqual(ub["cache"], 9000)
        self.assertEqual(ub["reasoning"], 40)
        self.assertEqual(ub["peak_ctx"], 10500)
        self.assertEqual(ub["steps"], 2)

    def test_webhook_server_loopback_validation_and_http_handling(self):
        # Non-loopback host rejected via CLI (exit 2)
        bad_cli = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "serve",
             "--board", str(self.board), "--host", "0.0.0.0", "--port", "0"],
            capture_output=True, text=True,
        )
        self.assertEqual(bad_cli.returncode, 2)

        mod = _load_module("hook_adapter_under_test", HOOK_ADAPTER_BIN)
        with self.assertRaises(ValueError):
            mod.make_webhook_server("0.0.0.0", 0, self.board, self.state)

        server = mod.make_webhook_server("127.0.0.1", 0, self.board, self.state)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/hook"

            # Valid NDJSON POST
            body = "\n".join([
                json.dumps({"session_id": "hook_a", "hook_event_name": "Stop"}),
                json.dumps({"session_id": "hook_a", "tokens": {"input_tokens": 500, "output_tokens": 60}}),
            ]).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "application/x-ndjson"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data, {"ok": True, "pulses": 1, "usages": 1})

            self.assertEqual(self._lanes(self.batch)["A"]["activity"], "finished turn (awaiting lead)")
            self.assertEqual(self._batch_doc(self.batch)["usage"]["hook_a"]["in"], 500)

            # Invalid JSON -> 400
            req_bad = urllib.request.Request(url, data=b"{not-json", method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            # Oversized payload -> 413
            req_big = urllib.request.Request(url, data=b"x" * (mod.MAX_BODY_BYTES + 10), method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_big, timeout=5)
            self.assertEqual(ctx.exception.code, 413)
            ctx.exception.close()

            # GET -> 405
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(ctx.exception.code, 405)
            ctx.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_ingest_antigravity_camelcase_hooks_with_reply_json(self):
        # PreToolUse must reply with {"decision": "allow"}
        pre = json.dumps({
            "conversationId": "hook_a",
            "hookEventName": "PreToolUse",
            "toolCall": {
                "id": "tc_1",
                "name": "run_command",
                "args": {"CommandLine": "SECRET=99 ruff check ."},
            },
        })
        r1 = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest",
             "--reply-json", "--board", str(self.board)],
            input=pre, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r1.stdout), {"decision": "allow"})
        self.assertEqual(self._lanes(self.batch)["A"]["activity"], "running lint gate")
        self.assertNotIn("SECRET", self._lanes(self.batch)["A"]["activity"])

        # PostToolUse with error replies {} and appends (error)
        post = json.dumps({
            "conversationId": "hook_a",
            "hookEventName": "PostToolUse",
            "toolCall": {"id": "tc_1", "name": "edit_file", "args": {"Path": "/x/y/app.py"}},
            "error": "permission denied",
        })
        r2 = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest",
             "--reply-json", "--board", str(self.board)],
            input=post, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r2.stdout), {})
        self.assertEqual(self._lanes(self.batch)["A"]["activity"], "editing app.py (error)")

        # Stop with USER_CANCELED -> session aborted
        stop = json.dumps({
            "conversationId": "hook_a",
            "hookEventName": "Stop",
            "terminationReason": "USER_CANCELED",
            "error": "",
        })
        r3 = subprocess.run(
            [sys.executable, str(HOOK_ADAPTER_BIN), "ingest",
             "--reply-json", "--board", str(self.board)],
            input=stop, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r3.stdout), {})
        self.assertEqual(self._lanes(self.batch)["A"]["activity"], "session aborted")


class DriftReporterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = _load_module("adapter_common_for_drift", COMMON_BIN)
        cls.drift = _load_module("adapter_drift_under_test", DRIFT_BIN)

    def _reporter(self, state_dir, stream=None):
        clock = {"t": 1_000_000.0}
        reporter = self.drift.DriftReporter(
            state_dir, ".test-watcher.pid", "test-watcher",
            now_fn=lambda: clock["t"], stream=stream,
        )
        return reporter, clock

    def test_report_is_rate_limited_per_signature_and_changed_detail_is_loud(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            out = io.StringIO()
            reporter, clock = self._reporter(state, stream=out)
            self.assertTrue(reporter.report("sqlite-schema", "missing table session_v2"))
            first = out.getvalue()
            self.assertIn(
                "test-watcher: drift: sqlite-schema: missing table session_v2", first)
            self.assertIn("(1x since 0s ago; see ", first)
            self.assertIn(".test-watcher.drift.json", first)

            clock["t"] += 60
            self.assertFalse(reporter.report("sqlite-schema", "missing table session_v2"))
            self.assertEqual(out.getvalue(), first, "cooldown must stay silent")

            self.assertTrue(
                reporter.report("sqlite-schema", "session_v2 missing column model"))
            self.assertIn("missing column model", out.getvalue())

            clock["t"] += 601
            self.assertTrue(
                reporter.report("sqlite-schema", "session_v2 missing column model"))
            self.assertIn("(2x since 10m ago", out.getvalue())

    def test_persisted_doc_fields_and_ok_marks_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            reporter, clock = self._reporter(state, stream=io.StringIO())
            reporter.report("source-missing", "store not found: /tmp/x")
            path = state / ".test-watcher.drift.json"
            doc = json.loads(path.read_text())
            self.assertEqual(
                set(doc),
                {"adapter", "kind", "detail", "first_seen_ms", "last_seen_ms",
                 "last_ok_ms", "count"},
            )
            self.assertEqual(doc["adapter"], "test-watcher")
            self.assertEqual(doc["kind"], "source-missing")
            self.assertEqual(doc["count"], 1)
            self.assertGreater(doc["first_seen_ms"], 0)
            self.assertEqual(doc["last_ok_ms"], 0)

            clock["t"] += 5
            reporter.ok()
            doc2 = json.loads(path.read_text())
            self.assertGreater(doc2["last_ok_ms"], doc2["last_seen_ms"])

            clean = state / "clean"
            clean.mkdir()
            healthy, _ = self._reporter(clean)
            healthy.ok()
            self.assertFalse((clean / ".test-watcher.drift.json").exists())

    def test_note_missing_reports_at_exactly_the_miss_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            reporter, _ = self._reporter(pathlib.Path(td))
            for _ in range(self.drift.DRIFT_MISS_POLLS - 1):
                self.assertIsNone(reporter.note_missing("ses_x"))
            self.assertEqual(
                reporter.note_missing("ses_x"),
                f"no transcript for session ses_x after {self.drift.DRIFT_MISS_POLLS} polls",
            )
            reporter.note_found("ses_x")
            self.assertIsNone(reporter.note_missing("ses_x"))

    def test_for_state_returns_one_reporter_per_key(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            first = self.drift.for_state(state, ".p1.pid", "prog-one")
            self.assertIs(first, self.drift.for_state(state, ".p1.pid", "prog-one"))
            self.assertIsNot(first, self.drift.for_state(state, ".p2.pid", "prog-one"))

    def test_status_daemon_renders_drift_none_and_drift_line(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td) / "ws" / ".team-status"
            state.mkdir(parents=True)
            (state / "board").write_text("#!/usr/bin/env python3\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(state, ".test-watcher.pid", "test_marker")
            self.assertIn("drift: none", out.getvalue().splitlines())

            now_ms = int(time.time() * 1000)
            doc = {
                "adapter": "test-watcher", "kind": "sqlite-schema",
                "detail": "missing table session_v2",
                "first_seen_ms": now_ms - 120000, "last_seen_ms": now_ms - 60000,
                "last_ok_ms": 0, "count": 3,
            }
            (state / ".test-watcher.drift.json").write_text(json.dumps(doc))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(state, ".test-watcher.pid", "test_marker")
            text = out.getvalue()
            self.assertIn(
                "drift: sqlite-schema: missing table session_v2 · 3x · "
                "first 2m ago · last 1m ago", text)
            self.assertNotIn("recovered", text)

            doc["last_ok_ms"] = now_ms - 1000
            (state / ".test-watcher.drift.json").write_text(json.dumps(doc))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(state, ".test-watcher.pid", "test_marker")
            self.assertIn("recovered 1s ago", out.getvalue())

            (state / ".test-watcher.drift.json").write_text("{not-json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(state, ".test-watcher.pid", "test_marker")
            self.assertIn("drift: none", out.getvalue().splitlines())


class AdapterContractFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((FIXTURES_DIR / "manifest.json").read_text())
        cls.opencode = _load_module("opencode_watcher_for_fixtures", OPENCODE_WATCHER_BIN)
        cls.modules = {
            "claude_code": _load_module("claude_watcher_for_fixtures", CLAUDE_WATCHER_BIN),
            "codex": _load_module("codex_watcher_for_fixtures", CODEX_WATCHER_BIN),
            "antigravity": _load_module(
                "antigravity_watcher_for_fixtures", ANTIGRAVITY_WATCHER_BIN),
        }
        cls.parsers = {
            "claude_code": "parse_session_transcript",
            "codex": "parse_rollout",
            "antigravity": "parse_transcript",
        }

    def test_manifest_lists_every_adapter_with_fixture_tier_and_capture(self):
        self.assertEqual(self.manifest["schema_version"], 1)
        adapters = self.manifest["adapters"]
        self.assertEqual(
            set(adapters), {"opencode", "antigravity", "claude_code", "codex"})
        for name, meta in adapters.items():
            self.assertEqual(
                set(meta),
                {"fixture", "kind", "harness_version", "captured", "tier"}, name)
            self.assertTrue((FIXTURES_DIR / meta["fixture"]).is_file(), name)
            self.assertEqual(meta["captured"], "2026-12-08", name)
            self.assertIn(meta["tier"], {"dogfooded", "best-effort"}, name)
            self.assertTrue(meta["harness_version"], name)
        self.assertEqual(adapters["opencode"]["tier"], "dogfooded")
        self.assertEqual(adapters["antigravity"]["tier"], "dogfooded")
        self.assertEqual(adapters["claude_code"]["tier"], "best-effort")
        self.assertEqual(adapters["codex"]["tier"], "best-effort")

    def test_adapter_contract_fixtures_parse_and_are_version_stamped(self):
        for name, parser_name in self.parsers.items():
            meta = self.manifest["adapters"][name]
            path = FIXTURES_DIR / meta["fixture"]
            snap = getattr(self.modules[name], parser_name)(path)
            self.assertIsNotNone(snap, name)
            self.assertNotEqual(snap["activity"], "starting", name)
            self.assertNotEqual(tuple(snap["usage"]), (0, 0, 0, 0), name)
            line_count = sum(
                1 for line in path.read_text().splitlines() if line.strip())
            self.assertEqual(snap["records"]["total"], line_count, name)
            self.assertGreater(snap["records"]["recognized"], 0, name)

    def test_opencode_schema_fixture_matches_required_tables(self):
        doc = json.loads((FIXTURES_DIR / "opencode_schema.json").read_text())
        self.assertEqual(doc["harness"], "opencode")
        self.assertEqual(
            doc["harness_version"],
            self.manifest["adapters"]["opencode"]["harness_version"])
        self.assertEqual(doc["captured"], "2026-12-08")
        self.assertTrue(doc["upstream_columns_ignored"])
        self.assertEqual(
            {table: tuple(columns) for table, columns in doc["tables"].items()},
            {table: tuple(columns)
             for table, columns in self.opencode.REQUIRED_TABLES.items()},
        )
        self.assertEqual(len(doc["tables"]["session_v2"]), 12)
        self.assertEqual(len(doc["tables"]["session_part"]), 5)
        self.assertEqual(len(doc["tables"]["session_message"]), 4)

    def test_readme_tier_matrix_lists_every_adapter_with_tier(self):
        text = (REPO_DIR / "README.md").read_text()
        start = "<!-- adapter-tier-matrix:start -->"
        end = "<!-- adapter-tier-matrix:end -->"
        self.assertIn(start, text)
        self.assertIn(end, text)
        block = text.split(start, 1)[1].split(end, 1)[0]
        for rel in (
            "adapters/hook_adapter.py",
            "adapters/opencode_watcher.py",
            "adapters/antigravity_watcher.py",
            "adapters/claude_code_watcher.py",
            "adapters/codex_watcher.py",
        ):
            self.assertIn(rel, block)
        for tier in ("Preferred", "Dogfooded daily", "Best-effort (unverified)"):
            self.assertIn(tier, block)
        self.assertIn("drift: none", text)
        self.assertIn(
            self.manifest["adapters"]["opencode"]["harness_version"], block)


class AdapterJsonlDriftTest(_BoardFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._setup_board()
        self.drift = _load_module("adapter_drift_for_jsonl_e2e", DRIFT_BIN)
        self.drift._REGISTRY.clear()

    def tearDown(self):
        self._teardown_board()

    def _record_lane(self, batch, sid, item="BUG-047"):
        self._run_board(
            "init", "--batch", batch, "--repo", "app", "--lanes", f"A={item}",
            sid_env={"AGENT_MONITOR_SESSION_ID": "lead_e2e"},
        )
        self._run_board(
            "A=r", "--session", "A", sid,
            sid_env={"AGENT_MONITOR_SESSION_ID": "lead_e2e"},
        )

    def _store_paths(self, sid):
        claude = self.ws / "claude_projects"
        codex = self.ws / "codex_sessions" / "2026" / "12" / "08"
        anti = self.ws / "antigravity_brain"
        return {
            "claude_code": (claude, claude / f"{sid}.jsonl"),
            "codex": (codex, codex / f"rollout-{sid}.jsonl"),
            "antigravity": (
                anti, anti / sid / ".system_generated" / "logs" / "transcript.jsonl"),
        }

    def test_unknown_transcript_shapes_drift_and_fixture_controls_stay_quiet(self):
        bins = {
            "claude_code": CLAUDE_WATCHER_BIN,
            "codex": CODEX_WATCHER_BIN,
            "antigravity": ANTIGRAVITY_WATCHER_BIN,
        }
        fixtures = {
            "claude_code": FIXTURES_DIR / "claude_code_transcript.jsonl",
            "codex": FIXTURES_DIR / "codex_rollout.jsonl",
            "antigravity": FIXTURES_DIR / "antigravity_transcript.jsonl",
        }
        for idx, name in enumerate(sorted(bins)):
            with self.subTest(adapter=name):
                self.drift._REGISTRY.clear()
                module = _load_module(f"jsonl_e2e_{name}", bins[name])
                sid = f"ses_{name}_fixture"
                store, path = self._store_paths(sid)[name]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "\n".join('{"type": "assistant_v2"}' for _ in range(24)) + "\n")
                self._record_lane(f"20261208-19{idx:02d}", sid, item=f"BUG-{470 + idx}")

                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    module.poll_once(self.board, self.state, store, {}, {}, {})
                text = err.getvalue()
                self.assertIn("drift: transcript-shape:", text)
                self.assertIn("unrecognized transcript record types (24 records)", text)

                lines = [
                    line for line in fixtures[name].read_text().splitlines()
                    if line.strip()
                ]
                path.write_text(
                    "\n".join(lines[i % len(lines)] for i in range(24)) + "\n")
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    module.poll_once(self.board, self.state, store, {}, {}, {})
                self.assertEqual(err.getvalue(), "", f"{name} control must stay quiet")

    def test_transcript_missing_reports_once_after_thirty_polls(self):
        module = _load_module("claude_watcher_missing_e2e", CLAUDE_WATCHER_BIN)
        sid = "ses_absent"
        self._record_lane("20261208-1950", sid)
        store = self.ws / "claude_projects"
        store.mkdir()
        err = io.StringIO()
        for _ in range(self.drift.DRIFT_MISS_POLLS):
            with contextlib.redirect_stderr(err):
                module.poll_once(self.board, self.state, store, {}, {}, {})
        text = err.getvalue()
        self.assertEqual(
            text.count(
                f"drift: transcript-missing: no transcript for session {sid} "), 1)
        self.assertIn(
            f"no transcript for session {sid} after "
            f"{self.drift.DRIFT_MISS_POLLS} polls", text)


class AdapterDaemonLifecycleTest(_BoardFixtureMixin, unittest.TestCase):
    """Real subprocess lifecycle coverage for the shared adapter daemon surface."""

    @classmethod
    def setUpClass(cls):
        cls.common = _load_module("adapter_common_lifecycle", COMMON_BIN)
        cls.claude = _load_module("claude_watcher_lifecycle", CLAUDE_WATCHER_BIN)
        cls.codex = _load_module("codex_watcher_lifecycle", CODEX_WATCHER_BIN)
        cls.antigravity = _load_module(
            "antigravity_watcher_lifecycle", ANTIGRAVITY_WATCHER_BIN)
        cls.hook = _load_module("hook_adapter_lifecycle", HOOK_ADAPTER_BIN)

    def setUp(self):
        self._setup_board()
        self.empty_projects = self.ws / "empty_projects"
        self.empty_projects.mkdir()

    def tearDown(self):
        self._teardown_board()

    @staticmethod
    def _wait_for(predicate, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return True
            except OSError:
                pass
            time.sleep(0.05)
        return False

    def _spawn(self, argv):
        return subprocess.Popen(
            [sys.executable, *[str(part) for part in argv]],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=_clean_board_env(), start_new_session=True,
        )

    def _reap(self, proc, pid_name):
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
        finally:
            with contextlib.suppress(OSError):
                (self.state / pid_name).unlink()

    def _cli(self, bin_path, *args):
        return subprocess.run(
            [sys.executable, str(bin_path), *args],
            capture_output=True, text=True, env=_clean_board_env(), check=True,
        )

    @staticmethod
    def _http_status(port):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            return code
        except OSError:
            return None
        return 200

    def _pulse_texts(self, batch):
        lane = self._lanes(batch)["A"]
        return [
            event.get("text", "")
            for event in lane.get("history", [])
            if event.get("kind") == "pulse"
        ]

    def test_stale_pid_status_stopped_and_stop_clears_without_signal(self):
        pid_file = self.state / ".probe-watcher.pid"
        pid_file.write_text(f"{os.getpid()}\n")
        try:
            self.assertFalse(
                self.common.is_adapter_pid(os.getpid(), "probe_marker_xyz"))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(
                    self.state, ".probe-watcher.pid", "probe_marker_xyz")
            self.assertEqual(out.getvalue().splitlines()[0], "stopped")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.stop_daemon(
                    self.state, ".probe-watcher.pid", "probe_marker_xyz",
                    "probe-watcher")
            self.assertEqual(out.getvalue().strip(), "no probe-watcher running")
            self.assertFalse(pid_file.exists())
            os.kill(os.getpid(), 0)  # PID reuse must never signal the test runner
        finally:
            with contextlib.suppress(OSError):
                pid_file.unlink()

    def test_start_refuses_live_daemon_and_reclaims_stale_pid(self):
        import signal

        pid_file = self.state / self.claude.PID_NAME
        pid_file.write_text(f"{os.getpid()}\n")
        live_pid = None
        stopped = None
        try:
            first = self._cli(
                CLAUDE_WATCHER_BIN, "start", "--board", str(self.board),
                "--projects", str(self.empty_projects), "--interval", "0.5")
            self.assertTrue(
                first.stdout.startswith("started claude-code-watcher (pid "),
                first.stdout)
            self.assertTrue(self._wait_for(pid_file.exists))
            live_pid = int(pid_file.read_text().strip())
            self.assertNotEqual(live_pid, os.getpid())

            second = self._cli(
                CLAUDE_WATCHER_BIN, "start", "--board", str(self.board),
                "--projects", str(self.empty_projects), "--interval", "0.5")
            self.assertIn(
                f"claude-code-watcher already running (pid {live_pid})",
                second.stdout)
            self.assertEqual(int(pid_file.read_text().strip()), live_pid)
        finally:
            stopped = self._cli(
                CLAUDE_WATCHER_BIN, "stop", "--board", str(self.board))
            if live_pid is not None and not self._wait_for(
                    lambda: not self.common.is_adapter_pid(
                        live_pid, "claude_code_watcher"), timeout=10.0):
                with contextlib.suppress(OSError):
                    os.kill(live_pid, signal.SIGKILL)
        self.assertIn("stopped claude-code-watcher", stopped.stdout)
        self.assertFalse(pid_file.exists())

    def test_run_daemon_sigterm_exits_zero_and_removes_pid_file(self):
        import signal

        pid_file = self.state / self.claude.PID_NAME
        lastpoll = self.state / (self.claude.PID_NAME + ".lastpoll")
        proc = self._spawn([
            CLAUDE_WATCHER_BIN, "run", "--board", self.board,
            "--projects", self.empty_projects, "--interval", "0.5",
        ])
        try:
            self.assertTrue(self._wait_for(
                lambda: pid_file.exists()
                and pid_file.read_text().strip() == str(proc.pid)))
            self.assertTrue(self._wait_for(lastpoll.exists))
            os.kill(proc.pid, signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=15), 0)
            self.assertFalse(pid_file.exists())
            self.assertTrue(lastpoll.exists())
            self.assertFalse(
                self.common.is_adapter_pid(proc.pid, "claude_code_watcher"))
        finally:
            self._reap(proc, self.claude.PID_NAME)

    def test_sigkilled_daemon_leaves_stale_pid_then_status_and_stop_clear_it(self):
        import signal

        pid_file = self.state / self.claude.PID_NAME
        lastpoll = self.state / (self.claude.PID_NAME + ".lastpoll")
        proc = self._spawn([
            CLAUDE_WATCHER_BIN, "run", "--board", self.board,
            "--projects", self.empty_projects, "--interval", "0.5",
        ])
        try:
            self.assertTrue(self._wait_for(
                lambda: pid_file.exists()
                and pid_file.read_text().strip() == str(proc.pid)))
            self.assertTrue(self._wait_for(lastpoll.exists))
            os.kill(proc.pid, signal.SIGKILL)
            self.assertEqual(proc.wait(timeout=15), -signal.SIGKILL)
            self.assertTrue(pid_file.exists())
            self.assertEqual(pid_file.read_text().strip(), str(proc.pid))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.status_daemon(
                    self.state, self.claude.PID_NAME, "claude_code_watcher")
            self.assertEqual(out.getvalue().splitlines()[0], "stopped")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.common.stop_daemon(
                    self.state, self.claude.PID_NAME, "claude_code_watcher",
                    "claude-code-watcher")
            self.assertEqual(
                out.getvalue().strip(), "no claude-code-watcher running")
            self.assertFalse(pid_file.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(proc.pid, 0)
        finally:
            self._reap(proc, self.claude.PID_NAME)

    def test_hook_adapter_serve_pid_lifecycle_and_subcommand_matching(self):
        import signal
        import socket

        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        pid_file = self.state / self.hook.PID_NAME
        proc = self._spawn([
            HOOK_ADAPTER_BIN, "serve", "--board", self.board, "--port", str(port),
        ])
        try:
            self.assertTrue(self._wait_for(pid_file.exists))
            self.assertTrue(
                self._wait_for(lambda: self._http_status(port) == 405))
            pid = int(pid_file.read_text().strip())
            self.assertTrue(
                self.common.is_adapter_pid(pid, "hook_adapter", "serve"))
            self.assertFalse(
                self.common.is_adapter_pid(pid, "hook_adapter", "run"))
            os.kill(proc.pid, signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=15), 0)
            self.assertFalse(pid_file.exists())
        finally:
            self._reap(proc, self.hook.PID_NAME)

    def test_transcript_parsers_tolerate_truncated_and_non_utf8_tails(self):
        cases = [
            ("claude_code", self.claude.parse_session_transcript,
             FIXTURES_DIR / "claude_code_transcript.jsonl"),
            ("codex", self.codex.parse_rollout,
             FIXTURES_DIR / "codex_rollout.jsonl"),
            ("antigravity", self.antigravity.parse_transcript,
             FIXTURES_DIR / "antigravity_transcript.jsonl"),
        ]
        junk = (b'{"type":"assistant","message":{"id":"trunc"\n'
                b"\xff\xfe junk\n"
                b'{"step_index":9')
        malformed = b"\xff\xfe\x00 not json at all\n{broken\n"
        scratch = self.ws / "parse_tolerance"
        scratch.mkdir()
        for name, parser, fixture in cases:
            with self.subTest(adapter=name):
                path = scratch / f"{name}.jsonl"
                path.write_bytes(fixture.read_bytes())
                clean = parser(path)
                self.assertIsNotNone(clean)

                path.write_bytes(fixture.read_bytes() + junk)
                tail = parser(path)
                self.assertEqual(
                    {k: v for k, v in tail.items() if k != "updated_ms"},
                    {k: v for k, v in clean.items() if k != "updated_ms"})

                path.write_bytes(malformed)
                broken = parser(path)
                self.assertEqual(broken["activity"], "starting")
                self.assertEqual(
                    broken["records"], {"total": 0, "recognized": 0})
                self.assertEqual(broken["usage"], (0, 0, 0, 0))
                self.assertIsNone(broken["metrics"])

    def test_poll_resume_dedupes_and_shrink_reparses_without_replay(self):
        batch = "20261208-2143"
        sid = "lead_lifecycle"
        sid_env = {"AGENT_MONITOR_SESSION_ID": sid}
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=TEST-IDEA-004", sid_env=sid_env)
        self._run_board("A=r", "--session", "A", sid, sid_env=sid_env)

        projects = self.ws / "claude_projects"
        projects.mkdir()
        transcript = projects / f"{sid}.jsonl"
        finished = json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-08T22:00:01Z",
            "message": {
                "id": "msg_lifecycle",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "done"}],
            },
        }) + "\n"
        transcript.write_text(finished)

        def poll(cache, usage_cache, file_cache):
            return self.claude.poll_once(
                self.board, self.state, projects, cache, usage_cache, file_cache)

        cache, usage_cache, file_cache = {}, {}, {}
        self.assertEqual(poll(cache, usage_cache, file_cache), 1)
        self.assertEqual(
            self._lanes(batch)["A"]["activity"],
            "finished turn (awaiting lead)")
        self.assertEqual(
            self._pulse_texts(batch).count("finished turn (awaiting lead)"), 1)

        self.assertEqual(poll(cache, usage_cache, file_cache), 0)
        self.assertEqual(len(self._pulse_texts(batch)), 1)

        cache, usage_cache, file_cache = {}, {}, {}
        # A restarted adapter re-sends, but the board collapses an identical pulse.
        self.assertEqual(poll(cache, usage_cache, file_cache), 1)
        self.assertEqual(len(self._pulse_texts(batch)), 1)
        self.assertEqual(
            self._lanes(batch)["A"]["activity"],
            "finished turn (awaiting lead)")

        transcript.write_text(finished)
        st = transcript.stat()
        os.utime(transcript, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        # New mtime, same activity, below the 30 s heartbeat: no replay.
        self.assertEqual(poll(cache, usage_cache, file_cache), 0)

        transcript.write_text(json.dumps({
            "type": "user",
            "timestamp": "2026-12-08T22:00:02Z",
            "message": {"content": [{
                "type": "tool_result", "tool_use_id": "gone", "is_error": True,
            }]},
        }) + "\n")
        self.assertEqual(poll(cache, usage_cache, file_cache), 1)
        texts = self._pulse_texts(batch)
        self.assertEqual(self._lanes(batch)["A"]["activity"], "tool error")
        self.assertEqual(texts.count("tool error"), 1)
        self.assertEqual(texts.count("finished turn (awaiting lead)"), 1)

    def test_pulse_payload_stays_secret_free_end_to_end(self):
        batch = "20261208-2143"
        sid = "lead_secret"
        sid_env = {"AGENT_MONITOR_SESSION_ID": sid}
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=TEST-IDEA-004", sid_env=sid_env)
        self._run_board("A=r", "--session", "A", sid, sid_env=sid_env)

        projects = self.ws / "claude_projects"
        projects.mkdir()
        (projects / f"{sid}.jsonl").write_text(json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-08T22:10:00Z",
            "message": {
                "id": "msg_secret",
                "content": [{
                    "type": "tool_use", "id": "tu_secret", "name": "Bash",
                    "input": {
                        "command": "API_KEY=sk-live-DO-NOT-LEAK pytest -q tests/",
                    },
                }],
            },
        }) + "\n")

        self.assertEqual(
            self.claude.poll_once(self.board, self.state, projects, {}, {}, {}),
            1)
        lane = self._lanes(batch)["A"]
        self.assertEqual(lane["activity"], "running tests")
        self.assertLessEqual(len(lane["activity"]), 160)
        self.assertNotIn(
            "sk-live", (self.state / batch / "status.json").read_text())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.common.status_daemon(
                self.state, self.claude.PID_NAME, "claude_code_watcher")
        self.assertNotIn("sk-live", out.getvalue())


class HookWebhookBoundaryTest(_BoardFixtureMixin, unittest.TestCase):
    """Pin hook_adapter's loopback webhook boundary: 64 KiB cap, parse atomicity, bind refusal."""

    def setUp(self):
        self._servers = []
        self._setup_board()
        # Replace the board symlink with a recorder so dispatch argv is observable.
        self.board.unlink()
        self.calls_log = self.ws / "board-calls.log"
        self.board.write_text(
            "import sys, pathlib\n"
            f"with pathlib.Path({str(self.calls_log)!r}).open(\"a\", encoding=\"utf-8\") as fh:\n"
            "    fh.write(\" \".join(sys.argv[1:]) + \"\\n\")\n",
            encoding="utf-8",
        )
        self.mod = _load_module("hook_adapter_webhook_boundary", HOOK_ADAPTER_BIN)

    def tearDown(self):
        for server, thread in reversed(getattr(self, "_servers", [])):
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self._servers = []
        if hasattr(self, "ws"):
            self._teardown_board()

    # --- helpers ---------------------------------------------------------

    def _calls(self):
        if not self.calls_log.exists():
            return []
        return [line for line in self.calls_log.read_text(encoding="utf-8").splitlines() if line]

    def _pulses(self):
        return [c for c in self._calls() if c.split(" ", 1)[0] == "pulse"]

    def _usages(self):
        return [c for c in self._calls() if c.split(" ", 1)[0] == "usage"]

    def _assert_calls(self, n_pulses, n_usages=0):
        self.assertEqual(len(self._pulses()), n_pulses)
        self.assertEqual(len(self._usages()), n_usages)

    def _serve(self, host="127.0.0.1"):
        server = self.mod.make_webhook_server(host, 0, self.board, self.state)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._servers.append((server, thread))
        return server, server.server_address[1]

    def _request_head(self, method="POST", path="/", headers=()):
        lines = [f"{method} {path} HTTP/1.0", "Host: 127.0.0.1"]
        lines.extend(f"{name}: {value}" for name, value in headers)
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    def _post_raw(self, port, head, body=b"", half_close=False):
        """Send `head + body`, then read exactly the Content-Length-framed response body."""
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            sock.sendall(head + body)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            header_block, _, rest = buf.partition(b"\r\n\r\n")
            lines = header_block.decode("iso-8859-1").split("\r\n")
            status = int(lines[0].split()[1])
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            need = int(headers.get("content-length", "0"))
            data = rest
            while len(data) < need:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            return status, headers, data[:need]
        finally:
            sock.close()

    def _post_json(self, port, payload, path="/"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        head = self._request_head(path=path, headers=[("Content-Length", str(len(body)))])
        status, headers, resp = self._post_raw(port, head, body)
        return status, json.loads(resp.decode("utf-8"))

    # --- tests -----------------------------------------------------------

    def test_declared_content_length_boundary_at_64_kib(self):
        _server, port = self._serve()
        base = {"session_id": "s1", "activity": "working", "pad": ""}
        overhead = len(json.dumps(base).encode("utf-8"))
        body = json.dumps(
            {**base, "pad": "x" * (self.mod.MAX_BODY_BYTES - overhead)}
        ).encode("utf-8")
        self.assertEqual(len(body), self.mod.MAX_BODY_BYTES)

        status, _headers, resp = self._post_raw(
            port,
            self._request_head(headers=[("Content-Length", str(self.mod.MAX_BODY_BYTES))]),
            body,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": True, "pulses": 1, "usages": 0})
        self._assert_calls(1)

        # One byte over the cap is rejected from the headers alone (no body sent).
        status, _headers, resp = self._post_raw(
            port,
            self._request_head(headers=[("Content-Length", str(self.mod.MAX_BODY_BYTES + 1))]),
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": False, "error": "payload too large"})
        self._assert_calls(1)

    def test_body_without_content_length_capped_at_64_kib(self):
        _server, port = self._serve()

        status, _headers, resp = self._post_raw(
            port, self._request_head(), b"x" * (self.mod.MAX_BODY_BYTES + 1), half_close=True
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": False, "error": "payload too large"})
        self._assert_calls(0)

        status, _headers, resp = self._post_raw(port, self._request_head(), b"", half_close=True)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": True, "pulses": 0, "usages": 0})
        self._assert_calls(0)

    def test_empty_and_shape_edges(self):
        _server, port = self._serve()

        cases = [
            (b"", [("Content-Length", "0")], 200, {"ok": True, "pulses": 0, "usages": 0}),
            (b"   \n", [("Content-Length", "4")], 200, {"ok": True, "pulses": 0, "usages": 0}),
            (b"[1, 2]", None, 400, {"ok": False, "error": "invalid json payload"}),
            (b"7", None, 400, {"ok": False, "error": "invalid json payload"}),
            (b"{not-json", None, 400, {"ok": False, "error": "invalid json payload"}),
        ]
        for body, cl_headers, want_status, want_payload in cases:
            headers = cl_headers or [("Content-Length", str(len(body)))]
            with self.subTest(body=body):
                status, _headers, resp = self._post_raw(port, self._request_head(headers=headers), body)
                self.assertEqual(status, want_status)
                self.assertEqual(json.loads(resp.decode("utf-8")), want_payload)
        self._assert_calls(0)

    def test_mixed_ndjson_is_atomic_no_partial_dispatch(self):
        _server, port = self._serve()
        good = json.dumps({"session_id": "s1", "activity": "working"})
        for bad_body, label in (
            (good + "\nOOPS\n", "unparseable line"),
            (good + "\n123\n", "non-object line"),
        ):
            with self.subTest(label=label):
                status, payload = self._post_json(port, bad_body.encode("utf-8"))
                self.assertEqual(status, 400)
                self.assertEqual(payload, {"ok": False, "error": "invalid json payload"})
                self._assert_calls(0)

        # Control: two valid lines dispatch both events.
        status, payload = self._post_json(port, f"{good}\n{good}\n".encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "pulses": 2, "usages": 0})
        self._assert_calls(2)

    def test_duplicate_events_dispatch_identically(self):
        """No adapter-level dedupe; identical pulses are idempotent on lane state via cmd_pulse."""
        _server, port = self._serve()
        line = json.dumps({"session_id": "s_dup", "activity": "working"})
        status, payload = self._post_json(port, f"{line}\n{line}\n".encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "pulses": 2, "usages": 0})

        pulses = self._pulses()
        self.assertEqual(len(pulses), 2)
        self.assertEqual(pulses[0], pulses[1])
        self.assertEqual(pulses[0], "pulse --session s_dup working")

    def test_malformed_content_length_and_method_guards(self):
        _server, port = self._serve()

        for raw_len in ("abc", "-1"):
            with self.subTest(content_length=raw_len):
                status, _headers, resp = self._post_raw(
                    port, self._request_head(headers=[("Content-Length", raw_len)])
                )
                self.assertEqual(status, 400)
                self.assertEqual(
                    json.loads(resp.decode("utf-8")),
                    {"ok": False, "error": "invalid content-length"},
                )

        status, _headers, resp = self._post_raw(port, self._request_head(path="/nope"))
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": False, "error": "not found"})

        for method in ("GET", "PUT", "DELETE"):
            with self.subTest(method=method):
                status, _headers, resp = self._post_raw(port, self._request_head(method=method))
                self.assertEqual(status, 405)
                self.assertEqual(
                    json.loads(resp.decode("utf-8")),
                    {"ok": False, "error": "method not allowed"},
                )

        # OPTIONS has no handler method; the base class answers 501.
        status, _headers, _resp = self._post_raw(port, self._request_head(method="OPTIONS"))
        self.assertEqual(status, 501)

        # Query strings are stripped from the dispatch path.
        status, payload = self._post_json(
            port, {"session_id": "s1", "activity": "working"}, path="/hook?batch=B1"
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "pulses": 1, "usages": 0})
        self._assert_calls(1)

    def test_chunked_body_without_content_length(self):
        _server, port = self._serve()
        event = json.dumps({"session_id": "s1", "activity": "working"}).encode("utf-8")
        chunked = f"{len(event):x}\r\n".encode("ascii") + event + b"\r\n0\r\n\r\n"
        status, _headers, resp = self._post_raw(
            port,
            self._request_head(headers=[("Transfer-Encoding", "chunked")]),
            chunked,
            half_close=True,
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(resp.decode("utf-8")), {"ok": False, "error": "invalid json payload"})
        self._assert_calls(0)

    def test_concurrent_posts_are_serialized_safely(self):
        _server, port = self._serve()
        barrier = threading.Barrier(2)
        results = []
        results_lock = threading.Lock()

        def post(session_id):
            barrier.wait(timeout=5)
            status, payload = self._post_json(
                port, {"session_id": session_id, "activity": "working"}
            )
            with results_lock:
                results.append((session_id, status, payload))

        workers = [
            threading.Thread(target=post, args=(sid,), daemon=True)
            for sid in ("s_a", "s_b")
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())

        self.assertEqual(len(results), 2)
        for _sid, status, payload in results:
            self.assertEqual(status, 200)
            self.assertEqual(payload, {"ok": True, "pulses": 1, "usages": 0})
        self._assert_calls(2)
        self.assertIn("pulse --session s_a working", self._pulses())
        self.assertIn("pulse --session s_b working", self._pulses())
        self.assertTrue(self._servers[-1][1].is_alive(), "server thread must stay alive")

    def test_loopback_allowlist_and_bind_refusal_opens_no_socket(self):
        self.assertEqual(self.mod.MAX_BODY_BYTES, 65536)
        self.assertEqual(set(self.mod.LOOPBACK_HOSTS), {"127.0.0.1", "localhost", "::1"})

        made = []
        real_cls = self.mod.ThreadingHTTPServer

        def spy(*args, **kwargs):
            made.append(args)
            return real_cls(*args, **kwargs)

        self.mod.ThreadingHTTPServer = spy
        try:
            for host in ("0.0.0.0", "192.168.1.7", "::", ""):
                with self.subTest(host=host):
                    with self.assertRaises(ValueError):
                        self.mod.make_webhook_server(host, 0, self.board, self.state)
                    self.assertEqual(made, [], "no server may be constructed for refused hosts")
        finally:
            self.mod.ThreadingHTTPServer = real_cls

        for host in ("127.0.0.1", "localhost"):
            with self.subTest(loopback_host=host):
                server, port = self._serve(host)
                self.assertEqual(server.server_address[0], "127.0.0.1")
                self.assertIsInstance(port, int)
                self.assertGreater(port, 0)

        # `::1` passes the allowlist but the IPv4-only ThreadingHTTPServer cannot bind it.
        try:
            stray = self.mod.make_webhook_server("::1", 0, self.board, self.state)
        except OSError:
            stray = None
        if stray is not None:
            stray.server_close()
            self.fail("IPv4-only ThreadingHTTPServer unexpectedly bound ::1")

        pid_path = self.state / ".hook-adapter.pid"
        for host in ("0.0.0.0", "::1"):
            with self.subTest(cli_host=host):
                r = subprocess.run(
                    [sys.executable, str(HOOK_ADAPTER_BIN), "serve",
                     "--board", str(self.board), "--host", host, "--port", "0"],
                    capture_output=True, text=True, timeout=10,
                    env=_clean_board_env(),
                )
                self.assertEqual(r.returncode, 2)
                self.assertTrue(r.stderr.strip())
                self.assertFalse(pid_path.exists())

    def test_valid_events_map_to_pulse_and_usage_calls(self):
        _server, port = self._serve()

        status, payload = self._post_json(port, {"session_id": "s1", "activity": "working"})
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "pulses": 1, "usages": 0})

        status, payload = self._post_json(
            port, {"session_id": "s1", "usage": {"input_tokens": 500, "output_tokens": 60}}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "pulses": 0, "usages": 1})

        self.assertEqual(
            self._calls(),
            [
                "pulse --session s1 working",
                "usage --session s1 --in 500 --out 60 --cache 0 --reasoning 0",
            ],
        )


if __name__ == "__main__":
    unittest.main()
