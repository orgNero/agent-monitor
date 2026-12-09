"""Deterministic malformed/truncated/oversized/deep-nested parser corpus (TEST-IDEA-009).

The board parses local, hand-editable JSON/JSONL. A static byte-string table
drives every untrusted-input boundary — `state` loaders, `sessions.json`,
`batches.json` refreshes, the two CLI commands, and the three transcript parsers
plus the hook payload parser — so corruption must yield a `board:` diagnostic or
a skipped/normalized doc, never a traceback. Stdlib only, no RNG, no sleeps, no
network; POSIX-only per README.md:9. This mirrors the tolerance asserted for
truncated/non-UTF-8 tails in `tests/test_adapters.py`, with a disjoint corpus.
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_monitor import health, state

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"
ADAPTERS_DIR = REPO_DIR / "adapters"
FIXTURES_DIR = REPO_DIR / "tests" / "fixtures" / "adapters"

# name -> bytes; the single source of truth for every boundary below.
CORPUS = {
    "truncated": b'{"batch":"20260101-0001","ts":1,"lanes":[{"id":"A",',
    "malformed": b"\xff\xfe\x00 not json\n{broken\n",
    "empty": b"",
    "scalar": b"42",
    "oversized_string": b'{"junk":"' + b"a" * (4 << 20) + b'"}',
    "oversized_line": b"x" * (1 << 20) + b"\n",
    "deep_list": b"[" * 100_000,
    "deep_object": b'{"a":' * 50_000,
    "shape_doc": b'{"batch":{"x":1},"ts":[],"repo":{"r":1},"lanes":5}',
    "shape_lane": (b'{"batch":"b","ts":"soon","lanes":[{"id":{},"state":{},"session":{},'
                   b'"items":5,"history":"x","at":"later","heartbeat_at":[],"note":{}}]}'),
    "shape_lane_scalars": b'{"batch":"b","lanes":[1,2,{"id":"A","state":"r"}]}',
}
# Parse-level corruption (unreadable/unparsable/non-object) -> the loader skips the doc.
PARSE_LEVEL = (
    "truncated", "malformed", "empty", "scalar", "oversized_line", "deep_list", "deep_object",
)
# Valid JSON with wrong field types -> one sanitizer normalizes it and keeps the batch.
SHAPED = ("oversized_string", "shape_doc", "shape_lane", "shape_lane_scalars")

VALID_NAME = "20260101-0001"
VALID_DOC = {
    "batch": VALID_NAME,
    "kind": "team",
    "title": "fuzz",
    "done": False,
    "ts": 1,
    "repo": "app",
    "base": "main@0",
    "repos": {"app": "main@0"},
    "lanes": [{
        "id": "A", "state": "r", "items": "TEST-IDEA-009", "session": "",
        "note": "", "evidence": "", "at": 1, "history": [{"at": 1, "type": "init", "actor": "lead"}],
    }],
    "usage": {"sid": {"in": 10, "out": 5}},
}

MODULE_BUDGET_S = 5.0
_MODULE_START = None


def setUpModule():
    """Time the module's own tests only (discover imports every module up front)."""
    global _MODULE_START
    _MODULE_START = time.monotonic()


def tearDownModule():
    elapsed = time.monotonic() - (_MODULE_START or time.monotonic())
    if elapsed > MODULE_BUDGET_S:
        raise AssertionError(f"fuzz module took {elapsed:.2f}s (budget {MODULE_BUDGET_S}s)")


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_env():
    """Drop ambient board/session/alert config so subprocesses see only this workspace."""
    drop = {
        "AGENT_MONITOR_DIR", "BOARD_DIR", "BOARD_BATCH", "BOARD_ALERT_WEBHOOK_URL",
        "BOARD_ALERT_DESKTOP", *state.SESSION_ENV_VARS,
    }
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("BOARD_")}
    env["AGENT_MONITOR_DIR"] = ""
    return env


class _StateIsolation(unittest.TestCase):
    """Point every state path global at one throwaway tree (never the repo)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name) / "state"
        self.root.mkdir()
        for name, value in (
            ("ROOT", self.root),
            ("SESS", self.root / "sessions.json"),
            ("INDEX_FILE", self.root / "batches.json"),
            ("LOCK", self.root / ".lock"),
            ("PID_FILE", self.root / "pid"),
        ):
            patcher = mock.patch.object(state, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"BOARD_ALERT_WEBHOOK_URL": "", "BOARD_ALERT_DESKTOP": ""})
        env.start()
        self.addCleanup(env.stop)

    def _seed(self, name, payload):
        d = self.root / name
        d.mkdir()
        (d / "status.json").write_bytes(payload)
        return d

    def _reset(self):
        for child in self.root.iterdir():
            if child.is_dir():
                for sub in child.iterdir():
                    sub.unlink()
                child.rmdir()
            else:
                child.unlink()

    def _seed_corpus(self):
        self._seed(VALID_NAME, json.dumps(VALID_DOC).encode())
        for name, payload in CORPUS.items():
            self._seed(f"case-{name}", payload)

    def test_state_loaders_skip_or_normalize_the_corpus(self):
        self._seed_corpus()
        batches = dict(state.iter_batches())  # never raises
        for name in PARSE_LEVEL:
            self.assertNotIn(f"case-{name}", batches)
        for name in SHAPED:
            self.assertIn(f"case-{name}", batches)
        self.assertIn(VALID_NAME, batches)
        for name in SHAPED:
            doc = batches[f"case-{name}"]
            self.assertIsInstance(doc["lanes"], list)
            self.assertTrue(all(isinstance(lane, dict) for lane in doc["lanes"]))
            self.assertIsInstance(state.is_live_batch(doc), bool)
            self.assertIsInstance(state.batch_item_map(doc), dict)

        payload = state.rebuild_index()
        written = json.loads(state.INDEX_FILE.read_text())
        self.assertEqual(written["batches"], payload["batches"])
        self.assertIn(VALID_NAME, [row["batch"] for row in written["batches"]])
        self.assertEqual(list(self.root.rglob("*.tmp.*")), [])

        self.assertIsInstance(health.collect(), dict)  # sections degrade, never raise
        self.assertEqual(list(self.root.rglob("*.tmp.*")), [])

    def test_load_dies_with_board_diagnostic_on_corrupt_docs(self):
        for name, payload in CORPUS.items():
            with self.subTest(case=name):
                self._reset()
                self._seed(f"case-{name}", payload)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    if name in SHAPED:
                        _path, doc = state.load(f"case-{name}")
                        self.assertIsInstance(doc["lanes"], list)
                    else:
                        with self.assertRaises(SystemExit) as caught:
                            state.load(f"case-{name}")
                        self.assertEqual(caught.exception.code, 2)
                if name not in SHAPED:
                    text = stderr.getvalue()
                    self.assertTrue(text.startswith("board: "), text)
                    self.assertNotIn("Traceback", text)

    def test_bindings_degrades_to_a_mapping(self):
        for name, payload in (
            ("list", b"[]"),
            ("truncated", b"{"),
            ("deep", CORPUS["deep_list"]),
            ("mixed", b'{"sid": ["x"], "ok": "b1"}'),
        ):
            with self.subTest(case=name):
                state.SESS.write_bytes(payload)
                doc = state.bindings()
                self.assertIsInstance(doc, dict)
                self.assertIsNone(doc.get("sid"))
                if name == "mixed":
                    self.assertEqual(doc, {"ok": "b1"})  # list dropped, string pair kept
                    state.rebuild_index()  # never raises on a corrupt value

    def test_refresh_index_if_stale_rewrites_a_corrupt_index(self):
        for name in ("deep_list", "malformed"):
            with self.subTest(case=name):
                self._reset()
                live = {**VALID_DOC, "ts": int(time.time() * 1000)}
                self._seed(VALID_NAME, json.dumps(live).encode())
                state.INDEX_FILE.write_bytes(CORPUS[name])
                payload = state.refresh_index_if_stale(max_age_ms=0)  # never raises
                self.assertIsNotNone(payload)
                written = json.loads(state.INDEX_FILE.read_text())
                self.assertIn(VALID_NAME, [row["batch"] for row in written["batches"]])

    def test_cli_index_and_check_tolerate_a_corrupt_workspace(self):
        self._seed_corpus()
        env = _clean_env()
        env["AGENT_MONITOR_DIR"] = str(self.root)
        indexed = subprocess.run(
            [sys.executable, str(BOARD_BIN), "index"],
            capture_output=True, text=True, env=env, cwd=REPO_DIR,
        )
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        self.assertNotIn("Traceback", indexed.stderr)
        checked = subprocess.run(
            [sys.executable, str(BOARD_BIN), "check"],
            capture_output=True, text=True, env=env, cwd=REPO_DIR,
        )
        self.assertIn(checked.returncode, (0, 1), checked.stderr)
        self.assertNotIn("Traceback", checked.stderr)


class _AdapterCorpus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = _load_module("fuzz_adapter_common", ADAPTERS_DIR / "_common.py")
        cls.claude = _load_module("fuzz_claude_watcher", ADAPTERS_DIR / "claude_code_watcher.py")
        cls.codex = _load_module("fuzz_codex_watcher", ADAPTERS_DIR / "codex_watcher.py")
        cls.antigravity = _load_module("fuzz_antigravity_watcher", ADAPTERS_DIR / "antigravity_watcher.py")
        cls.hook = _load_module("fuzz_hook_adapter", ADAPTERS_DIR / "hook_adapter.py")
        cls.parsers = (
            ("claude_code", cls.claude.parse_session_transcript, FIXTURES_DIR / "claude_code_transcript.jsonl"),
            ("codex", cls.codex.parse_rollout, FIXTURES_DIR / "codex_rollout.jsonl"),
            ("antigravity", cls.antigravity.parse_transcript, FIXTURES_DIR / "antigravity_transcript.jsonl"),
        )

    def test_transcript_parsers_skip_hostile_tails(self):
        tails = [(name, CORPUS[name]) for name in (
            "truncated", "malformed", "empty", "deep_list", "deep_object", "oversized_line",
        )]
        with tempfile.TemporaryDirectory() as td:
            scratch = pathlib.Path(td)
            for adapter, parser, fixture in self.parsers:
                clean_path = scratch / f"{adapter}-clean.jsonl"
                clean_path.write_bytes(fixture.read_bytes())
                clean = parser(clean_path)
                self.assertIsNotNone(clean)
                for tail_name, tail in tails:
                    with self.subTest(adapter=adapter, tail=tail_name):
                        path = scratch / f"{adapter}-{tail_name}.jsonl"
                        path.write_bytes(fixture.read_bytes() + tail)
                        snap = parser(path)
                        self.assertIsNotNone(snap)
                        self.assertEqual(
                            {k: v for k, v in snap.items() if k != "updated_ms"},
                            {k: v for k, v in clean.items() if k != "updated_ms"},
                        )

    def test_transcript_parsers_accept_one_large_valid_line(self):
        junk = b'{"junk":"' + b"a" * (4 << 20) + b'"}\n'
        with tempfile.TemporaryDirectory() as td:
            scratch = pathlib.Path(td)
            for adapter, parser, fixture in self.parsers:
                with self.subTest(adapter=adapter):
                    path = scratch / f"{adapter}.jsonl"
                    path.write_bytes(fixture.read_bytes())
                    base = parser(path)
                    path.write_bytes(fixture.read_bytes() + junk)
                    start = time.monotonic()
                    snap = parser(path)
                    elapsed = time.monotonic() - start
                    self.assertLess(elapsed, 2.0)
                    self.assertEqual(snap["activity"], base["activity"])
                    self.assertEqual(snap["records"]["total"], base["records"]["total"] + 1)

    def test_codex_session_meta_scan_skips_deep_nesting(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "rollout.jsonl"
            path.write_bytes(CORPUS["deep_list"] + b"\n"
                             + b'{"type":"session_meta","payload":{"id":"s1"}}\n')
            self.assertTrue(self.codex._session_meta_matches(path, "s1"))

    def test_hook_payload_parser_reports_deep_nesting_as_value_error(self):
        for name in ("deep_list", "deep_object"):
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as caught:
                    self.hook.parse_payload_text(CORPUS[name].decode("utf-8", "replace"))
                self.assertTrue(str(caught.exception).strip())

    def test_hook_payload_parser_accepts_a_large_object(self):
        events = self.hook.parse_payload_text(json.dumps({"junk": "a" * (4 << 20)}))
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], dict)

    def test_classify_tool_survives_deep_nesting(self):
        self.assertIsInstance(self.common.classify_tool("Bash", '{"a":' * 50_000), str)


if __name__ == "__main__":
    unittest.main()
