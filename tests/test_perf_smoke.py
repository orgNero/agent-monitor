"""Wall-clock smoke for 1,000-batch workspaces (TEST-IDEA-009).

Builds `BATCH_COUNT` small batch dirs once per class, then times index rebuild,
`health.collect()`, and the `board index` CLI against them. The budgets are ~10x
measured local runtime: they catch order-of-magnitude regressions (an accidental
O(n^2) scan or per-batch subprocess), not microseconds, so shared CI cannot flake
on them. No sleeps, no network, stdlib only; POSIX-only per README.md:9.
"""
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

BATCH_COUNT = 1_000
# Budgets: ~10x local runtime; they exist to catch order-of-magnitude regressions,
# not microsecond drift on shared CI.
REBUILD_BUDGET_S = 10.0
HEALTH_BUDGET_S = 10.0
CLI_INDEX_BUDGET_S = 15.0  # includes interpreter start

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"


def _batch_doc(index, now_ms):
    """One small, realistic, finished batch: two lanes, items, one usage record."""
    batch = f"20260101-{index:04d}"
    return {
        "batch": batch,
        "kind": "team",
        "title": f"batch {index}",
        "done": True,
        "ts": now_ms,
        "repo": "app",
        "base": "main@0",
        "repos": {"app": "main@0"},
        "lanes": [
            {
                "id": "A", "repo": "app", "items": f"PERF-{index}", "state": "r",
                "session": "s1", "note": "", "evidence": "abc1234", "at": now_ms,
                "history": [{"at": now_ms, "type": "init", "actor": "lead"}],
            },
            {
                "id": "B", "repo": "app", "items": f"PERF-{index},X", "state": "q",
                "session": "s2", "note": "", "evidence": "", "at": now_ms, "history": [],
            },
        ],
        "usage": {"s1": {"in": 100, "out": 50}, "s2": {"in": 20, "out": 10}},
    }


def _clean_env(root):
    drop = {"AGENT_MONITOR_DIR", "BOARD_DIR", "BOARD_BATCH", "BOARD_ALERT_WEBHOOK_URL", "BOARD_ALERT_DESKTOP"}
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("BOARD_")}
    env["AGENT_MONITOR_DIR"] = str(root)
    return env


class PerfSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._td.cleanup)
        cls.root = pathlib.Path(cls._td.name) / "state"
        cls.root.mkdir()
        now_ms = int(time.time() * 1000)
        for index in range(BATCH_COUNT):
            doc = _batch_doc(index, now_ms)
            batch_dir = cls.root / doc["batch"]
            batch_dir.mkdir()
            (batch_dir / "status.json").write_text(json.dumps(doc))

    def setUp(self):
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

    def test_rebuild_index_scales(self):
        start = time.monotonic()
        payload = state.rebuild_index()
        elapsed = time.monotonic() - start
        self.assertEqual(len(payload["batches"]), BATCH_COUNT)
        self.assertLess(elapsed, REBUILD_BUDGET_S)
        written = json.loads(state.INDEX_FILE.read_text())
        self.assertEqual(len(written["batches"]), BATCH_COUNT)
        self.assertEqual(list(self.root.rglob("*.tmp.*")), [])

    def test_health_collect_scales(self):
        start = time.monotonic()
        payload = health.collect()
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, HEALTH_BUDGET_S)
        self.assertEqual(payload["collector"]["live_batches"], 0)
        self.assertGreaterEqual(payload["state"]["files"], BATCH_COUNT)

    def test_board_index_cli_scales(self):
        start = time.monotonic()
        proc = subprocess.run(
            [sys.executable, str(BOARD_BIN), "index"],
            capture_output=True, text=True, env=_clean_env(self.root), cwd=REPO_DIR,
        )
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed, CLI_INDEX_BUDGET_S)
        written = json.loads((self.root / "batches.json").read_text())
        self.assertEqual(len(written["batches"]), BATCH_COUNT)


if __name__ == "__main__":
    unittest.main()
