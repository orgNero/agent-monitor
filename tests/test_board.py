import ast
import gzip
import io
import json
import os
import pathlib
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"


class AgentMonitorTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.wt = self.ws / ".worktrees"
        self.wt.mkdir()
        self.briefs = self.ws / "prompts"
        self.briefs.mkdir()
        (self.briefs / "BUG-101.md").write_text("# BUG-101 brief\n")

        # Symlink board + UI assets just like a real workspace
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)
        (self.state / "index.html").symlink_to(REPO_DIR / "index.html")
        (self.state / "brief.html").symlink_to(REPO_DIR / "brief.html")

    def tearDown(self):
        # Ensure any test server started in this temp state dir is stopped
        self.run_board("stop", expect=0)
        self._td.cleanup()

    def run_board(self, *args, sid=None, expect=0, extra_env=None, board_path=None):
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_MONITOR_SESSION_ID", "OPENCODE_SESSION_ID",
                         "CLAUDE_SESSION_ID", "CODEX_SESSION_ID",
                         "ANTIGRAVITY_CONVERSATION_ID", "BOARD_BATCH",
                         "AGENT_MONITOR_DIR", "BOARD_DIR", "AGENT_MONITOR_BRIEFS",
                         "BOARD_BRIEFS", "AGENT_MONITOR_WORKTREES", "BOARD_WORKTREES",
                         "AGENT_MONITOR_ITEM_REGEX", "AGENT_MONITOR_WATCHER",
                         "AGENT_MONITOR_NO_WATCHER")
        }
        env["AGENT_MONITOR_BRIEFS"] = str(self.briefs)
        env["AGENT_MONITOR_NO_WATCHER"] = "1"
        if sid is not None:
            env["AGENT_MONITOR_SESSION_ID"] = sid
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, str(board_path or self.board), *args]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if expect is not None:
            self.assertEqual(
                r.returncode, expect,
                f"args={args} sid={sid} rc={r.returncode} (want {expect})\nout={r.stdout}\nerr={r.stderr}",
            )
        return r

    def test_team_history_and_states(self):
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102,103",
            sid="ses_lead_1",
        )
        self.run_board(
            "A=b:th-101", "--brief", "A", "prompts/BUG-101.md",
            "--session", "A", "ses_brief_a", sid="ses_lead_1",
        )
        self.run_board("A=w:brief-ready", sid="ses_lead_1")
        self.run_board(
            "A=r:th-101", "--worktree", "A", str(self.wt),
            "--session", "A", "ses_impl_a", sid="ses_lead_1",
        )
        self.run_board("--decision", "use strict mode", "--lane", "A", sid="ses_lead_1")
        self.run_board("A=d:9f8e7d6", sid="ses_lead_1")
        self.run_board("A=e", sid="ses_lead_1")
        # Duplicate no-op should not append another history event
        self.run_board("A=e", sid="ses_lead_1")

        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        self.assertEqual(doc["kind"], "team")
        hist = doc["lanes"][0]["history"]
        self.assertEqual(len(hist), 7)
        self.assertEqual(hist[0]["kind"], "init")
        self.assertEqual((hist[1]["from"], hist[1]["state"]), ("q", "b"))
        self.assertEqual(hist[1]["changes"]["session"], "ses_brief_a")
        self.assertEqual((hist[2]["from"], hist[2]["state"]), ("b", "w"))
        self.assertEqual((hist[3]["from"], hist[3]["state"]), ("w", "r"))
        self.assertEqual(hist[3]["changes"]["session"], "ses_impl_a")
        self.assertEqual(hist[4]["kind"], "decision")
        self.assertEqual((hist[5]["from"], hist[5]["state"]), ("r", "d"))
        self.assertEqual((hist[6]["from"], hist[6]["state"]), ("d", "e"))

    def test_ship_and_loose_agent_lifecycle_and_overlap_guardrails(self):
        # 1. Start a /team batch owning BUG-101..103
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102,103",
            sid="ses_team",
        )

        # 2. /ship trying to claim BUG-103 -> hard-blocked!
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--base", "main@aaa111", "--items", "BUG-103",
            sid="ses_ship", expect=2,
        )
        self.assertIn("item overlap with active run", r.stderr)

        # 3. /ship claiming disjoint BUG-200 in same repo -> succeeds with repo warning
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--base", "main@aaa111", "--items", "BUG-200", "--id", "ship-20261203-1005",
            sid="ses_ship", expect=0,
        )
        self.assertIn("also target repo(s)", r.stderr)
        self.run_board("A=r", "--session", "A", "ses_impl_ship", sid="ses_ship")
        self.run_board("A=d:deadbeef", sid="ses_ship")
        self.run_board("--add", "AUD", "diff review", "AUD=d", "--done", sid="ses_ship")

        # 4. Loose agent lifecycle
        r = self.run_board(
            "agent", "start", "--repo", "demo-repo", "--base", "main@aaa111",
            "--task", "debug flaky fixture", "--items", "BUG-300", "--id", "agent-20261203-1006",
            sid="ses_loose", expect=0,
        )
        self.assertIn("agent-20261203-1006", r.stdout)

        # Team cannot --add BUG-300 while loose agent owns it!
        r = self.run_board("--add", "C", "BUG-300", sid="ses_team", expect=2)
        self.assertIn("BUG-300@A", r.stderr)

        # Cross-session mutation block: loose agent cannot mutate team batch
        r = self.run_board("--batch", "20261203-1000", "A=x", sid="ses_loose", expect=2)
        self.assertIn("refusing to mutate", r.stderr)

        # Unbound shell fails closed when >1 active run exists
        r = self.run_board("A=r", sid=None, expect=2)
        self.assertIn("multiple active batches", r.stderr)

        # Loose agent updates and finishes, releasing BUG-300
        self.run_board("agent", "update", "--note", "found root cause", sid="ses_loose")
        self.run_board("agent", "done", "--evidence", "cafebabe", "--note", "fixed", sid="ses_loose")

        # Check batches.json reflects all 3 kinds cleanly
        idx = json.loads((self.state / "batches.json").read_text())
        by_id = {b["batch"]: b for b in idx["batches"]}
        self.assertEqual(by_id["20261203-1000"]["kind"], "team")
        self.assertEqual(by_id["ship-20261203-1005"]["kind"], "ship")
        self.assertTrue(by_id["ship-20261203-1005"]["done"])
        self.assertEqual(by_id["agent-20261203-1006"]["kind"], "agent")
        self.assertTrue(by_id["agent-20261203-1006"]["done"])
        self.assertEqual(by_id["agent-20261203-1006"]["evidence"], "cafebabe")
        # Thresholds are emitted for UI/watcher consumption (single source of truth)
        self.assertEqual(
            idx["thresholds"],
            {"stale_ms": 43200000, "heartbeat_warn_ms": 300000, "stuck_ms": 900000},
        )

        # Now BUG-300 is released and board check passes
        r = self.run_board("check", "--items", "BUG-300", expect=0)
        self.assertIn("CHECK: OK", r.stdout)

    def test_agent_lane_targeting(self):
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_lead",
        )

        # 1. Non-A lane targeting: update lane B only, lane A untouched
        r = self.run_board(
            "agent", "update", "--batch", "20261203-1000", "--lane", "B",
            "--note", "working lane B", sid="ses_lead",
        )
        self.assertIn("B=q", r.stdout)
        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        self.assertEqual(lanes["B"]["note"], "working lane B")
        self.assertEqual(lanes["A"]["note"], "")
        self.assertEqual(len(lanes["A"]["history"]), 1)

        # 2. Unknown lane dies with the known-lane list
        r = self.run_board(
            "agent", "update", "--batch", "20261203-1000", "--lane", "Z",
            sid="ses_lead", expect=2,
        )
        self.assertIn("unknown lane", r.stderr)
        self.assertIn("A, B", r.stderr)

        # 3. Default backward compat: no --lane still targets lane A
        r = self.run_board(
            "agent", "update", "--batch", "20261203-1000",
            "--note", "default lane", sid="ses_lead",
        )
        self.assertIn("A=q", r.stdout)
        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        self.assertEqual(lanes["A"]["note"], "default lane")

        # 4. Lane-level session guard: lane B owned by ses_other rejects ses_mine
        self.run_board("--session", "B", "ses_other", sid="ses_lead")
        r = self.run_board(
            "agent", "update", "--batch", "20261203-1000", "--lane", "B",
            "--note", "hijack attempt", sid="ses_mine", expect=2,
        )
        self.assertIn("does not own lane", r.stderr)

        # 5. agent start rejects --lane (strict flag parsing, out of scope)
        r = self.run_board(
            "agent", "start", "--lane", "B", "--repo", "demo-repo",
            sid="ses_mine", expect=2,
        )
        self.assertIn("unknown agent start flag", r.stderr)

    def test_retry_failed_lane_resets_to_queued_and_clears_ownership(self):
        self.run_board(
            "init", "--batch", "20261203-1000", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-1; B=BUG-2",
            sid="ses_lead",
        )
        # Lane A: implement with a bound session + worktree, pulse, then fail
        self.run_board(
            "A=r", "--session", "A", "ses_impl", "--worktree", "A", str(self.wt),
            sid="ses_lead",
        )
        self.run_board("pulse", "failing", sid="ses_impl")
        # Raw x update leaves stale session/evidence behind (the bug retry fixes)
        self.run_board("A=x:cafe123", sid="ses_lead")
        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        wt_before = lanes["A"]["worktree"]

        # Ownership: a different session cannot retry a lane owned by ses_impl
        r = self.run_board(
            "retry", "A", "--batch", "20261203-1000", sid="ses_other", expect=2,
        )
        self.assertIn("does not own lane", r.stderr)

        # Fail-closed control: unknown flags die
        r = self.run_board(
            "retry", "A", "--batch", "20261203-1000", "--keep-sesion",
            sid="ses_impl", expect=2,
        )
        self.assertIn("unknown retry flag", r.stderr)

        # Happy path: retry resets x -> q and clears stale evidence/session/heartbeat
        r = self.run_board(
            "retry", "A", "--batch", "20261203-1000", "--note", "resolved",
            sid="ses_impl",
        )
        self.assertIn("A=q (retried)", r.stdout)
        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        a = lanes["A"]
        self.assertEqual(a["state"], "q")
        for key in ("session", "heartbeat_at", "activity", "evidence"):
            self.assertNotIn(key, a)
        self.assertEqual(a["items"], "BUG-1")
        self.assertEqual(a["worktree"], wt_before)
        self.assertEqual(a.get("note", ""), "")  # --note goes on the event only
        kinds = [ev.get("kind") for ev in a["history"]]
        self.assertEqual(kinds[0], "init")
        self.assertEqual(len(kinds), 5)  # init, r, pulse, x, retry — append-only
        retry_ev = a["history"][-1]
        self.assertEqual(
            (retry_ev["kind"], retry_ev["state"], retry_ev["from"]),
            ("retry", "q", "x"),
        )
        self.assertEqual(retry_ev["note"], "resolved")
        self.assertEqual(retry_ev["session"], "ses_impl")

        # Non-failed lane dies naming its current state
        r = self.run_board("retry", "B", sid="ses_lead", expect=2)
        self.assertIn("state 'q'", r.stderr)

        # --keep-session: a failed lane keeps its session binding
        self.run_board("B=r", "--session", "B", "ses_impl2", sid="ses_lead")
        self.run_board("B=x", sid="ses_lead")
        self.run_board(
            "retry", "B", "--batch", "20261203-1000", "--keep-session",
            sid="ses_impl2",
        )
        doc = json.loads((self.state / "20261203-1000" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        b = lanes["B"]
        self.assertEqual(b["state"], "q")
        self.assertEqual(b["session"], "ses_impl2")

    def test_http_serving_with_symlinked_assets_and_dotfile_blocking(self):
        # Start isolated server on this temp state dir
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--task", "smoke test",
            "--id", "agent-smoke", sid="ses_smoke",
        )
        r = self.run_board("monitor", sid="ses_smoke")
        url = r.stdout.strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))

        # Root serves slim index.html (200) referencing extracted static assets
        with urllib.request.urlopen(url) as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("/ui/board.css", body)
            self.assertIn("/ui/board_ui.js", body)

        # batches.json is served (200)
        with urllib.request.urlopen(url + "batches.json") as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["batches"][0]["batch"], "agent-smoke")

        # brief.html is served (200) referencing extracted static assets
        with urllib.request.urlopen(url + "brief.html") as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("/ui/brief.css", body)
            self.assertIn("/ui/brief_ui.js", body)

        # All 7 /ui/* assets are served with explicit CSS/JS Content-Type
        expected_ui = {
            "ui/board.css": "text/css",
            "ui/board_feed.js": "text/javascript",
            "ui/board_help.js": "text/javascript",
            "ui/board_logic.js": "text/javascript",
            "ui/board_ui.js": "text/javascript",
            "ui/brief.css": "text/css",
            "ui/brief_ui.js": "text/javascript",
        }
        for rel, mime in expected_ui.items():
            with urllib.request.urlopen(url + rel) as resp:
                self.assertEqual(resp.status, 200, f"{rel} should return 200")
                self.assertIn(mime, resp.headers.get("Content-Type", ""), f"{rel} MIME mismatch")
                content = resp.read().decode("utf-8")
                if rel == "ui/board_ui.js":
                    self.assertIn("Workspace monitor", content)
                    self.assertIn("./board_help.js", content)
                    self.assertIn("./board_feed.js", content)

        # Unlisted /ui/ paths and non-allowlisted repo files return 404 (never expose CODE_DIR)
        for missing in ("ui/", "ui/nonexistent.js", "assets/image.png"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + missing)
            try:
                self.assertEqual(ctx.exception.code, 404, f"{missing} should return 404")
            finally:
                ctx.exception.close()

        # sessions.json, board, dotfiles, and traversal paths return 403
        for blocked in ("sessions.json", "board", ".lock", ".git/HEAD", "ui/../sessions.json", "ui/.env"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + blocked)
            try:
                self.assertEqual(ctx.exception.code, 403, f"{blocked} should return 403")
            finally:
                ctx.exception.close()

        # Out-of-tree symlink placed at state/ui/evil.js returns 403
        outside_td = tempfile.TemporaryDirectory()
        self.addCleanup(outside_td.cleanup)
        outside_file = pathlib.Path(outside_td.name) / "secret.js"
        outside_file.write_text("console.log('leak');\n", encoding="utf-8")
        (self.state / "ui").mkdir(exist_ok=True)
        (self.state / "ui" / "evil.js").symlink_to(outside_file)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(url + "ui/evil.js")
        try:
            self.assertEqual(ctx.exception.code, 403, "out-of-tree symlink state/ui/evil.js should return 403")
        finally:
            ctx.exception.close()

    def test_health_cli_stopped_server_and_broken_links(self):
        (self.state / "briefs").symlink_to(self.ws / "missing-briefs-target")
        r = self.run_board("health", "--json")
        payload = json.loads(r.stdout)
        self.assertFalse(payload["server"]["alive"])
        self.assertIsNone(payload["server"]["pid"])
        self.assertTrue(payload["links"]["briefs"]["broken"])
        self.assertFalse(payload["lock"]["contended"])
        self.assertEqual(len(payload["watchers"]), 5)
        # Payload is path-free: no absolute out-of-tree path strings leak out
        self.assertNotIn(str(self.ws), r.stdout)
        self.assertNotIn(str(self.briefs), r.stdout)
        r2 = self.run_board("health", "--bogus", expect=2)
        self.assertIn("unknown health flag", r2.stderr)

    def test_serve_no_watcher_keeps_single_url_line(self):
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--task", "no watcher",
            "--id", "agent-nowatcher", sid="ses_nowatcher",
        )
        for command in ("serve", "monitor"):
            r = self.run_board(
                command, "--no-watcher",
                extra_env={"AGENT_MONITOR_NO_WATCHER": ""}, sid="ses_nowatcher",
            )
            lines = r.stdout.splitlines()
            self.assertEqual(len(lines), 1, f"{command} stdout={r.stdout!r}")
            self.assertTrue(lines[0].startswith("http://127.0.0.1:"))
            self.assertFalse((self.state / ".opencode-watcher.pid").exists())

    def test_init_links_board_for_later_watcher_start(self):
        self.board.unlink()
        r = self.run_board(
            "init", "--batch", "20261208-1800", "--repo", "app",
            "--lanes", "A=BUG-101", sid="ses_init_link", board_path=BOARD_BIN,
            extra_env={"AGENT_MONITOR_DIR": str(self.state)},
        )
        self.assertIn("board 20261208-1800: 1 lanes (team)", r.stdout)
        self.assertTrue(self.board.is_symlink())
        self.assertEqual(self.board.resolve(), BOARD_BIN.resolve())

    def test_health_endpoint_served(self):
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--task", "health smoke",
            "--id", "agent-health", sid="ses_health",
        )
        r = self.run_board("monitor", sid="ses_health")
        url = r.stdout.strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        with urllib.request.urlopen(url + "health.json?t=1") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers.get("Content-Type", ""))
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["server"]["alive"])
        self.assertEqual(data["server"]["port"], int((self.state / "port").read_text().strip()))
        self.assertTrue(data["server"]["listening"])
        # Blocked paths keep returning 403 (endpoint must not widen access)
        for blocked in ("sessions.json", "board"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + blocked)
            try:
                self.assertEqual(ctx.exception.code, 403, f"{blocked} should return 403")
            finally:
                ctx.exception.close()

    def test_health_lock_contention_reported(self):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,sys,time; fh=open(sys.argv[1],'a+'); "
             "fcntl.flock(fh, fcntl.LOCK_EX); time.sleep(30)",
             str(self.state / ".lock")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(lambda: (holder.terminate(), holder.wait()))
        contended = False
        for _ in range(100):
            r = self.run_board("health", "--json")
            if json.loads(r.stdout)["lock"]["contended"]:
                contended = True
                break
            time.sleep(0.05)
        self.assertTrue(contended, "health should report lock.contended while flock is held")

    def _start_fake_watcher(self, last_poll_ms=None):
        """Spawn a process whose cmdline matches the opencode watcher markers."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", "opencode_watcher", "run"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (proc.terminate(), proc.wait()))
        (self.state / ".opencode-watcher.pid").write_text(f"{proc.pid}\n")
        poll = int(time.time() * 1000) if last_poll_ms is None else last_poll_ms
        (self.state / ".opencode-watcher.pid.lastpoll").write_text(str(poll))
        return proc

    def test_health_collector_off_with_unbound_lane(self):
        self.run_board(
            "init", "--batch", "20261208-1200", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_lead",
        )
        self.run_board("A=r", sid="ses_lead")  # running lane with no --session
        r = self.run_board("health", "--json")
        payload = json.loads(r.stdout)
        col = payload["collector"]
        self.assertEqual(col["state"], "off")
        self.assertEqual(col["running"], [])
        self.assertIsNone(col["last_poll_ms"])
        self.assertEqual(col["live_batches"], 1)
        self.assertEqual(col["live_lanes"], 2)
        self.assertEqual(col["unbound_count"], 1)
        self.assertEqual(col["unbound"], [{"batch": "20261208-1200", "lane": "A"}])
        self.assertIn("opencode_watcher.py start", col["fix"])
        self.assertEqual(len(payload["watchers"]), 5)
        # Payload stays path-free even with the new section
        self.assertNotIn(str(self.ws), r.stdout)

        human = self.run_board("health").stdout
        self.assertIn("collector: OFF", human)
        self.assertIn("ACTION:", human)
        self.assertIn("unbound lane(s): 20261208-1200/A", human)
        self.assertIn("opencode_watcher.py start", human)

        # Binding the lane clears the unbound report
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        col = json.loads(self.run_board("health", "--json").stdout)["collector"]
        self.assertEqual(col["unbound"], [])
        self.assertEqual(col["unbound_count"], 0)

    def test_health_collector_on_then_stale(self):
        self.run_board(
            "init", "--batch", "20261208-1200", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self._start_fake_watcher()
        col = {}
        for _ in range(50):
            col = json.loads(self.run_board("health", "--json").stdout)["collector"]
            if col["state"] == "on":
                break
            time.sleep(0.05)
        self.assertEqual(col["state"], "on")
        self.assertEqual(col["running"], ["opencode-watcher"])
        self.assertIsNotNone(col["last_poll_ms"])
        self.assertEqual(col["unbound_count"], 0)
        self.assertEqual(col["fix"], "")
        self.assertIn("collector: ON", self.run_board("health").stdout)

        # A healthy watcher suppresses the serve warning
        r = self.run_board("monitor", sid="ses_lead")
        self.assertNotIn("no harness watcher", r.stderr)

        # A wedged watcher (poll older than the staleness budget) flips to stale
        (self.state / ".opencode-watcher.pid.lastpoll").write_text(
            str(int(time.time() * 1000) - 120_000)
        )
        col = json.loads(self.run_board("health", "--json").stdout)["collector"]
        self.assertEqual(col["state"], "stale")
        self.assertIn("stop --board", col["fix"])
        self.assertIn("start --board", col["fix"])

    def test_health_collector_idle_without_live_batch(self):
        col = json.loads(self.run_board("health", "--json").stdout)["collector"]
        self.assertEqual(col["state"], "idle")
        self.assertEqual(col["live_batches"], 0)
        self.assertEqual(col["unbound"], [])
        self.assertEqual(col["fix"], "")
        self.assertIn("collector: IDLE", self.run_board("health").stdout)

    def test_serve_warns_when_no_collector(self):
        self.run_board(
            "init", "--batch", "20261208-1200", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101", sid="ses_lead",
        )
        r = self.run_board("serve", sid="ses_lead")
        self.assertTrue(r.stdout.startswith("http://127.0.0.1:"))
        self.assertIn("no harness watcher", r.stderr)
        self.assertIn("opencode_watcher.py start", r.stderr)

    def test_stale_open_batch_warns_instead_of_blocking(self):
        stale_p = self.state / "20261201-1210" / "status.json"
        stale_p.parent.mkdir()
        stale_p.write_text(json.dumps({
            "batch": "20261201-1210", "repo": "demo-repo", "base": "main@000",
            "done": False, "ts": int(time.time() * 1000) - 24 * 3600 * 1000,
            "updated": "12:10", "lanes": [{"id": "A", "items": "TD-007", "state": "b"}],
        }))
        r = self.run_board(
            "register", "--kind", "ship", "--repo", "demo-repo",
            "--items", "TD-007", "--id", "ship-stale-ok", sid="ses_s", expect=0,
        )
        self.assertIn("stale open run", r.stderr)

    def _gc_fixture(self):
        """Mixed batches: done-old, stale-open, live, done-old-but-session-owned."""
        old_ms = int(time.time() * 1000) - 10 * 24 * 3600 * 1000
        now_ms = int(time.time() * 1000)

        def batch(name, done, ts, **extra):
            doc = {
                "batch": name, "repo": "demo-repo", "base": "main@000",
                "done": done, "ts": ts, "updated": "12:00",
                "lanes": [{"id": "A", "items": "TD-001", "state": "v"}],
            }
            doc.update(extra)
            (self.state / name).mkdir()
            (self.state / name / "status.json").write_text(json.dumps(doc))

        batch("20261201-1200", True, old_ms, decision="shipped lane A", evidence="deadbeef")
        batch("20261201-1210", False, old_ms)
        batch("20261205-0900", False, now_ms)
        batch("20261128-0800", True, old_ms)
        (self.state / "sessions.json").write_text(json.dumps({"ses_owner": "20261128-0800"}))
        (self.state / ".lock").touch()

    def _gc_snapshot(self):
        snap = {}
        for p in sorted(self.state.rglob("*")):
            rel = str(p.relative_to(self.state))
            if p.is_symlink():
                snap[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                snap[rel] = ("dir",)
            else:
                snap[rel] = ("file", p.read_bytes())
        return snap

    def test_gc_dry_run_writes_nothing(self):
        self._gc_fixture()
        before = self._gc_snapshot()
        r = self.run_board("gc", "--dry-run", "--older-than", "7", expect=0)
        self.assertIn("would archive 20261201-1200 (done,", r.stdout)
        self.assertNotIn("20261128-0800", r.stdout)  # session-owned: never archived
        self.assertIn("1 batch(es) would be archived; nothing written", r.stdout)
        self.assertEqual(self._gc_snapshot(), before)

    def test_gc_archives_done_old_batches_only(self):
        self._gc_fixture()
        doc_old = json.loads((self.state / "20261201-1200" / "status.json").read_text())
        # Case A: current names the archived batch -> cleared
        (self.state / "current").write_text("20261201-1200")
        r = self.run_board("gc", "--older-than", "7", expect=0)
        self.assertIn("archived 1 batch(es)", r.stdout)
        self.assertFalse((self.state / "20261201-1200").exists())
        gz = self.state / "archive" / "20261201-1200.json.gz"
        self.assertTrue(gz.is_file())
        with gzip.open(gz, "rb") as fh:
            archived = json.loads(fh.read().decode("utf-8"))
        self.assertEqual(archived, doc_old)
        self.assertEqual(archived["decision"], "shipped lane A")
        self.assertEqual(archived["evidence"], "deadbeef")
        # stale-open, live, and session-owned batches untouched
        for keep in ("20261201-1210", "20261205-0900", "20261128-0800"):
            self.assertTrue((self.state / keep / "status.json").exists(), keep)
        sess = json.loads((self.state / "sessions.json").read_text())
        self.assertEqual(sess.get("ses_owner"), "20261128-0800")
        # batches.json rebuilt without the archived batch
        idx = json.loads((self.state / "batches.json").read_text())
        names = [row["batch"] for row in idx["batches"]]
        self.assertNotIn("20261201-1200", names)
        self.assertIn("20261128-0800", names)
        self.assertFalse((self.state / "current").exists())
        # Case B: current naming a retained batch survives a later gc
        (self.state / "current").write_text("20261128-0800")
        r = self.run_board("gc", "--older-than", "7", expect=0)
        self.assertIn("nothing to archive", r.stdout)
        self.assertEqual((self.state / "current").read_text().strip(), "20261128-0800")

    def test_gc_flags_fail_closed(self):
        r = self.run_board("gc", "--olderthan", "3", expect=2)
        self.assertIn("unknown gc flag", r.stderr)
        r = self.run_board("gc", "--older-than", "abc", expect=2)
        self.assertIn("--older-than", r.stderr)
        r = self.run_board("gc", "--older-than", "0", expect=2)
        self.assertIn("--older-than", r.stderr)

    def test_gc_session_prunes_done_binding(self):
        self._gc_fixture()
        r = self.run_board("gc", "--session", "ses_owner", expect=0)
        self.assertIn("pruned session ses_owner", r.stdout)
        sess = json.loads((self.state / "sessions.json").read_text())
        self.assertEqual(sess, {})
        # flat map only: keep_ts must not inject ts/updated
        self.assertNotIn("ts", sess)
        self.assertNotIn("updated", sess)
        # --session never archives; the done batch and its dir survive
        self.assertTrue((self.state / "20261128-0800" / "status.json").exists())
        self.assertFalse((self.state / "archive").exists())

    def test_gc_session_prunes_dangling_binding(self):
        self._gc_fixture()
        sess = json.loads((self.state / "sessions.json").read_text())
        sess["ses_gone"] = "missing-batch"
        sess["ses_live"] = "20261205-0900"
        (self.state / "sessions.json").write_text(json.dumps(sess))
        r = self.run_board("gc", "--session", "ses_gone", expect=0)
        self.assertIn("pruned session ses_gone", r.stdout)
        remaining = json.loads((self.state / "sessions.json").read_text())
        self.assertEqual(remaining, {"ses_owner": "20261128-0800", "ses_live": "20261205-0900"})
        self.assertFalse((self.state / "archive").exists())

    def test_gc_session_refuses_open_batch(self):
        self._gc_fixture()
        sess = json.loads((self.state / "sessions.json").read_text())
        sess["ses_live"] = "20261205-0900"
        (self.state / "sessions.json").write_text(json.dumps(sess))
        before = (self.state / "sessions.json").read_bytes()
        r = self.run_board("gc", "--session", "ses_live", expect=2)
        self.assertIn("refusing to prune session 'ses_live'", r.stderr)
        self.assertIn("is open", r.stderr)
        self.assertEqual((self.state / "sessions.json").read_bytes(), before)
        self.assertTrue((self.state / "20261205-0900" / "status.json").exists())

    def test_gc_session_unbound_dies(self):
        self._gc_fixture()
        r = self.run_board("gc", "--session", "ses_nope", expect=2)
        self.assertIn("is not bound to any batch", r.stderr)

    def test_gc_session_ignores_older_than_validation(self):
        self._gc_fixture()
        r = self.run_board("gc", "--session", "ses_owner", "--older-than", "0", "--dry-run", expect=0)
        self.assertIn("would prune session ses_owner", r.stdout)

    def test_gc_session_dry_run_json(self):
        self._gc_fixture()
        before = self._gc_snapshot()
        r = self.run_board("gc", "--session", "ses_owner", "--dry-run", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(data["command"], "gc")
        self.assertEqual(data["plan"]["count"], 1)
        self.assertEqual(data["plan"]["prune_sessions"], ["ses_owner"])
        self.assertEqual(data["plan"]["clear_current"], "")
        self.assertEqual(data["plan"]["candidates"],
                         [{"batch": "20261128-0800", "sessions": ["ses_owner"]}])
        self.assertIn("sessions.json", data["writes"])
        self.assertEqual(self._gc_snapshot(), before)

    def test_gc_batch_archives_done_batch_regardless_of_age(self):
        self._gc_fixture()
        young = {
            "batch": "20261209-0000", "repo": "demo-repo", "base": "main@000",
            "done": True, "ts": int(time.time() * 1000), "updated": "12:00",
            "decision": "young done",
            "lanes": [{"id": "A", "items": "TD-001", "state": "d", "evidence": "abc1234"}],
        }
        (self.state / "20261209-0000").mkdir()
        (self.state / "20261209-0000" / "status.json").write_text(json.dumps(young))
        sess = json.loads((self.state / "sessions.json").read_text())
        sess["ses_young"] = "20261209-0000"
        sess["ses_other"] = "20261128-0800"
        (self.state / "sessions.json").write_text(json.dumps(sess))
        (self.state / "current").write_text("20261209-0000\n")
        r = self.run_board("gc", "--batch", "20261209-0000", expect=0)
        self.assertIn("archived 1 batch(es)", r.stdout)
        self.assertFalse((self.state / "20261209-0000").exists())
        with gzip.open(self.state / "archive" / "20261209-0000.json.gz", "rb") as fh:
            self.assertEqual(json.loads(fh.read().decode("utf-8")), young)
        remaining = json.loads((self.state / "sessions.json").read_text())
        self.assertEqual(remaining, {"ses_owner": "20261128-0800", "ses_other": "20261128-0800"})
        self.assertNotIn("ts", remaining)
        self.assertNotIn("updated", remaining)
        self.assertFalse((self.state / "current").exists())
        self.assertTrue((self.state / "20261128-0800" / "status.json").exists())
        idx = json.loads((self.state / "batches.json").read_text())
        self.assertNotIn("20261209-0000", [row["batch"] for row in idx["batches"]])

    def test_gc_batch_refuses_open_and_unknown(self):
        self._gc_fixture()
        before = self._gc_snapshot()
        r = self.run_board("gc", "--batch", "20261201-1210", expect=2)
        self.assertIn("refusing to retire open batch", r.stderr)
        r = self.run_board("gc", "--batch", "nope", expect=2)
        self.assertIn("no such batch 'nope'", r.stderr)
        r = self.run_board("gc", "--batch", "../escape", expect=2)
        self.assertIn("no such batch '../escape'", r.stderr)
        r = self.run_board("gc", "--batch", "../", expect=2)
        self.assertIn("no such batch '../'", r.stderr)
        self.assertEqual(self._gc_snapshot(), before)

    def test_gc_batch_dry_run_json(self):
        self._gc_fixture()
        (self.state / "current").write_text("20261128-0800\n")
        before = self._gc_snapshot()
        r = self.run_board("gc", "--batch", "20261128-0800", "--dry-run", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(data["plan"]["count"], 1)
        cand = data["plan"]["candidates"][0]
        self.assertEqual(cand["batch"], "20261128-0800")
        self.assertEqual(cand["sessions"], ["ses_owner"])
        self.assertIs(cand["clears_current"], True)
        self.assertEqual(data["plan"]["clear_current"], "20261128-0800")
        self.assertIn("archive/20261128-0800.json.gz", data["writes"])
        self.assertIn("sessions.json", data["writes"])
        self.assertIn("current", data["writes"])
        self.assertEqual(self._gc_snapshot(), before)

    def test_gc_session_and_batch_mutually_exclusive(self):
        self._gc_fixture()
        before = self._gc_snapshot()
        r = self.run_board("gc", "--session", "ses_owner", "--batch", "20261128-0800", expect=2)
        self.assertIn("--session and --batch are mutually exclusive", r.stderr)
        self.assertEqual(self._gc_snapshot(), before)

    def test_archive_dir_blocked_over_http(self):
        self._gc_fixture()
        self.run_board("gc", "--older-than", "7", expect=0)
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--task", "smoke test",
            "--id", "agent-smoke", sid="ses_smoke",
        )
        url = self.run_board("monitor", sid="ses_smoke").stdout.strip()
        # BLOCKED_ROOT_NAMES blocks the archive root name at any depth
        for blocked in ("archive", "archive/", "archive/20261201-1200.json.gz"):
            try:
                urllib.request.urlopen(url + blocked)
                self.fail(f"expected 403 for /{blocked}")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 403, f"/{blocked} should return 403")
        # Positive regression: retained batch files still serve (allowed root)
        with urllib.request.urlopen(url + "20261201-1210/status.json") as resp:
            self.assertEqual(resp.status, 200)

    def test_harness_agnostic_sessions_and_generic_item_ids(self):
        # Claude Code session claims generic Jira & GitHub IDs; lowercase prose like phase-1 ignored
        self.run_board(
            "init", "--batch", "20261203-1100", "--repo", "app",
            "--lanes", "A=JIRA-42,43 phase-1; B=GH-99",
            extra_env={"CLAUDE_SESSION_ID": "claude_abc"},
        )
        # Codex session blocked on JIRA-43, allowed on phase-1 (not an issue ID)
        r = self.run_board(
            "agent", "start", "--repo", "app", "--task", "phase-1 refactor",
            "--items", "JIRA-43", "--id", "agent-codex",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=2,
        )
        self.assertIn("JIRA-43@A", r.stderr)
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "phase-1 refactor",
            "--id", "agent-codex",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=0,
        )
        # Codex session cannot mutate Claude session's batch
        r = self.run_board(
            "--batch", "20261203-1100", "A=x",
            extra_env={"CODEX_SESSION_ID": "codex_xyz"}, expect=2,
        )
        self.assertIn("refusing to mutate", r.stderr)
        # Antigravity conversation ID binds ownership identically
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "ag task",
            "--id", "agent-ag",
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_conv_1"}, expect=0,
        )
        r = self.run_board(
            "--batch", "20261203-1100", "A=x",
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "ag_conv_1"}, expect=2,
        )
        self.assertIn("refusing to mutate", r.stderr)

    def test_pulse_session_locked_and_bounded(self):
        self.run_board(
            "init", "--batch", "20261203-1200", "--repo", "app",
            "--lanes", "A=JIRA-1; B=JIRA-2", sid="ses_lead",
        )
        indexed_ts = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
                      if r["batch"] == "20261203-1200"][0]["ts"]
        self.run_board("A=r", "--session", "A", "ses_child_a", sid="ses_lead")
        self.run_board("B=r", "--session", "B", "ses_child_b", sid="ses_lead")

        # Child A auto-discovers its batch + lane by session ID and posts progress
        r = self.run_board("pulse", "reading brief", sid="ses_child_a")
        self.assertIn("pulse 20261203-1200/A: reading brief", r.stdout)

        # Child B cannot pulse lane A (hijack blocked!)
        r = self.run_board("pulse", "--batch", "20261203-1200", "--lane", "A", "fake", sid="ses_child_b", expect=2)
        self.assertIn("does not own lane", r.stderr)

        # Child B cannot spoof --session to impersonate child A when its own env session is set
        r = self.run_board(
            "pulse", "--batch", "20261203-1200", "--lane", "A",
            "--session", "ses_child_a", "spoof", sid="ses_child_b", expect=2,
        )
        self.assertIn("does not match caller session", r.stderr)

        # External hook (no session env) can pulse with matching --session
        self.run_board(
            "pulse", "--batch", "20261203-1200", "--lane", "A",
            "--session", "ses_child_a", "running pytest", sid=None, expect=0,
        )
        # Consecutive identical pulse deduplicates
        self.run_board("pulse", "running pytest", sid="ses_child_a")

        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        lane_a = doc["lanes"][0]
        self.assertEqual(lane_a["state"], "r")
        self.assertEqual(lane_a["activity"], "running pytest")
        self.assertGreater(lane_a["heartbeat_at"], 0)
        pulses = [ev for ev in lane_a["history"] if ev.get("kind") == "pulse"]
        self.assertEqual([p["text"] for p in pulses], ["reading brief", "running pytest"])

        # Regression (BUG-001): a token-less pulse must still refresh the cached index row
        row = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
               if r["batch"] == "20261203-1200"][0]
        self.assertEqual(row["ts"], doc["ts"])
        self.assertGreater(row["ts"], indexed_ts)
        self.assertTrue(row["live"])
        self.assertFalse(row["done"])

        # Positive control: a token-bearing pulse still records usage in the same row
        self.run_board(
            "pulse", "--tokens-in", "1000", "--tokens-out", "100", "token sync",
            sid="ses_child_a",
        )
        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        row = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
               if r["batch"] == "20261203-1200"][0]
        self.assertEqual(row["ts"], doc["ts"])
        self.assertEqual(row["tokens"], {"in": 1000, "out": 100, "cache": 0, "reasoning": 0})
        self.assertEqual(doc["usage"]["ses_child_a"]["in"], 1000)

        # Parent transitions A -> d: clears activity/heartbeat and blocks further pulses
        self.run_board("A=d:abc1234", sid="ses_lead")
        doc = json.loads((self.state / "20261203-1200" / "status.json").read_text())
        self.assertNotIn("activity", doc["lanes"][0])
        self.assertNotIn("heartbeat_at", doc["lanes"][0])
        r = self.run_board("pulse", "--batch", "20261203-1200", "--lane", "A", "late", sid="ses_child_a", expect=2)
        self.assertIn("terminal state", r.stderr)

    def test_usage_multi_session_rollup_and_ownership_guard(self):
        self.run_board(
            "init", "--batch", "20261203-1215", "--repo", "app",
            "--lanes", "A=JIRA-50", sid="ses_lead",
        )
        # Lane A runs brief-writer (ses_bw) then implementer (ses_impl)
        self.run_board("A=b", "--session", "A", "ses_bw", sid="ses_lead")
        self.run_board(
            "pulse", "--tokens-in", "10000", "--tokens-out", "1200",
            "--tokens-cache", "50000", "drafting brief", sid="ses_bw",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_impl",
            "--in", "25000", "--out", "4000", "--reasoning", "3000", sid=None,
        )
        # Lead session usage attributed to LEAD
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_lead",
            "--in", "5000", "--out", "800", sid=None,
        )
        # Foreign session cannot inject usage
        r = self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_foreign",
            "--in", "999", "--out", "999", sid=None, expect=2,
        )
        self.assertIn("does not belong to batch", r.stderr)

        # Past session (ses_bw) can still receive a final usage update after lane moved on
        self.run_board(
            "usage", "--batch", "20261203-1215", "--session", "ses_bw",
            "--in", "12000", "--out", "1500", "--cache", "60000", sid=None,
        )

        doc = json.loads((self.state / "20261203-1215" / "status.json").read_text())
        self.assertEqual(doc["usage"]["ses_bw"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_impl"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_lead"]["lane"], "LEAD")

        # batches.json rolls up exact sum across ses_bw + ses_impl + ses_lead (no double-count)
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261203-1215"][0]
        self.assertEqual(b["tokens"], {"in": 42000, "out": 6300, "cache": 60000, "reasoning": 3000})

    def test_usage_records_cache_health_and_preserves_on_pulse(self):
        self.run_board(
            "init", "--batch", "20261203-1230", "--repo", "app",
            "--lanes", "A=JIRA-60", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self.run_board(
            "usage", "--batch", "20261203-1230", "--session", "ses_impl",
            "--in", "25000", "--out", "4000", "--peak-ctx", "72000",
            "--cache-drops", "2", "--cold-in", "14000", "--steps", "9", sid=None,
        )
        doc = json.loads((self.state / "20261203-1230" / "status.json").read_text())
        rec = doc["usage"]["ses_impl"]
        self.assertEqual(rec["peak_ctx"], 72000)
        self.assertEqual(rec["cache_drops"], 2)
        self.assertEqual(rec["cold_in"], 14000)
        self.assertEqual(rec["steps"], 9)
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261203-1230"][0]
        self.assertEqual(b["tokens"], {
            "in": 25000, "out": 4000, "cache": 0, "reasoning": 0,
            "peak_ctx": 72000, "cache_drops": 2, "cold_in": 14000, "steps": 9,
        })

        # A later pulse carries only the legacy four counters and must not erase
        # metrics it knows nothing about.
        self.run_board(
            "pulse", "--tokens-in", "26000", "--tokens-out", "4200",
            "token sync", sid="ses_impl",
        )
        doc = json.loads((self.state / "20261203-1230" / "status.json").read_text())
        rec = doc["usage"]["ses_impl"]
        self.assertEqual(rec["in"], 26000)
        self.assertEqual(rec["out"], 4200)
        self.assertEqual(rec["cache"], 0)
        self.assertEqual(rec["peak_ctx"], 72000)
        self.assertEqual(rec["cache_drops"], 2)
        self.assertEqual(rec["cold_in"], 14000)
        self.assertEqual(rec["steps"], 9)

        r = self.run_board(
            "usage", "--batch", "20261203-1230", "--session", "ses_impl",
            "--in", "1", "--out", "1", "--cache-drops", "-1", sid=None, expect=2,
        )
        self.assertIn("--cache-drops", r.stderr)

    def test_model_attribution_and_cost_rollup(self):
        self.run_board(
            "init", "--batch", "20261207-1000", "--repo", "app",
            "--lanes", "A=JIRA-70; B=JIRA-71", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_priced", sid="ses_lead")
        self.run_board("B=r", "--session", "B", "ses_bare", sid="ses_lead")
        self.run_board(
            "usage", "--batch", "20261207-1000", "--session", "ses_priced",
            "--in", "1000000", "--out", "100000", "--model", "anthropic/claude-x", sid=None,
        )
        self.run_board(
            "usage", "--batch", "20261207-1000", "--session", "ses_bare",
            "--in", "500000", "--out", "50000", sid=None,
        )
        doc = json.loads((self.state / "20261207-1000" / "status.json").read_text())
        self.assertEqual(doc["usage"]["ses_priced"]["model"], "anthropic/claude-x")
        self.assertNotIn("model", doc["usage"]["ses_bare"])

        # No prices configured -> no cost key, no error
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261207-1000"][0]
        self.assertNotIn("cost", b["tokens"])
        self.assertEqual(b["tokens"]["in"], 1500000)

        # Prices via env -> exact cost from the priced record only
        self.run_board(
            "index",
            extra_env={"BOARD_TOKEN_PRICES": '{"anthropic/claude-x": {"in": 3, "out": 15}}'},
        )
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261207-1000"][0]
        # 1e6*3/1e6 + 1e5*15/1e6 = 3.0 + 1.5 = 4.5
        self.assertEqual(b["tokens"]["cost"], 4.5)

    def test_samples_ring_and_burn_rate(self):
        self.run_board(
            "init", "--batch", "20261207-1001", "--repo", "app",
            "--lanes", "A=JIRA-80", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        # Single sample -> no burn key
        self.run_board(
            "usage", "--batch", "20261207-1001", "--session", "ses_impl",
            "--in", "100", "--out", "50", sid=None,
        )
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261207-1001"][0]
        self.assertNotIn("burn", b)
        # 10 more updates -> ring capped at the last 8 samples
        for n in range(100, 110):
            self.run_board(
                "usage", "--batch", "20261207-1001", "--session", "ses_impl",
                "--in", str(1000 * n), "--out", "50", sid=None,
            )
        doc = json.loads((self.state / "20261207-1001" / "status.json").read_text())
        samples = doc["usage"]["ses_impl"]["samples"]
        self.assertEqual(len(samples), 8)
        self.assertEqual([s["in"] for s in samples], [1000 * n for n in range(102, 110)])
        idx = json.loads((self.state / "batches.json").read_text())
        b = [x for x in idx["batches"] if x["batch"] == "20261207-1001"][0]
        self.assertIsInstance(b["burn"]["rate"], (int, float))

    def test_budget_crossings_warn_hard_and_alert(self):
        self.run_board(
            "register", "--kind", "ship", "--id", "20261207-1002",
            "--repo", "app", "--items", "JIRA-90", "--budget", "1000", sid="ses_lead",
        )
        doc = json.loads((self.state / "20261207-1002" / "status.json").read_text())
        self.assertEqual(doc["budget"], 1000)
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        # Below 80%: no event, no alert
        self.run_board(
            "usage", "--batch", "20261207-1002", "--session", "ses_impl",
            "--in", "500", "--out", "0", sid=None,
        )
        doc = json.loads((self.state / "20261207-1002" / "status.json").read_text())
        self.assertNotIn("budget_state", doc)
        self.assertFalse(any(h.get("kind") == "budget" for h in doc["lanes"][0]["history"]))
        idx = json.loads((self.state / "batches.json").read_text())
        self.assertEqual(idx.get("alerts") or [], [])
        # 84% -> warn event + budget_state + budget-warn alert on lane ALL
        self.run_board(
            "usage", "--batch", "20261207-1002", "--session", "ses_impl",
            "--in", "840", "--out", "0", sid=None,
        )
        doc = json.loads((self.state / "20261207-1002" / "status.json").read_text())
        self.assertEqual(doc["budget_state"], {"tokens": "warn"})
        budget_events = [h for h in doc["lanes"][0]["history"] if h.get("kind") == "budget"]
        self.assertEqual(len(budget_events), 1)
        self.assertEqual(budget_events[0]["text"], "budget warn: 84% of 1000 tokens")
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = idx.get("alerts") or []
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["lane"], alerts[0]["reason"]), ("ALL", "budget-warn"))
        # 120% -> hard event + monotonic state + budget-hard alert
        self.run_board(
            "usage", "--batch", "20261207-1002", "--session", "ses_impl",
            "--in", "1200", "--out", "0", sid=None,
        )
        doc = json.loads((self.state / "20261207-1002" / "status.json").read_text())
        self.assertEqual(doc["budget_state"], {"tokens": "hard"})
        budget_events = [h for h in doc["lanes"][0]["history"] if h.get("kind") == "budget"]
        self.assertEqual(len(budget_events), 2)
        self.assertEqual(budget_events[1]["text"], "budget hard: 120% of 1000 tokens")
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = idx.get("alerts") or []
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["lane"], alerts[0]["reason"]), ("ALL", "budget-hard"))

    def test_budget_cost_crossing_and_late_budget_rearm(self):
        prices = {"anthropic/claude-x": {"in": 3, "out": 15}}
        self.run_board(
            "register", "--kind", "ship", "--id", "20261207-1003",
            "--repo", "app", "--items", "JIRA-91", "--budget-cost", "5", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self.run_board(
            "usage", "--batch", "20261207-1003", "--session", "ses_impl",
            "--in", "1000000", "--out", "0", "--model", "anthropic/claude-x", sid=None,
            extra_env={"BOARD_TOKEN_PRICES": json.dumps(prices)},
        )
        # Cost 3.0 of 5 -> 60%: below warn
        doc = json.loads((self.state / "20261207-1003" / "status.json").read_text())
        self.assertNotIn("budget_state", doc)
        self.run_board(
            "usage", "--batch", "20261207-1003", "--session", "ses_impl",
            "--in", "2000000", "--out", "0", "--model", "anthropic/claude-x", sid=None,
            extra_env={"BOARD_TOKEN_PRICES": json.dumps(prices)},
        )
        # Cost 6.0 of 5 -> hard
        doc = json.loads((self.state / "20261207-1003" / "status.json").read_text())
        self.assertEqual(doc["budget_state"], {"cost": "hard"})
        budget_events = [h for h in doc["lanes"][0]["history"] if h.get("kind") == "budget"]
        self.assertEqual(len(budget_events), 1)
        self.assertEqual(budget_events[0]["text"], "budget hard: 120% of 5 cost")
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = idx.get("alerts") or []
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["lane"], alerts[0]["reason"]), ("ALL", "budget-hard"))

        # Late token budget on an already-over-budget batch re-arms crossing state
        self.run_board(
            "--budget", "2500000", sid="ses_lead",
            extra_env={"BOARD_TOKEN_PRICES": json.dumps(prices)},
        )
        doc = json.loads((self.state / "20261207-1003" / "status.json").read_text())
        self.assertEqual(doc["budget"], 2500000)
        self.assertNotIn("budget_state", doc)  # re-armed by the global flag
        # Next usage re-evaluates: cost hard re-fires, tokens now at 80% -> warn
        self.run_board(
            "usage", "--batch", "20261207-1003", "--session", "ses_impl",
            "--in", "2000000", "--out", "0", "--model", "anthropic/claude-x", sid=None,
            extra_env={"BOARD_TOKEN_PRICES": json.dumps(prices)},
        )
        doc = json.loads((self.state / "20261207-1003" / "status.json").read_text())
        self.assertEqual(doc["budget_state"], {"cost": "hard", "tokens": "warn"})
        budget_events = [h for h in doc["lanes"][0]["history"] if h.get("kind") == "budget"]
        self.assertEqual(len(budget_events), 3)
        # tokens kind is evaluated before cost, so the warn precedes the re-fired hard
        self.assertEqual(budget_events[-2]["text"], "budget warn: 80% of 2500000 tokens")
        self.assertEqual(budget_events[-1]["text"], "budget hard: 120% of 5 cost")

    def test_budget_zero_rejected_fail_closed(self):
        # register flag: --budget 0 dies (exit 2) and stores no status.json
        r = self.run_board(
            "register", "--kind", "ship", "--id", "20261207-1004",
            "--repo", "app", "--items", "JIRA-92", "--budget", "0",
            sid="ses_lead", expect=2,
        )
        self.assertIn("--budget must be > 0", r.stderr)
        self.assertFalse((self.state / "20261207-1004" / "status.json").exists())
        # global flag: --budget 0 dies and leaves an existing budget untouched
        self.run_board(
            "register", "--kind", "ship", "--id", "20261207-1005",
            "--repo", "app", "--items", "JIRA-93", "--budget", "1000", sid="ses_lead",
        )
        r = self.run_board("--budget", "0", sid="ses_lead", expect=2)
        self.assertIn("--budget must be > 0", r.stderr)
        doc = json.loads((self.state / "20261207-1005" / "status.json").read_text())
        self.assertEqual(doc["budget"], 1000)

    def test_unknown_flags_rejected_per_command(self):
        # init: typo fails closed and creates nothing
        r = self.run_board(
            "init", "--batch", "badinit", "--repo", "app", "--lanes", "A=BUG-1",
            "--brnach", "main", expect=2,
        )
        self.assertIn("unknown init flag", r.stderr)
        self.assertIn("--brnach", r.stderr)
        self.assertFalse((self.state / "badinit" / "status.json").exists())

        # register: typo fails closed and creates nothing
        r = self.run_board(
            "register", "--id", "badreg", "--repo", "app", "--items", "BUG-1",
            "--brnach", "main", expect=2,
        )
        self.assertIn("unknown register flag", r.stderr)
        self.assertIn("--brnach", r.stderr)
        self.assertFalse((self.state / "badreg" / "status.json").exists())

        # agent start: typo fails closed and creates nothing
        r = self.run_board(
            "agent", "start", "--id", "badagent", "--repo", "app", "--task", "t",
            "--worktre", str(self.wt), expect=2,
        )
        self.assertIn("unknown agent start flag", r.stderr)
        self.assertIn("--worktre", r.stderr)
        self.assertFalse((self.state / "badagent" / "status.json").exists())

        # fixture for the mutating subcommands
        self.run_board(
            "agent", "start", "--id", "agent-typo", "--repo", "app",
            "--task", "typo guard", "--items", "BUG-1", expect=0,
        )
        self.run_board("agent", "update", "--note", "keep-note", "--evidence", "keep-ev")
        p = self.state / "agent-typo" / "status.json"

        def snapshot():
            doc = json.loads(p.read_text())
            lane = doc["lanes"][0]
            return (doc["done"], lane.get("note", ""), lane.get("evidence", ""), lane.get("state", ""))

        before = snapshot()
        for sub in ("update", "done", "fail"):
            r = self.run_board("agent", sub, "--evidnce", "deadbeef", expect=2)
            self.assertIn(f"unknown agent {sub} flag", r.stderr)
            self.assertIn("--evidnce", r.stderr)
            self.assertEqual(snapshot(), before)

    def test_documented_flags_accepted_per_command(self):
        self.run_board(
            "init", "--batch", "20261203-1300", "--repo", "app", "--base", "main@aaa111",
            "--lanes", "A=BUG-10; B=BUG-11", "--kind", "team", "--title", "Flag sweep",
            "--priority", "p1", "--estimate", "1d", "--tags", "ui,cli", "--owner", "alice",
            "--merge-status", "pending", "--allow-overlap", expect=0,
        )
        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        self.assertEqual(doc["repo"], "app")
        self.assertEqual(doc["base"], "main@aaa111")
        self.assertEqual(doc["kind"], "team")
        self.assertEqual(doc["title"], "Flag sweep")
        self.assertEqual([l["items"] for l in doc["lanes"]], ["BUG-10", "BUG-11"])
        self.assertEqual(
            (doc["lanes"][0]["priority"], doc["lanes"][0]["estimate"],
             doc["lanes"][0]["tags"], doc["lanes"][0]["owner"],
             doc["lanes"][0]["merge_status"]),
            ("p1", "1d", ["ui", "cli"], "alice", "pending"),
        )

        self.run_board(
            "init", "--batch", "20261203-1301", "--repos", "app=main@sha",
            "--lanes", "A=BUG-12", expect=0,
        )
        doc = json.loads((self.state / "20261203-1301" / "status.json").read_text())
        self.assertEqual(doc["repos"], {"app": "main@sha"})

        self.run_board(
            "register", "--kind", "ship", "--repo", "app", "--base", "main@bbb222",
            "--items", "BUG-20", "--title", "Ship it", "--state", "b", "--id", "ship-flags",
            "--note", "registered", "--brief", "prompts/BUG-101.md", "--branch", "team/x",
            "--worktree", str(self.wt), "--session", "ses_lane", "--priority", "p2",
            "--tags", "backend,api", "--merge-status", "verified", "--allow-overlap",
            sid="ses_reg", expect=0,
        )
        doc = json.loads((self.state / "ship-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(doc["kind"], "ship")
        self.assertEqual(doc["title"], "Ship it")
        self.assertEqual(doc["base"], "main@bbb222")
        self.assertEqual(lane["repo"], "app")
        self.assertEqual(lane["items"], "BUG-20")
        self.assertEqual(lane["state"], "b")
        self.assertEqual(lane["note"], "registered")
        self.assertEqual(lane["brief"], "prompts/BUG-101.md")
        self.assertEqual(lane["branch"], "team/x")
        self.assertEqual(lane["worktree"], str(self.wt))
        self.assertEqual(lane["session"], "ses_lane")
        self.assertEqual(lane["priority"], "p2")
        self.assertEqual(lane["tags"], ["backend", "api"])
        self.assertEqual(lane["merge_status"], "verified")

        self.run_board(
            "agent", "start", "--id", "agent-flags", "--repo", "app", "--base", "main@ccc333",
            "--task", "agent task", "--items", "BUG-21", "--worktree", str(self.wt),
            "--state", "r", "--owner", "Carol", "--allow-overlap", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(doc["kind"], "agent")
        self.assertEqual(lane["state"], "r")
        self.assertEqual(lane["items"], "BUG-21")
        self.assertEqual(lane["note"], "agent task")
        self.assertEqual(lane["worktree"], str(self.wt))
        self.assertEqual(lane["owner"], "carol")

        self.run_board(
            "agent", "update", "--batch", "agent-flags", "--state", "v",
            "--note", "updated note", "--evidence", "cafe123", "--items", "BUG-22",
            "--repo", "app2", "--base", "dev@ddd444", "--branch", "team/y",
            "--worktree", str(self.wt), "--title", "Agent title", "--merge-status", "merged",
            "--allow-overlap", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-flags" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(lane["state"], "v")
        self.assertEqual(lane["note"], "updated note")
        self.assertEqual(lane["evidence"], "cafe123")
        self.assertEqual(lane["items"], "BUG-22")
        self.assertEqual(lane["repo"], "app2")
        self.assertEqual(lane["branch"], "team/y")
        self.assertEqual(lane["worktree"], str(self.wt))
        self.assertEqual(doc["title"], "Agent title")
        self.assertEqual(lane["merge_status"], "merged")
        self.assertEqual(doc["repos"]["app2"], "dev@ddd444")

        self.run_board(
            "agent", "start", "--id", "agent-done-flags", "--repo", "app",
            "--task", "done flags", "--items", "BUG-23", sid="ses_agent", expect=0,
        )
        self.run_board(
            "agent", "done", "--batch", "agent-done-flags", "--evidence", "deadbee",
            "--note", "closed", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-done-flags" / "status.json").read_text())
        self.assertTrue(doc["done"])
        self.assertEqual(doc["lanes"][0]["evidence"], "deadbee")
        self.assertEqual(doc["lanes"][0]["note"], "closed")

        self.run_board(
            "agent", "start", "--id", "agent-fail-flags", "--repo", "app",
            "--task", "fail flags", "--items", "BUG-24", sid="ses_agent", expect=0,
        )
        self.run_board(
            "agent", "fail", "--batch", "agent-fail-flags", "--evidence", "deadbef",
            "--note", "blocked", sid="ses_agent", expect=0,
        )
        doc = json.loads((self.state / "agent-fail-flags" / "status.json").read_text())
        self.assertTrue(doc["done"])
        self.assertEqual(doc["lanes"][0]["state"], "x")

        r = self.run_board("gc", "--older-than", "3", "--dry-run", expect=0)
        self.assertIn("nothing written", r.stdout)

        self._write_project_profile()
        r = self.run_board("project", "--json", expect=0)
        self.assertEqual(json.loads(r.stdout)["project"], "agent-monitor")

    def test_flag_missing_value_rejected_but_booleans_accepted(self):
        r = self.run_board("init", "--batch", "X", "--repo", expect=2)
        self.assertIn("--repo needs a value", r.stderr)
        self.assertFalse((self.state / "X" / "status.json").exists())

        r = self.run_board("register", "--items", expect=2)
        self.assertIn("needs a value", r.stderr)

        r = self.run_board("agent", "update", "--note", expect=2)
        self.assertIn("needs a value", r.stderr)

        self.run_board(
            "init", "--batch", "bool-force", "--repo", "app",
            "--lanes", "A=BUG-30", "--force", expect=0,
        )
        self.run_board(
            "init", "--batch", "bool-overlap", "--repo", "app",
            "--lanes", "A=BUG-31", "--allow-overlap", expect=0,
        )

    def _inactive_current_fixture(self):
        self.run_board(
            "init", "--batch", "20261203-1400", "--repo", "app",
            "--lanes", "A=BUG-201", sid="ses_y", expect=0,
        )
        self.run_board(
            "init", "--batch", "20261203-0900", "--repo", "app",
            "--lanes", "A=BUG-200", sid="ses_x", expect=0,
        )
        self.run_board("--batch", "20261203-0900", "--done", sid="ses_x", expect=0)
        (self.state / "current").write_text("20261203-0900\n")

    def test_inactive_current_redirects_writes_to_unique_live_batch(self):
        self._inactive_current_fixture()
        # A fresh session binds to the live batch without rewriting `current`
        self.run_board("use", "20261203-1400", sid="ses_fresh", expect=0)
        self.assertEqual((self.state / "current").read_text().strip(), "20261203-0900")

        r = self.run_board("A=r")
        self.assertIn("inactive batch", r.stderr)
        self.assertIn("20261203-1400", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(y["lanes"][0]["state"], "r")
        self.assertEqual(x["lanes"][0]["state"], "q")

        # Read path still honours `current`
        r = self.run_board("show")
        self.assertIn("20261203-0900", r.stdout)

        # Same current, but now the batch it names is merely stale (not done)
        p = self.state / "20261203-0900" / "status.json"
        doc = json.loads(p.read_text())
        doc["done"] = False
        doc["ts"] = int(time.time() * 1000) - 24 * 3600 * 1000
        p.write_text(json.dumps(doc))
        r = self.run_board("A=b")
        self.assertIn("inactive batch", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads(p.read_text())
        self.assertEqual(y["lanes"][0]["state"], "b")
        self.assertEqual(x["lanes"][0]["state"], "q")

    def test_explicit_batch_overrides_inactive_current(self):
        self._inactive_current_fixture()
        r = self.run_board("--batch", "20261203-0900", "A=v")
        self.assertNotIn("inactive batch", r.stderr)
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        self.assertEqual(x["lanes"][0]["state"], "v")
        self.assertEqual(y["lanes"][0]["state"], "q")

    def test_session_binding_overrides_inactive_current(self):
        self._inactive_current_fixture()
        r = self.run_board("A=r", sid="ses_y")
        self.assertNotIn("inactive batch", r.stderr)
        y = json.loads((self.state / "20261203-1400" / "status.json").read_text())
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(y["lanes"][0]["state"], "r")
        self.assertEqual(x["lanes"][0]["state"], "q")

        # A bound session may still update its own finished batch
        self.run_board("A=v", sid="ses_x", expect=0)
        x = json.loads((self.state / "20261203-0900" / "status.json").read_text())
        self.assertEqual(x["lanes"][0]["state"], "v")

    def test_inactive_current_with_no_live_batch_fails_closed(self):
        self.run_board(
            "init", "--batch", "20261203-0900", "--repo", "app",
            "--lanes", "A=BUG-200", sid="ses_x", expect=0,
        )
        self.run_board("--batch", "20261203-0900", "--done", sid="ses_x", expect=0)
        (self.state / "current").write_text("20261203-0900\n")
        p = self.state / "20261203-0900" / "status.json"

        r = self.run_board("A=r", expect=2)
        self.assertIn("inactive batch", r.stderr)
        self.assertIn("20261203-0900", r.stderr)
        self.assertIn("--batch", r.stderr)
        self.assertEqual(json.loads(p.read_text())["lanes"][0]["state"], "q")

        self.run_board("--batch", "20261203-0900", "A=r", expect=0)
        self.assertEqual(json.loads(p.read_text())["lanes"][0]["state"], "r")

        (self.state / "current").write_text("ghost\n")
        r = self.run_board("A=b", expect=2)
        self.assertIn("unknown batch 'ghost'", r.stderr)

    def _write_project_profile(self, **overrides):
        profile = {
            "schema_version": 1,
            "project": "agent-monitor",
            "issues": {
                "adapter": "obsidian-frontmatter",
                "root": str(self.ws / "vault"),
                "layout": "flat",
            },
            "briefs": {"dir": str(self.briefs)},
            "closeout": {"adapter": "register-sync"},
            "repos": {"demo": "main@abc123"},
        }
        profile.update(overrides)
        (self.state / "project.json").write_text(json.dumps(profile))
        return profile

    def test_project_profile_reader_and_defaults(self):
        self._write_project_profile()
        r = self.run_board("project", "--json", expect=0)
        data = json.loads(r.stdout)
        self.assertEqual(
            list(data),
            ["schema_version", "project", "profile", "workspace_root", "invariants_doc",
             "board", "issues", "briefs", "closeout", "worktrees", "repos"],
        )
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["project"], "agent-monitor")
        self.assertEqual(data["profile"], str(self.state / "project.json"))
        self.assertEqual(data["workspace_root"], str(self.ws))
        self.assertIsNone(data["invariants_doc"])
        self.assertEqual(data["board"], {"root": str(self.state)})
        self.assertEqual(data["worktrees"], {"root": str(self.wt)})
        self.assertEqual(data["issues"], {
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "flat",
            "state_field": "state",
            "open_states": ["open", "in-progress"],
            "index": None,
            "id_regex": None,
            "id_prefixes": None,
            "legacy_archives": None,
            "repo_dirs": None,
            "forbid_wikilinks": None,
        })
        self.assertEqual(data["briefs"], {
            "dir": str(self.briefs),
            "archive_dir": str(self.briefs / "_archive"),
        })
        self.assertEqual(data["closeout"], {"adapter": "register-sync", "doc": None})
        self.assertEqual(data["repos"], {"demo": "main@abc123"})

        r = self.run_board("project", expect=0)
        self.assertIn("agent-monitor", r.stdout)
        self.assertIn(str(self.briefs / "_archive"), r.stdout)
        self.assertIn("register-sync", r.stdout)
        self._write_project_profile(repos={})
        self.assertIn("(none)", self.run_board("project", expect=0).stdout)

    def test_project_requires_profile(self):
        r = self.run_board("project", expect=2)
        self.assertIn("no project profile", r.stderr)
        self.assertIn("project.json", r.stderr)

    def test_project_incomplete_profile_names_missing_keys(self):
        (self.state / "project.json").write_text(
            json.dumps({"schema_version": 1, "project": "agent-monitor"})
        )
        r = self.run_board("project", "--json", expect=2)
        for key in ("issues.adapter", "issues.root", "issues.layout", "briefs.dir", "closeout.adapter"):
            self.assertIn(key, r.stderr)

    def test_project_accepts_live_issue_layouts(self):
        for layout in ("flat", "nested"):
            self._write_project_profile(issues={
                "adapter": "obsidian-frontmatter",
                "root": str(self.ws / "vault"),
                "layout": layout,
            })
            r = self.run_board("project", "--json", expect=0)
            self.assertEqual(json.loads(r.stdout)["issues"]["layout"], layout)

        self._write_project_profile(issues={
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "bugs-ideas",
        })
        r = self.run_board("project", "--json", expect=2)
        self.assertIn("issues.layout", r.stderr)
        self.assertIn("flat", r.stderr)
        self.assertIn("nested", r.stderr)
        self.assertIn("bugs-ideas", r.stderr)

    def test_ensure_links_profile_precedence(self):
        second = self.ws / "profile-prompts"
        second.mkdir()
        self._write_project_profile(briefs={"dir": str(second)})
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "link check",
            "--id", "agent-links", expect=0,
        )

        # Empty env is falsy, so the profile's briefs.dir wins and seeds briefs-root.
        self.run_board("serve", extra_env={"AGENT_MONITOR_BRIEFS": ""}, expect=0)
        link = self.state / "briefs"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), second.resolve())
        self.assertEqual((self.state / "briefs-root").read_text().strip(), str(second))

        # A real env value still wins and never overwrites the legacy pointer.
        self.run_board("serve", expect=0)
        self.assertEqual(link.resolve(), self.briefs.resolve())
        self.assertEqual((self.state / "briefs-root").read_text().strip(), str(second))

    def test_project_json_exposes_profile_fields(self):
        ext_td = tempfile.TemporaryDirectory()
        self.addCleanup(ext_td.cleanup)
        ext = pathlib.Path(ext_td.name)
        issues = {
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "nested",
            "state_field": "status",
            "open_states": ["open", "needs-triage"],
            "index": "~/vault/search.db",
            "id_regex": r"BUG-\d+",
        }
        self._write_project_profile(
            workspace_root=str(ext / "ws"),
            board={"root": str(ext / "board")},
            worktrees={"root": str(ext / "wt")},
            issues=issues,
        )
        data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        self.assertEqual(
            list(data),
            ["schema_version", "project", "profile", "workspace_root", "invariants_doc",
             "board", "issues", "briefs", "closeout", "worktrees", "repos"],
        )
        self.assertEqual(data["workspace_root"], str((ext / "ws").resolve()))
        self.assertEqual(data["board"], {"root": str((ext / "board").resolve())})
        self.assertEqual(data["worktrees"], {"root": str((ext / "wt").resolve())})
        self.assertEqual(data["issues"], {
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
            "layout": "nested",
            "state_field": "status",
            "open_states": ["open", "needs-triage"],
            "index": str(pathlib.Path("~/vault/search.db").expanduser()),
            "id_regex": r"BUG-\d+",
            "id_prefixes": None,
            "legacy_archives": None,
            "repo_dirs": None,
            "forbid_wikilinks": None,
        })
        r = self.run_board("project", expect=0)
        self.assertIn("workspace", r.stdout)
        self.assertIn(str((ext / "ws").resolve()), r.stdout)
        self.assertIn(str((ext / "board").resolve()), r.stdout)
        self.assertIn(str((ext / "wt").resolve()), r.stdout)

    def test_project_json_defaults_for_optional_fields(self):
        self._write_project_profile()
        data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        self.assertEqual(data["workspace_root"], str(self.ws))
        self.assertEqual(data["board"], {"root": str(self.state)})
        self.assertEqual(data["worktrees"], {"root": str(self.wt)})
        self.assertEqual(data["issues"]["state_field"], "state")
        self.assertEqual(data["issues"]["open_states"], ["open", "in-progress"])
        self.assertIsNone(data["issues"]["index"])
        self.assertIsNone(data["issues"]["id_regex"])
        self.assertIsNone(data["issues"]["id_prefixes"])
        self.assertIsNone(data["issues"]["legacy_archives"])
        self.assertIsNone(data["issues"]["repo_dirs"])
        self.assertIsNone(data["issues"]["forbid_wikilinks"])
        self.assertIsNone(data["closeout"]["doc"])

    def test_project_profile_v1_keys_stay_backward_compatible(self):
        # The live profile shape (gate keys, legacy string repo) validates unchanged.
        self._write_project_profile(
            repos={
                "demo": "main@abc123",
                "other": {
                    "path": "other",
                    "base": "main@def456",
                    "lint_gate": "true",
                    "test_gate": "true",
                    "test_gate_targeted": "true",
                    "count_regex": None,
                    "min_tests": 1,
                    "allow_unknown_count": False,
                    "link_env": [".venv", ".env"],
                },
            },
        )
        data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        self.assertEqual(data["repos"]["demo"], "main@abc123")
        self.assertEqual(data["repos"]["other"]["min_tests"], 1)

    def test_project_profile_new_optional_keys_happy_path(self):
        self._write_project_profile(
            invariants_doc="docs/invariants.md",
            issues={
                "adapter": "obsidian-frontmatter",
                "root": str(self.ws / "vault"),
                "layout": "flat",
                "id_prefixes": ["BUG:100", "EX-IDEA", {"prefix": "MM-IDEA", "floor": 7}],
                "legacy_archives": ["legacy/bugs.md"],
                "repo_dirs": ["demo"],
                "forbid_wikilinks": True,
            },
            closeout={"adapter": "register-sync", "doc": "docs/closeout.md"},
            repos={"demo": {"path": "demo", "readonly": True, "min_tests": 0}},
        )
        data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        self.assertEqual(
            data["invariants_doc"], str((self.ws / "docs" / "invariants.md").resolve())
        )
        self.assertEqual(
            data["closeout"],
            {"adapter": "register-sync", "doc": str((self.ws / "docs" / "closeout.md").resolve())},
        )
        self.assertEqual(data["issues"]["id_prefixes"], [
            {"prefix": "BUG", "floor": 100},
            {"prefix": "EX-IDEA", "floor": 0},
            {"prefix": "MM-IDEA", "floor": 7},
        ])
        self.assertEqual(data["issues"]["legacy_archives"], ["legacy/bugs.md"])
        self.assertEqual(data["issues"]["repo_dirs"], ["demo"])
        self.assertTrue(data["issues"]["forbid_wikilinks"])
        self.assertTrue(data["repos"]["demo"]["readonly"])

    def test_project_profile_expands_env_vars_in_paths(self):
        # EX-IDEA-030: profile path fields expand $ENV_VAR before ~ expansion.
        self._write_project_profile(
            issues={
                "adapter": "obsidian-frontmatter",
                "root": "$EX30_VAULT/issues",
                "layout": "flat",
                "index": "$EX30_VAULT/search.db",
            },
            briefs={"dir": "$EX30_BRIEFS", "archive_dir": "$EX30_ARCHIVE"},
            worktrees={"root": "$EX30_WT"},
        )
        data = json.loads(self.run_board(
            "project", "--json",
            extra_env={
                "EX30_VAULT": str(self.ws / "vault"),
                "EX30_BRIEFS": str(self.briefs),
                "EX30_ARCHIVE": str(self.briefs / "_archive"),
                "EX30_WT": str(self.wt),
            },
            expect=0,
        ).stdout)
        self.assertEqual(
            data["issues"]["root"], str((self.ws / "vault" / "issues").resolve())
        )
        self.assertEqual(
            data["issues"]["index"], str((self.ws / "vault" / "search.db").resolve())
        )
        self.assertEqual(data["briefs"], {
            "dir": str(self.briefs.resolve()),
            "archive_dir": str((self.briefs / "_archive").resolve()),
        })
        self.assertEqual(data["worktrees"], {"root": str(self.wt.resolve())})

        # An unset $VAR stays literal (standard shell semantics, no fail-closed).
        self._write_project_profile(
            issues={
                "adapter": "obsidian-frontmatter",
                "root": "$EX30_UNSET/issues",
                "layout": "flat",
            },
        )
        data = json.loads(self.run_board("project", "--json", expect=0).stdout)
        self.assertEqual(
            data["issues"]["root"], str((self.ws / "$EX30_UNSET" / "issues").resolve())
        )

    def test_project_profile_new_keys_fail_closed(self):
        base_issues = {
            "adapter": "obsidian-frontmatter",
            "root": str(self.ws / "vault"),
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
            ({"issues": {**base_issues, "legacy_archives": [""]}}, "issues.legacy_archives"),
            ({"issues": {**base_issues, "repo_dirs": [5]}}, "issues.repo_dirs"),
            ({"issues": {**base_issues, "forbid_wikilinks": "yes"}}, "issues.forbid_wikilinks"),
            ({"closeout": {"adapter": "register-sync", "doc": 3}}, "closeout.doc"),
            ({"closeout": {"adapter": "register-sync", "doc": ""}}, "closeout.doc"),
            ({"repos": {"demo": {"readonly": "yes"}}}, "repos.demo.readonly"),
            ({"repos": {"demo": {"min_tests": -1}}}, "repos.demo.min_tests"),
            ({"repos": {"demo": {"min_tests": True}}}, "repos.demo.min_tests"),
            ({"repos": {"demo": {"lint_gate": ""}}}, "repos.demo.lint_gate"),
            ({"repos": {"demo": {"count_regex": 5}}}, "repos.demo.count_regex"),
            ({"repos": {"demo": {"allow_unknown_count": 1}}}, "repos.demo.allow_unknown_count"),
            ({"repos": {"demo": {"link_env": ".venv"}}}, "repos.demo.link_env"),
            ({"repos": {"demo": 5}}, "repos.demo"),
        ]
        for overrides, key in cases:
            with self.subTest(key=key, overrides=overrides):
                self._write_project_profile(**overrides)
                r = self.run_board("project", "--json", expect=2)
                self.assertIn(key, r.stderr)

    def test_ensure_links_uses_profile_worktrees_root(self):
        ext_td = tempfile.TemporaryDirectory()
        self.addCleanup(ext_td.cleanup)
        ext = pathlib.Path(ext_td.name)
        env_wt = self.ws / "env-worktrees"
        env_wt.mkdir()
        self.run_board(
            "agent", "start", "--repo", "app", "--task", "link check",
            "--id", "agent-links-wt", expect=0,
        )
        link = self.state / "worktrees"

        self._write_project_profile(worktrees={"root": str(ext)})
        self.run_board("serve", extra_env={"AGENT_MONITOR_WORKTREES": ""}, expect=0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), ext.resolve())

        self.run_board("serve", extra_env={"AGENT_MONITOR_WORKTREES": str(env_wt)}, expect=0)
        self.assertEqual(link.resolve(), env_wt.resolve())

        self._write_project_profile()
        self.run_board("serve", extra_env={"AGENT_MONITOR_WORKTREES": ""}, expect=0)
        self.assertEqual(link.resolve(), self.wt.resolve())

    def test_normalize_worktree_uses_profile_root(self):
        ext_td = tempfile.TemporaryDirectory()
        self.addCleanup(ext_td.cleanup)
        ext = pathlib.Path(ext_td.name)
        self._write_project_profile(worktrees={"root": str(ext)})

        self.run_board(
            "agent", "start", "--batch", "wt-profile", "--repo", "demo-repo",
            "--task", "worktree profile", "--worktree", ".worktrees/b/repo/A", expect=0,
        )
        doc = json.loads((self.state / "wt-profile" / "status.json").read_text())
        self.assertEqual(doc["lanes"][0]["worktree"], str((ext / "b/repo/A").resolve()))

        self._write_project_profile()
        self.run_board(
            "agent", "start", "--batch", "wt-default", "--repo", "demo-repo",
            "--task", "worktree default", "--worktree", ".worktrees/b/repo/A", expect=0,
        )
        doc = json.loads((self.state / "wt-default" / "status.json").read_text())
        self.assertEqual(doc["lanes"][0]["worktree"], str(self.wt / "b/repo/A"))

        abs_wt = ext / "abs" / "repo" / "A"
        abs_wt.mkdir(parents=True)
        self.run_board(
            "agent", "start", "--batch", "wt-absolute", "--repo", "demo-repo",
            "--task", "worktree absolute", "--worktree", str(abs_wt), expect=0,
        )
        doc = json.loads((self.state / "wt-absolute" / "status.json").read_text())
        self.assertEqual(doc["lanes"][0]["worktree"], str(abs_wt))

    def test_unknown_project_flag_rejected(self):
        r = self.run_board("project", "--jsn", expect=2)
        self.assertIn("unknown project flag", r.stderr)
        self.assertIn("--jsn", r.stderr)

    def test_symlink_only_board_empty_pythonpath_resolves_root_and_serves_assets(self):
        outside_td = tempfile.TemporaryDirectory()
        self.addCleanup(outside_td.cleanup)
        outside = pathlib.Path(outside_td.name)
        state_dir = outside / ".team-status"
        state_dir.mkdir()
        board_link = state_dir / "board"
        board_link.symlink_to(BOARD_BIN)

        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_MONITOR_SESSION_ID", "OPENCODE_SESSION_ID",
                         "CLAUDE_SESSION_ID", "CODEX_SESSION_ID",
                         "ANTIGRAVITY_CONVERSATION_ID", "BOARD_BATCH",
                         "AGENT_MONITOR_DIR", "BOARD_DIR", "AGENT_MONITOR_BRIEFS",
                         "BOARD_BRIEFS", "AGENT_MONITOR_WORKTREES", "BOARD_WORKTREES",
                         "AGENT_MONITOR_ITEM_REGEX", "AGENT_MONITOR_WATCHER",
                         "AGENT_MONITOR_NO_WATCHER")
        }
        env["PYTHONPATH"] = ""
        env["AGENT_MONITOR_NO_WATCHER"] = "1"

        def run_link(*args, expect=0):
            r = subprocess.run(
                [str(board_link), *args],
                cwd=str(outside),
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(r.returncode, expect, f"args={args} out={r.stdout}\nerr={r.stderr}")
            return r

        self.addCleanup(lambda: subprocess.run(
            [str(board_link), "stop"], cwd=str(outside), capture_output=True, text=True, env=env,
        ))

        run_link("agent", "start", "--repo", "demo", "--task", "symlink test", "--id", "agent-sym")
        self.assertTrue((state_dir / "agent-sym" / "status.json").is_file())
        self.assertFalse((state_dir / "index.html").exists())
        self.assertFalse((state_dir / "brief.html").exists())
        self.assertFalse((state_dir / "ui").exists())

        url = run_link("monitor").stdout.strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))

        with urllib.request.urlopen(url) as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("/ui/board.css", body)
            self.assertIn("/ui/board_ui.js", body)

        with urllib.request.urlopen(url + "brief.html") as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("/ui/brief.css", body)
            self.assertIn("/ui/brief_ui.js", body)

        expected_ui = {
            "ui/board.css": "text/css",
            "ui/board_feed.js": "text/javascript",
            "ui/board_help.js": "text/javascript",
            "ui/board_logic.js": "text/javascript",
            "ui/board_ui.js": "text/javascript",
            "ui/brief.css": "text/css",
            "ui/brief_ui.js": "text/javascript",
        }
        for rel, mime in expected_ui.items():
            with urllib.request.urlopen(url + rel) as resp:
                self.assertEqual(resp.status, 200, f"{rel} should return 200")
                self.assertIn(mime, resp.headers.get("Content-Type", ""), f"{rel} MIME mismatch")
                content = resp.read().decode("utf-8")
                if rel == "ui/board_ui.js":
                    self.assertIn("Workspace monitor", content)
                    self.assertIn("./board_help.js", content)
                    self.assertIn("./board_feed.js", content)

        for missing in ("ui/", "ui/nonexistent.js", "assets/image.png"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + missing)
            try:
                self.assertEqual(ctx.exception.code, 404, f"{missing} should return 404")
            finally:
                ctx.exception.close()

        for blocked in ("sessions.json", "ui/../sessions.json", "ui/.env"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + blocked)
            try:
                self.assertEqual(ctx.exception.code, 403, f"{blocked} should return 403")
            finally:
                ctx.exception.close()

        outside_secret = outside / "leak.js"
        outside_secret.write_text("console.log('leak');\n", encoding="utf-8")
        (state_dir / "ui").mkdir(exist_ok=True)
        (state_dir / "ui" / "evil.js").symlink_to(outside_secret)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(url + "ui/evil.js")
        try:
            self.assertEqual(ctx.exception.code, 403)
        finally:
            ctx.exception.close()

    def test_direct_board_no_args_exits_2_with_usage(self):
        r = subprocess.run([str(BOARD_BIN)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        for token in ("board monitor", "board serve", "board project"):
            self.assertIn(token, r.stderr)

    def test_package_imports_and_module_entrypoint(self):
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_MONITOR_DIR", "BOARD_DIR", "BOARD_BATCH")
        }
        env["PYTHONPATH"] = str(REPO_DIR)

        code = (
            "import pathlib, agent_monitor, agent_monitor.state, agent_monitor.profile, "
            "agent_monitor.server, agent_monitor.telemetry, agent_monitor.commands, agent_monitor.cli\n"
            f"assert agent_monitor.CODE_DIR == pathlib.Path({str(REPO_DIR)!r}).resolve()\n"
            "assert all(hasattr(agent_monitor, n) for n in "
            "('CODE_DIR', 'ROOT', 'SafeBoardHandler', 'configure_paths', 'load_project_profile', 'main'))\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, f"out={r.stdout}\nerr={r.stderr}")

        env["AGENT_MONITOR_DIR"] = str(self.state)
        r = subprocess.run(
            [sys.executable, "-m", "agent_monitor", "check"],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(r.returncode, 0, f"out={r.stdout}\nerr={r.stderr}")
        self.assertIn("CHECK: OK", r.stdout)

    def _backdate_lanes(self, batch, at_ms=None, hb_ms=None, session=None, lane_ids=None):
        sp = self.state / batch / "status.json"
        doc = json.loads(sp.read_text())
        for lane in doc.get("lanes") or []:
            if lane_ids is not None and lane.get("id") not in lane_ids:
                continue
            if at_ms is not None:
                lane["at"] = at_ms
            if hb_ms is not None:
                lane["heartbeat_at"] = hb_ms
            if session is not None:
                lane["session"] = session
        sp.write_text(json.dumps(doc))

    def test_alert_stuck_lane_recorded_in_index(self):
        self.run_board(
            "init", "--batch", "20261207-0900", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_alert_stuck",
        )
        self.run_board("A=r", "--session", "A", "ses_impl_alert_stuck", sid="ses_alert_stuck")
        backdated = int(time.time() * 1000) - 20 * 60 * 1000
        self._backdate_lanes("20261207-0900", at_ms=backdated, lane_ids={"A"})
        # Only lane A is backdated; lane B stays fresh and must not alert
        self.run_board("index")
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = idx.get("alerts") or []
        self.assertEqual(len(alerts), 1)
        rec = alerts[0]
        self.assertEqual(rec["batch"], "20261207-0900")
        self.assertEqual(rec["lane"], "A")
        self.assertEqual(rec["kind"], "team")
        self.assertEqual(rec["reason"], "stuck")
        self.assertEqual(rec["since"], backdated)

    def test_alert_terminal_states_and_done_batches_never_alert(self):
        self.run_board(
            "init", "--batch", "20261207-0901", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102; C=BUG-103",
            sid="ses_alert_term",
        )
        self.run_board("A=d:deadbeef", sid="ses_alert_term")
        self.run_board("B=x", sid="ses_alert_term")
        self.run_board("C=e", sid="ses_alert_term")
        self.run_board(
            "agent", "start", "--repo", "demo-repo", "--base", "main@aaa111",
            "--task", "done batch alerts", "--id", "agent-alert-done", sid="ses_alert_agent",
        )
        self.run_board("agent", "done", "--evidence", "cafebabe", sid="ses_alert_agent")
        old = int(time.time() * 1000) - 60 * 60 * 1000
        for batch in ("20261207-0901", "agent-alert-done"):
            self._backdate_lanes(batch, at_ms=old, hb_ms=old, session="ses_ghost")
        self.run_board("index")
        idx = json.loads((self.state / "batches.json").read_text())
        self.assertEqual(idx.get("alerts") or [], [])

    def test_alert_heartbeat_and_dead_session_escalation(self):
        self.run_board(
            "init", "--batch", "20261207-0902", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_alert_hb",
        )
        self.run_board("A=r", sid="ses_alert_hb")
        self.run_board("B=r", "--session", "B", "ses_impl_alert_hb", sid="ses_alert_hb")
        old = int(time.time() * 1000) - 10 * 60 * 1000
        self._backdate_lanes("20261207-0902", hb_ms=old)
        self.run_board("index")
        idx = json.loads((self.state / "batches.json").read_text())
        by_lane = {a["lane"]: a for a in idx.get("alerts") or []}
        self.assertEqual(set(by_lane), {"A", "B"})
        for lane in ("A", "B"):
            self.assertEqual(by_lane[lane]["reason"], "heartbeat")
            self.assertEqual(by_lane[lane]["since"], old)
        # A dead watcher pid file escalates the session-owned lane to dead-session;
        # the session-less lane stays a plain heartbeat alert
        (self.state / ".opencode-watcher.pid").write_text("999999\n")
        self.run_board("index")
        idx = json.loads((self.state / "batches.json").read_text())
        by_lane = {a["lane"]: a for a in idx.get("alerts") or []}
        self.assertEqual(by_lane["B"]["reason"], "dead-session")
        self.assertEqual(by_lane["B"]["since"], old)
        self.assertEqual(by_lane["A"]["reason"], "heartbeat")

    def test_alert_cooldown_carryover_and_webhook_allowlist(self):
        import http.server

        received = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                received.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        url = f"http://127.0.0.1:{httpd.server_address[1]}/hook"

        self.run_board(
            "init", "--batch", "20261207-0903", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101",
            sid="ses_alert_cool",
        )
        self.run_board("A=r:secret-evidence-text", sid="ses_alert_cool")
        self.run_board("--note", "A", "secret-note-text", sid="ses_alert_cool")
        backdated = int(time.time() * 1000) - 20 * 60 * 1000
        self._backdate_lanes("20261207-0903", at_ms=backdated)

        self.run_board("index", extra_env={"BOARD_ALERT_WEBHOOK_URL": url})
        self.assertEqual(len(received), 1)
        payload = received[0]
        self.assertEqual(
            set(payload), {"text", "batch", "lane", "kind", "reason", "since", "age_ms"},
        )
        self.assertEqual(payload["reason"], "stuck")
        self.assertEqual(payload["batch"], "20261207-0903")
        self.assertEqual(payload["lane"], "A")
        blob = json.dumps(payload)
        self.assertNotIn("secret-evidence-text", blob)
        self.assertNotIn("secret-note-text", blob)
        idx1 = json.loads((self.state / "batches.json").read_text())
        alerts1 = idx1.get("alerts") or []
        self.assertEqual(len(alerts1), 1)
        self.assertIsInstance(alerts1[0].get("notified_at"), int)

        # Second run within the cooldown: no re-notify, notified_at carried forward
        self.run_board("index", extra_env={"BOARD_ALERT_WEBHOOK_URL": url})
        self.assertEqual(len(received), 1)
        idx2 = json.loads((self.state / "batches.json").read_text())
        alerts2 = idx2.get("alerts") or []
        self.assertEqual(len(alerts2), 1)
        self.assertEqual(alerts2[0]["notified_at"], alerts1[0]["notified_at"])

    def test_alert_unreachable_webhook_never_fails_board(self):
        self.run_board(
            "init", "--batch", "20261207-0904", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101",
            sid="ses_alert_res",
        )
        self.run_board("A=r", sid="ses_alert_res")
        backdated = int(time.time() * 1000) - 20 * 60 * 1000
        self._backdate_lanes("20261207-0904", at_ms=backdated)
        # Port 1 on loopback refuses connections; board index must still exit 0
        self.run_board(
            "index",
            extra_env={"BOARD_ALERT_WEBHOOK_URL": "http://127.0.0.1:1/hook"},
        )
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = idx.get("alerts") or []
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["reason"], "stuck")

    # ---- EX-IDEA-019: --json read surface + --dry-run previews ----

    def _init_json_batch(self, batch="20261208-1929", sid="ses_lead"):
        self.run_board(
            "init", "--batch", batch, "--repo", "demo-repo", "--base", "main@aaa111",
            "--lanes", "A=EX-IDEA-019; B=EX-IDEA-020", sid=sid,
        )

    def test_show_json_is_single_parseable_object(self):
        self._init_json_batch()
        r = self.run_board("show", "--json", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["command"], "show")
        self.assertEqual(data["batch"], "20261208-1929")
        self.assertEqual(data["lanes"][0]["id"], "A")
        self.assertEqual(data["stats"]["lanes"], 2)
        self.assertEqual(data["stats"]["states"], {"q": 2})
        self.assertEqual(data["stats"]["items"], ["EX-IDEA-019", "EX-IDEA-020"])
        self.assertEqual(data["stats"]["repos"], 1)

    def test_show_json_flag_conflicts(self):
        self._init_json_batch()
        r = self.run_board("show", "--md", "--json", expect=2)
        self.assertIn("mutually exclusive", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("show", "--jsn", expect=2)
        self.assertIn("unknown show flag", r.stderr)
        self.assertEqual(r.stdout, "")
        # Default prose output stays unchanged
        self.assertIn("20261208-1929", self.run_board("show", expect=0).stdout)
        self.assertTrue(
            self.run_board("show", "--md", expect=0).stdout.startswith("| # | Items | State |")
        )

    def test_check_json_conflict_exits_1(self):
        self.run_board(
            "init", "--batch", "b-live", "--repo", "demo-repo",
            "--lanes", "A=BUG-501", sid="ses_one",
        )
        self.run_board(
            "init", "--batch", "b-live-2", "--repo", "demo-repo",
            "--lanes", "A=BUG-501", "--allow-overlap", sid="ses_two",
        )
        r = self.run_board("check", "--json", "--items", "BUG-501", expect=1)
        data = json.loads(r.stdout)
        self.assertIs(data["ok"], False)
        self.assertEqual(
            sorted(entry["batch"] for entry in data["conflicts"]["items"]),
            ["b-live", "b-live-2"],
        )
        self.assertEqual(data["conflicts"]["items"][0]["hits"][0]["item"], "BUG-501")
        self.assertEqual(len(data["active"]), 2)
        self.assertIsInstance(data["alerts"], list)
        # Non-overlapping request is clean and exits 0
        r = self.run_board("check", "--json", "--items", "BUG-999", expect=0)
        data = json.loads(r.stdout)
        self.assertIs(data["ok"], True)
        self.assertEqual(data["conflicts"]["items"], [])

    def test_init_dry_run_writes_nothing(self):
        before = self._gc_snapshot()
        r = self.run_board(
            "init", "--batch", "dry-batch", "--repo", "demo-repo",
            "--lanes", "A=BUG-601", "--dry-run", sid="ses_dry", expect=0,
        )
        self.assertIn("dry-run:", r.stdout)
        self.assertIn("would write:", r.stdout)
        self.assertIn("dry-run: nothing written", r.stdout)
        self.assertFalse((self.state / "dry-batch").exists())
        self.assertFalse((self.state / ".lock").exists())
        self.assertEqual(self._gc_snapshot(), before)

    def test_dry_run_previews_without_writing(self):
        self._init_json_batch()
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        before = self._gc_snapshot()
        status_path = self.state / "20261208-1929" / "status.json"
        status_before = status_path.read_bytes()
        self.run_board("agent", "update", "--batch", "20261208-1929", "--note", "n",
                       "--dry-run", sid="ses_impl")
        self.run_board("pulse", "--batch", "20261208-1929", "step", "--dry-run", sid="ses_impl")
        self.run_board("usage", "--batch", "20261208-1929", "--in", "1", "--out", "1",
                       "--dry-run", sid="ses_impl")
        self.run_board("A=d", "--dry-run", sid="ses_lead")
        self.assertEqual(self._gc_snapshot(), before)
        self.assertEqual(status_path.read_bytes(), status_before)

    def test_mutation_json_requires_dry_run(self):
        r = self.run_board(
            "init", "--batch", "json-batch", "--repo", "demo-repo",
            "--lanes", "A=BUG-701", "--json", expect=2,
        )
        self.assertIn("requires --dry-run", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertFalse((self.state / "json-batch").exists())

    def test_json_dry_run_combination(self):
        r = self.run_board(
            "init", "--batch", "json-dry", "--repo", "demo-repo", "--base", "main@aaa111",
            "--lanes", "A=BUG-801; B=BUG-802", "--dry-run", "--json", expect=0,
        )
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual(data["schema_version"], 1)
        self.assertIs(data["dry_run"], True)
        self.assertIs(data["applied"], False)
        self.assertIn("status.json:json-dry", data["writes"])
        self.assertEqual([lane["id"] for lane in data["plan"]["lanes"]], ["A", "B"])
        self.assertEqual(data["plan"]["items"], ["BUG-801", "BUG-802"])
        self.assertFalse((self.state / "json-dry").exists())

    def test_gc_dry_run_json(self):
        self._gc_fixture()
        before = self._gc_snapshot()
        r = self.run_board("gc", "--older-than", "7", "--dry-run", "--json", expect=0)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual(data["command"], "gc")
        self.assertIs(data["dry_run"], True)
        self.assertEqual(data["plan"]["count"], 1)
        self.assertEqual(data["plan"]["candidates"][0]["batch"], "20261201-1200")
        self.assertIn("archive/20261201-1200.json.gz", data["writes"])
        self.assertEqual(self._gc_snapshot(), before)

    def test_dry_run_keeps_validation_errors(self):
        self._init_json_batch()
        self.run_board("agent", "update", "--state", "r", sid="ses_lead")
        before = self._gc_snapshot()
        r = self.run_board(
            "init", "--batch", "overlap", "--repo", "demo-repo",
            "--lanes", "A=EX-IDEA-019", "--dry-run", expect=2,
        )
        self.assertIn("item overlap", r.stderr)
        self.assertFalse((self.state / "overlap").exists())
        r = self.run_board("retry", "A", "--dry-run", sid="ses_lead", expect=2)
        self.assertIn("only failed", r.stderr)
        self.assertEqual(self._gc_snapshot(), before)

    def test_monitor_tick_records_stuck_alert_for_queued_lanes(self):
        self.run_board(
            "init", "--batch", "20261207-0905", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_tick",
        )
        r = self.run_board(
            "monitor", sid="ses_tick", extra_env={"BOARD_INDEX_REFRESH_MS": "50"},
        )
        url = r.stdout.strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        init_ts = json.loads((self.state / "batches.json").read_text())["ts"]
        old = int(time.time() * 1000) - 40 * 60 * 1000
        # Direct JSON write only: no board command, so no lane write can refresh the index.
        self._backdate_lanes("20261207-0905", at_ms=old)
        idx = {}
        for _ in range(40):
            with urllib.request.urlopen(url + "batches.json") as resp:
                idx = json.loads(resp.read().decode("utf-8"))
            if idx.get("alerts"):
                break
            time.sleep(0.1)
        alerts = idx.get("alerts") or []
        self.assertEqual(
            sorted((a["lane"], a["reason"], a["since"], a["kind"]) for a in alerts),
            [("A", "stuck", old, "team"), ("B", "stuck", old, "team")],
        )
        doc = json.loads((self.state / "20261207-0905" / "status.json").read_text())
        self.assertEqual([(l["state"], l["at"]) for l in doc["lanes"]], [("q", old), ("q", old)])
        self.assertGreater(json.loads((self.state / "batches.json").read_text())["ts"], init_ts)

    def test_index_if_stale_noop_when_fresh(self):
        self.run_board(
            "init", "--batch", "20261207-0906", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101",
            sid="ses_idx_fresh",
        )
        before = (self.state / "batches.json").read_bytes()
        r = self.run_board(
            "index", "--if-stale", extra_env={"BOARD_INDEX_REFRESH_MS": "600000"},
        )
        self.assertIn("nothing written", r.stdout)
        self.assertEqual((self.state / "batches.json").read_bytes(), before)

    def test_index_if_stale_skips_done_batch(self):
        self.run_board(
            "init", "--batch", "20261207-0907", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_idx_done",
        )
        self.run_board("--done", sid="ses_idx_done")
        old = int(time.time() * 1000) - 40 * 60 * 1000
        self._backdate_lanes("20261207-0907", at_ms=old)
        before = (self.state / "batches.json").read_bytes()
        r = self.run_board(
            "index", "--if-stale", extra_env={"BOARD_INDEX_REFRESH_MS": "1"},
        )
        self.assertIn("nothing written", r.stdout)
        idx = json.loads((self.state / "batches.json").read_text())
        self.assertEqual(idx.get("alerts") or [], [])
        self.assertEqual((self.state / "batches.json").read_bytes(), before)

    def test_index_if_stale_rebuilds_without_duplicates(self):
        self.run_board(
            "init", "--batch", "20261207-0908", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101; B=BUG-102",
            sid="ses_idx_dup",
        )
        old = int(time.time() * 1000) - 40 * 60 * 1000
        self._backdate_lanes("20261207-0908", at_ms=old)
        first = self.run_board(
            "index", "--if-stale", extra_env={"BOARD_INDEX_REFRESH_MS": "1"},
        )
        self.assertIn("indexed", first.stdout)
        alerts1 = json.loads((self.state / "batches.json").read_text())["alerts"]
        self.assertEqual(
            sorted((a["lane"], a["reason"], a["since"]) for a in alerts1),
            [("A", "stuck", old), ("B", "stuck", old)],
        )
        self.assertNotIn("notified_at", alerts1[0])
        time.sleep(0.01)
        second = self.run_board(
            "index", "--if-stale", extra_env={"BOARD_INDEX_REFRESH_MS": "1"},
        )
        self.assertIn("indexed", second.stdout)
        alerts2 = json.loads((self.state / "batches.json").read_text())["alerts"]
        self.assertEqual(alerts2, alerts1)

    def test_package_size_ceiling_and_stdlib_only_imports(self):
        pkg_dir = REPO_DIR / "agent_monitor"
        targets = [BOARD_BIN, *sorted(pkg_dir.glob("*.py"))]
        self.assertGreaterEqual(len(targets), 8)
        stdlib = getattr(sys, "stdlib_module_names", None)
        if stdlib is None:  # Python < 3.10
            stdlib_dir = pathlib.Path(sysconfig.get_paths()["stdlib"])
            stdlib = {
                p.stem for p in stdlib_dir.iterdir()
                if p.suffix == ".py" or (p.is_dir() and p.stem.isidentifier())
            }
            stdlib |= set(sys.builtin_module_names)
        allowed = set(stdlib) | {"agent_monitor"}
        for path in targets:
            src = path.read_text(encoding="utf-8")
            lines = src.splitlines()
            self.assertLessEqual(
                len(lines), 500,
                f"{path.relative_to(REPO_DIR)} has {len(lines)} lines (ceiling: 500)",
            )
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, allowed, f"non-stdlib import {alias.name!r} in {path.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    top = (node.module or "").split(".", 1)[0]
                    self.assertIn(top, allowed, f"non-stdlib import {node.module!r} in {path.name}")

    def test_pyproject_toml_metadata_and_force_include(self):
        pyproject = REPO_DIR / "pyproject.toml"
        self.assertTrue(pyproject.is_file(), "pyproject.toml must exist at repo root")
        raw = pyproject.read_text(encoding="utf-8")
        try:
            import tomllib
        except ImportError:  # Python < 3.11
            self.assertIn('build-backend = "hatchling.build"', raw)
            self.assertIn('requires-python = ">=3.9"', raw)
            self.assertIn("dependencies = []", raw)
            self.assertIn('agent-monitor = "agent_monitor.cli:main"', raw)
            self.assertIn('"index.html" = "agent_monitor/_assets/index.html"', raw)
            self.assertIn('"brief.html" = "agent_monitor/_assets/brief.html"', raw)
            self.assertIn('"ui" = "agent_monitor/_assets/ui"', raw)
            return

        data = tomllib.loads(raw)
        bs = data["build-system"]
        self.assertEqual(bs["build-backend"], "hatchling.build")
        self.assertTrue(any("hatchling" in req for req in bs["requires"]))

        proj = data["project"]
        self.assertEqual(proj["name"], "agent-monitor")
        self.assertEqual(proj["requires-python"], ">=3.9")
        self.assertEqual(proj["dependencies"], [])
        self.assertEqual(proj["scripts"], {"agent-monitor": "agent_monitor.cli:main"})

        wheel = data["tool"]["hatch"]["build"]["targets"]["wheel"]
        self.assertEqual(wheel["packages"], ["agent_monitor"])
        fi = wheel["force-include"]
        self.assertEqual(fi["index.html"], "agent_monitor/_assets/index.html")
        self.assertEqual(fi["brief.html"], "agent_monitor/_assets/brief.html")
        self.assertEqual(fi["ui"], "agent_monitor/_assets/ui")

        sdist_inc = set(data["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])
        for req_path in ("/agent_monitor", "/index.html", "/brief.html", "/ui", "/pyproject.toml", "/LICENSE"):
            self.assertIn(req_path, sdist_inc)

    def test_static_asset_path_precedence_and_packaged_serving(self):
        if str(REPO_DIR) not in sys.path:
            sys.path.insert(0, str(REPO_DIR))
        from agent_monitor import server, state

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            pkg_assets = root / "_assets"
            (pkg_assets / "ui").mkdir(parents=True)
            (pkg_assets / "index.html").write_text("<!-- packaged index -->\n", encoding="utf-8")
            (pkg_assets / "brief.html").write_text("<!-- packaged brief -->\n", encoding="utf-8")
            (pkg_assets / "ui" / "board_ui.js").write_text("/* packaged ui */\n", encoding="utf-8")

            serve_root = root / "state"
            serve_root.mkdir()
            (serve_root / "sessions.json").write_text("{}", encoding="utf-8")

            with mock.patch.object(server, "_PKG_ASSETS_DIR", pkg_assets), \
                 mock.patch.object(state, "ROOT", serve_root):
                self.assertEqual(server._static_asset_path("index.html"), pkg_assets / "index.html")
                self.assertEqual(server._static_asset_path("ui/board_ui.js"), pkg_assets / "ui/board_ui.js")
                self.assertEqual(server._static_asset_path("ui/board.css"), state.CODE_DIR / "ui/board.css")

                def _handler(*args, **kwargs):
                    return server.SafeBoardHandler(*args, directory=str(serve_root), **kwargs)

                httpd = server._ReusableThreadingHTTPServer(("127.0.0.1", 0), _handler)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    base = f"http://127.0.0.1:{port}/"
                    with urllib.request.urlopen(base) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("<!-- packaged index -->", resp.read().decode("utf-8"))
                    with urllib.request.urlopen(base + "brief.html") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("<!-- packaged brief -->", resp.read().decode("utf-8"))
                    with urllib.request.urlopen(base + "ui/board_ui.js") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("text/javascript", resp.headers.get("Content-Type", ""))
                        self.assertIn("/* packaged ui */", resp.read().decode("utf-8"))
                    with urllib.request.urlopen(base + "ui/board.css") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("text/css", resp.headers.get("Content-Type", ""))

                    # Local workspace override in state.ROOT still takes precedence
                    (serve_root / "index.html").write_text("<!-- local override -->\n", encoding="utf-8")
                    with urllib.request.urlopen(base) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("<!-- local override -->", resp.read().decode("utf-8"))

                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(base + "ui/nonexistent.js")
                    try:
                        self.assertEqual(ctx.exception.code, 404)
                    finally:
                        ctx.exception.close()

                    for blocked in ("sessions.json", "ui/../sessions.json", "ui/.env"):
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(base + blocked)
                        try:
                            self.assertEqual(ctx.exception.code, 403)
                        finally:
                            ctx.exception.close()
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    t.join(timeout=2)

    def test_resolve_root_console_script_and_symlink_precedence(self):
        if str(REPO_DIR) not in sys.path:
            sys.path.insert(0, str(REPO_DIR))
        from agent_monitor import state

        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_MONITOR_DIR", "BOARD_DIR")
        }
        nested = self.ws / "sub" / "deep"
        nested.mkdir(parents=True)

        with mock.patch.dict(os.environ, clean_env, clear=True):
            # Installed console script finds ancestor .team-status/ from cwd
            with mock.patch.object(sys, "argv", ["/tmp/fake-venv/bin/agent-monitor"]), \
                 mock.patch.object(pathlib.Path, "cwd", return_value=nested):
                resolved = state._resolve_root(invoked_file=None)
                self.assertEqual(resolved, self.state.resolve())
                self.assertNotIn("fake-venv", str(resolved))

            # Fallback without any ancestor .team-status/ uses <cwd>/.team-status, never venv/bin
            with tempfile.TemporaryDirectory() as isolated_td:
                isolated = pathlib.Path(isolated_td) / "fresh"
                isolated.mkdir()
                has_ancestor = any((p / ".team-status").is_dir() for p in (isolated, *isolated.parents))
                if not has_ancestor:
                    with mock.patch.object(sys, "argv", ["/tmp/fake-venv/bin/agent-monitor"]), \
                         mock.patch.object(pathlib.Path, "cwd", return_value=isolated):
                        fallback = state._resolve_root(invoked_file=None)
                        self.assertEqual(fallback, (isolated / ".team-status").resolve())
                        self.assertNotIn("fake-venv", str(fallback))

            # Symlinked console script inside .team-status/board resolves that .team-status/
            with mock.patch.object(sys, "argv", [str(self.state / "board")]), \
                 mock.patch.object(pathlib.Path, "cwd", return_value=pathlib.Path("/")):
                self.assertEqual(state._resolve_root(invoked_file=None), self.state)

            # Direct board shim symlink preserves symlink parent
            self.assertEqual(state._resolve_root(invoked_file=str(self.state / "board")), self.state)

        # AGENT_MONITOR_DIR overrides everything
        explicit = self.ws / "explicit-state"
        with mock.patch.dict(os.environ, {**clean_env, "AGENT_MONITOR_DIR": str(explicit)}, clear=True), \
             mock.patch.object(sys, "argv", ["/tmp/fake-venv/bin/agent-monitor"]):
            self.assertEqual(state._resolve_root(invoked_file=None), explicit.resolve())

    def test_ensure_server_command_selection_and_board_pid_matching(self):
        if str(REPO_DIR) not in sys.path:
            sys.path.insert(0, str(REPO_DIR))
        from agent_monitor import server, state

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_state = root / ".team-status"
            fake_state.mkdir()
            wheel_site_packages = root / "site-packages"
            wheel_site_packages.mkdir()

            spawned = []
            listening = {"ready": False}

            class _FakeSocket:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def settimeout(self, _t):
                    pass

                def connect_ex(self, _addr):
                    return 0 if listening["ready"] else 1

            def _fake_popen(cmd, **_kwargs):
                spawned.append(cmd)
                listening["ready"] = True
                return mock.MagicMock()

            # Wheel layout (no repo-root board script): spawns `-m agent_monitor _httpd`
            with mock.patch.object(state, "ROOT", fake_state), \
                 mock.patch.object(state, "CODE_DIR", wheel_site_packages), \
                 mock.patch.object(server, "ensure_links"), \
                 mock.patch.object(server.socket, "socket", side_effect=_FakeSocket), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen):
                port = server._ensure_server()
                self.assertEqual(spawned[-1], [sys.executable, "-m", "agent_monitor", "_httpd", str(port)])

            # Repo/editable layout (board script exists): spawns `board _httpd`
            (wheel_site_packages / "board").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            listening["ready"] = False
            with mock.patch.object(state, "ROOT", fake_state), \
                 mock.patch.object(state, "CODE_DIR", wheel_site_packages), \
                 mock.patch.object(server, "ensure_links"), \
                 mock.patch.object(server.socket, "socket", side_effect=_FakeSocket), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen):
                port = server._ensure_server()
                self.assertEqual(
                    spawned[-1],
                    [sys.executable, str(wheel_site_packages / "board"), "_httpd", str(port)],
                )

        # _is_board_pid matches `-m agent_monitor _httpd` and rejects unrelated commands
        fake_proc = mock.MagicMock()
        fake_proc.exists.return_value = True
        fake_proc.read_bytes.return_value = b"/tmp/venv/bin/python3\x00-m\x00agent_monitor\x00_httpd\x008765\x00"
        with mock.patch.object(server.pathlib, "Path", return_value=fake_proc):
            self.assertTrue(server._is_board_pid(99999))

        fake_proc.read_bytes.return_value = b"/usr/bin/python3\x00-m\x00http.server\x008000\x00"
        with mock.patch.object(server.pathlib, "Path", return_value=fake_proc):
            self.assertFalse(server._is_board_pid(99999))

    def test_ensure_server_configured_ports_and_port_arg(self):
        if str(REPO_DIR) not in sys.path:
            sys.path.insert(0, str(REPO_DIR))
        from agent_monitor import server, state

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            code_dir = root / "code"
            code_dir.mkdir()
            spawned = []
            busy = set()

            class _FakeSocket:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def settimeout(self, _t):
                    pass

                def connect_ex(self, addr):
                    return 0 if addr[1] in busy else 1

            def _fake_popen(cmd, **_kwargs):
                spawned.append(cmd)
                busy.add(int(cmd[-1]))
                return mock.MagicMock()

            def _env(env_ports):
                env = {k: v for k, v in os.environ.items() if k != "AGENT_MONITOR_PORTS"}
                if env_ports is not None:
                    env["AGENT_MONITOR_PORTS"] = env_ports
                return env

            def _run(root_name, env_ports, port_file=None, busy_ports=(), request_port=None):
                sroot = root / root_name
                sroot.mkdir()
                if port_file is not None:
                    (sroot / "port").write_text(f"{port_file}\n")
                busy.clear()
                busy.update(busy_ports)
                spawned.clear()
                with mock.patch.dict(os.environ, _env(env_ports), clear=True), \
                     mock.patch.object(state, "ROOT", sroot), \
                     mock.patch.object(state, "CODE_DIR", code_dir), \
                     mock.patch.object(server, "ensure_links"), \
                     mock.patch.object(server.socket, "socket", side_effect=_FakeSocket), \
                     mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen):
                    return server._ensure_server(request_port=request_port), sroot

            def _run_die(root_name, env_ports, busy_ports=(), request_port=None):
                sroot = root / root_name
                sroot.mkdir()
                busy.clear()
                busy.update(busy_ports)
                spawned.clear()
                buf = io.StringIO()
                with mock.patch.dict(os.environ, _env(env_ports), clear=True), \
                     mock.patch.object(state, "ROOT", sroot), \
                     mock.patch.object(state, "CODE_DIR", code_dir), \
                     mock.patch.object(server, "ensure_links"), \
                     mock.patch.object(server.socket, "socket", side_effect=_FakeSocket), \
                     mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen), \
                     mock.patch.object(sys, "stderr", buf):
                    with self.assertRaises(SystemExit) as cm:
                        server._ensure_server(request_port=request_port)
                return cm.exception.code, buf.getvalue(), list(spawned)

            # Parser accepts single ports, comma lists, and inclusive ranges.
            with mock.patch.dict(os.environ, _env(None), clear=True):
                self.assertEqual(server._configured_ports(), (list(range(8765, 8776)), "8765-8775"))
            with mock.patch.dict(os.environ, _env("9000"), clear=True):
                self.assertEqual(server._configured_ports(), ([9000], "9000"))
            with mock.patch.dict(os.environ, _env("9000, 9100"), clear=True):
                self.assertEqual(server._configured_ports(), ([9000, 9100], "9000, 9100"))
            with mock.patch.dict(os.environ, _env("9000-9002"), clear=True):
                self.assertEqual(server._configured_ports(), ([9000, 9001, 9002], "9000-9002"))

            # Malformed/out-of-range/descending specs die with exit 2 before spawning.
            for i, bad in enumerate(
                ("", "abc", "0", "70000", "9000-", "-5", "9010-9000", "9000,,9100", "9000-abc", "9000-70000")
            ):
                code, err, procs = _run_die(f"bad{i}", bad)
                self.assertEqual(code, 2, bad)
                self.assertIn("invalid AGENT_MONITOR_PORTS", err, bad)
                self.assertEqual(procs, [], bad)

            # Fresh search uses the configured set and writes the port file.
            port, sroot = _run("single", "9000")
            self.assertEqual(port, 9000)
            self.assertEqual(spawned[-1][-1], "9000")
            self.assertEqual((sroot / "port").read_text().strip(), "9000")

            port, _ = _run("list", "9000,9100", busy_ports=(9000,))
            self.assertEqual(port, 9100)
            self.assertEqual(spawned[-1][-1], "9100")

            # port-file reuse only applies inside the configured set.
            port, _ = _run("reuse", "9000,9100", port_file=9100, busy_ports=(9100,))
            self.assertEqual(port, 9100)
            self.assertEqual(spawned, [])

            port, _ = _run("stale", "9000,9100", port_file=9999, busy_ports=(9999,))
            self.assertEqual(port, 9000)
            self.assertEqual(spawned[-1][-1], "9000")

            # --port inside the configured set is honoured; outside it dies.
            port, sroot = _run("req", "9000-9010", request_port=9005)
            self.assertEqual(port, 9005)
            self.assertEqual(spawned[-1][-1], "9005")
            self.assertEqual((sroot / "port").read_text().strip(), "9005")

            code, err, procs = _run_die("reqbad", "9000-9010", request_port=9200)
            self.assertEqual(code, 2)
            self.assertIn("--port 9200 not in configured ports 9000-9010", err)
            self.assertEqual(procs, [])
            code, err, procs = _run_die("reqint", "9000-9010", request_port="abc")
            self.assertEqual(code, 2)
            self.assertIn("--port needs an integer", err)
            self.assertEqual(procs, [])

            # Default range retains the historical failure message.
            code, err, procs = _run_die("nofree", None, busy_ports=range(8765, 8776))
            self.assertEqual(code, 2)
            self.assertIn("no free port in 8765-8775", err)
            self.assertEqual(procs, [])

            # Argument extraction and serve/monitor wiring.
            self.assertEqual(server._parse_port_arg(["--port", "9000", "b"]), ("9000", ["b"]))
            self.assertEqual(server._parse_port_arg(["b", "--port=9000"]), ("9000", ["b"]))
            self.assertEqual(server._parse_port_arg([]), (None, []))
            with mock.patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    server._parse_port_arg(["--port"])

            def _serve_patches(sroot):
                return (
                    mock.patch.dict(os.environ, _env("9000-9010"), clear=True),
                    mock.patch.object(state, "ROOT", sroot),
                    mock.patch.object(state, "CODE_DIR", code_dir),
                    mock.patch.object(server, "ensure_links"),
                    mock.patch.object(server.socket, "socket", side_effect=_FakeSocket),
                    mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen),
                )

            sroot = root / "serve"
            sroot.mkdir()
            busy.clear()
            spawned.clear()
            serve_patches = _serve_patches(sroot)
            with serve_patches[0], serve_patches[1], serve_patches[2], \
                 serve_patches[3], serve_patches[4], serve_patches[5], \
                 mock.patch.object(state, "current_batch", return_value="b1"), \
                 mock.patch.object(sys, "stdout", io.StringIO()) as out:
                server.cmd_serve(["--port", "9005"])
            self.assertIn("http://127.0.0.1:9005/?batch=b1", out.getvalue())

            sroot = root / "monitor"
            sroot.mkdir()
            busy.clear()
            spawned.clear()
            with mock.patch.dict(os.environ, _env("9000-9010"), clear=True), \
                 mock.patch.object(state, "ROOT", sroot), \
                 mock.patch.object(state, "CODE_DIR", code_dir), \
                 mock.patch.object(server, "ensure_links"), \
                 mock.patch.object(server.socket, "socket", side_effect=_FakeSocket), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=_fake_popen), \
                 mock.patch.object(state, "lock"), \
                 mock.patch.object(state, "rebuild_index"), \
                 mock.patch.object(sys, "stdout", io.StringIO()) as out:
                server.cmd_monitor(["--port", "9005"])
            self.assertIn("http://127.0.0.1:9005/", out.getvalue())

    def _make_git_repo(self):
        repo = self.ws / "repo"
        repo.mkdir()

        def git(*args):
            r = subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, f"git {args}: {r.stderr}")
            return r.stdout.strip()

        git("init", "-b", "main")
        (repo / "f.txt").write_text("one\n", encoding="utf-8")
        git("add", "f.txt")
        git("commit", "-m", "one")
        return repo

    def _git_head(self, repo):
        r = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_verify_base_ok_records_evidence(self):
        repo = self._make_git_repo()
        sha = self._git_head(repo)
        self.run_board(
            "init", "--batch", "B", "--repo", "R", "--base", f"main@{sha}",
            "--lanes", "A=TH-1", sid="ses_lead_1",
        )
        self.run_board(
            "A=d", "--evidence", "A", sha, "--worktree", "A", str(repo), sid="ses_lead_1",
        )
        r = self.run_board("verify-base", "B", sid="ses_lead_1")
        self.assertIn("VERIFY: A ok", r.stdout)
        self.assertIn("VERIFY: 1 ok, 0 moved, 0 unknown", r.stdout)
        doc = json.loads((self.state / "B" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(lane["state"], "d")
        self.assertEqual(lane["verify"]["result"], "ok")
        self.assertEqual(lane["verify"]["branch"], "main")
        self.assertEqual(lane["verify"]["pinned"], sha)
        self.assertEqual(lane["verify"]["base_tip"], sha)
        self.assertTrue(any(h.get("kind") == "verify" for h in lane["history"]))

    def test_verify_base_moved_is_advisory(self):
        repo = self._make_git_repo()
        sha = self._git_head(repo)
        self.run_board(
            "init", "--batch", "B", "--repo", "R", "--base", f"main@{sha}",
            "--lanes", "A=TH-1", sid="ses_lead_1",
        )
        self.run_board(
            "A=d", "--evidence", "A", sha, "--worktree", "A", str(repo), sid="ses_lead_1",
        )
        (repo / "f.txt").write_text("two\n", encoding="utf-8")
        r = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com",
             "add", "f.txt"],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com",
             "commit", "-m", "two"],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        res = self.run_board("verify-base", "B", sid="ses_lead_1")
        self.assertIn("WARN", res.stdout)
        self.assertIn("moved", res.stdout)
        doc = json.loads((self.state / "B" / "status.json").read_text())
        lane = doc["lanes"][0]
        self.assertEqual(lane["state"], "d")
        self.assertEqual(lane["verify"]["result"], "moved")

    def test_verify_base_lane_and_unknown(self):
        repo = self._make_git_repo()
        sha = self._git_head(repo)
        self.run_board(
            "init", "--batch", "B", "--repo", "R", "--base", f"main@{sha}",
            "--lanes", "A=TH-1; C=TH-2", sid="ses_lead_1",
        )
        self.run_board(
            "A=d", "--evidence", "A", sha, "--worktree", "A", str(repo), sid="ses_lead_1",
        )
        r = self.run_board("verify-base", "B", "--lane", "A", sid="ses_lead_1")
        self.assertIn("VERIFY: 1 ok, 0 moved, 0 unknown", r.stdout)
        r = self.run_board("verify-base", "B", "--lane", "C", sid="ses_lead_1")
        self.assertEqual(r.returncode, 0)
        self.assertIn("VERIFY: C unknown", r.stdout)
        self.assertIn("VERIFY: 0 ok, 0 moved, 1 unknown", r.stdout)
        doc = json.loads((self.state / "B" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        self.assertEqual(lanes["C"]["state"], "q")
        self.assertEqual(lanes["C"]["verify"]["result"], "unknown")
        self.assertEqual(lanes["C"]["verify"]["reason"], "repo path unresolved")

    def test_verify_base_missing_batch_dies(self):
        r = self.run_board("verify-base", "NOPE", expect=2)
        self.assertIn("no board at", r.stderr)
        self.run_board("verify-base", expect=2)

    def test_verify_base_no_ready_lanes(self):
        self.run_board(
            "init", "--batch", "B", "--repo", "R", "--base", "main@aaa111",
            "--lanes", "A=TH-1", sid="ses_lead_1",
        )
        r = self.run_board("verify-base", "B", sid="ses_lead_1")
        self.assertIn("no lanes ready to merge", r.stdout)

    def test_doctor_clean_workspace_exits_0(self):
        self.run_board(
            "init", "--batch", "20261207-1300", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101", sid="ses_doc_clean",
        )
        idx_before = (self.state / "batches.json").stat().st_mtime_ns
        r = self.run_board("doctor")
        self.assertIn("doctor: 0 error(s), 0 warning(s)", r.stdout)
        # Doctor is strictly read-only: the index must not be touched
        self.assertEqual((self.state / "batches.json").stat().st_mtime_ns, idx_before)
        payload = json.loads(self.run_board("doctor", "--json").stdout)
        self.assertEqual(payload["counts"], {"error": 0, "warning": 0})
        self.assertEqual(payload["findings"], [])
        self.assertIsInstance(payload["ts"], int)

    def test_doctor_unknown_flag_exits_2(self):
        r = self.run_board("doctor", "--jsonn", expect=2)
        self.assertIn("unknown doctor flag", r.stderr)

    def test_doctor_dangling_session_warning(self):
        (self.state / "sessions.json").write_text(json.dumps({"ses_x": "no-such-batch"}))
        r = self.run_board("doctor")
        self.assertIn("dangling-session", r.stdout)
        self.assertIn("doctor: 0 error(s), 1 warning(s)", r.stdout)
        payload = json.loads(self.run_board("doctor", "--json").stdout)
        self.assertEqual(payload["counts"], {"error": 0, "warning": 1})
        self.assertEqual([f["check"] for f in payload["findings"]], ["dangling-session"])
        finding = payload["findings"][0]
        self.assertEqual(finding["severity"], "warning")
        self.assertEqual(finding["batch"], "no-such-batch")

    def test_doctor_missing_worktree_error(self):
        self.run_board(
            "init", "--batch", "20261207-1301", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=BUG-101", sid="ses_doc_wt",
        )
        sp = self.state / "20261207-1301" / "status.json"
        doc = json.loads(sp.read_text())
        doc["lanes"][0]["worktree"] = str(self.ws / "gone-worktree")
        sp.write_text(json.dumps(doc))
        r = self.run_board("doctor", expect=1)
        self.assertIn("missing-path", r.stdout)
        self.assertIn("20261207-1301", r.stdout)
        self.assertIn("doctor: 1 error(s), 0 warning(s)", r.stdout)
        payload = json.loads(self.run_board("doctor", "--json", expect=1).stdout)
        self.assertEqual(payload["counts"], {"error": 1, "warning": 0})
        finding = payload["findings"][0]
        self.assertEqual((finding["check"], finding["batch"], finding["lane"]),
                         ("missing-path", "20261207-1301", "A"))

    def test_doctor_broken_symlink_error(self):
        (self.state / "briefs").symlink_to(self.ws / "missing-briefs-target")
        r = self.run_board("doctor", expect=1)
        self.assertIn("broken-link", r.stdout)
        payload = json.loads(self.run_board("doctor", "--json", expect=1).stdout)
        self.assertEqual(payload["counts"], {"error": 1, "warning": 0})
        self.assertEqual(payload["findings"][0]["check"], "broken-link")

    def test_doctor_malformed_status_doc_error(self):
        (self.state / "20261207-1302").mkdir()
        (self.state / "20261207-1302" / "status.json").write_text("{")
        (self.state / "20261207-1303").mkdir()  # orphan dir, no status.json
        r = self.run_board("doctor", expect=1)
        self.assertIn("malformed-status", r.stdout)
        self.assertIn("orphan-batch", r.stdout)
        self.assertIn("doctor: 1 error(s), 1 warning(s)", r.stdout)
        payload = json.loads(self.run_board("doctor", "--json", expect=1).stdout)
        self.assertEqual(payload["counts"], {"error": 1, "warning": 1})
        by_sev = {f["severity"]: f["check"] for f in payload["findings"]}
        self.assertEqual(by_sev, {"error": "malformed-status", "warning": "orphan-batch"})


    # ---- EX-IDEA-016: board digest ----

    def _digest_fixture(self):
        self.run_board(
            "init", "--batch", "20261208-1929", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-019; B=EX-IDEA-020",
            sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        self.run_board("--decision", "use modes.extract", "--lane", "A", sid="ses_lead")
        self.run_board("pulse", "--batch", "20261208-1929", "--lane", "A", "step one",
                       sid="ses_impl")

    def test_digest_standup_shape(self):
        self._digest_fixture()
        out = self.run_board("digest", "--since", "1h", sid="ses_lead").stdout
        self.assertTrue(out.startswith("# Standup "), out)
        self.assertIn("## 20261208-1929 | team |", out)
        self.assertIn("- **A** EX-IDEA-019 | implementing ", out)
        self.assertIn("- **B** EX-IDEA-020 | queued ", out)
        self.assertIn("q -> r", out)
        self.assertIn("decision: use modes.extract", out)
        self.assertIn("pulse x1 (", out)
        self.assertIn("- decision [", out)

    def test_digest_json_contract(self):
        self._digest_fixture()
        r = self.run_board("digest", "--json", "--since", "1h", sid="ses_lead")
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["command"], "digest")
        self.assertEqual(data["format"], "standup")
        self.assertIsInstance(data["now"], int)
        self.assertIsInstance(data["since"], int)
        self.assertIsInstance(data["until"], int)
        self.assertEqual(data["since_arg"], "1h")
        self.assertEqual(data["batch_filter"], "")
        for key in ("batches", "lanes", "events", "decisions", "notes", "tokens"):
            self.assertIn(key, data["counts"])
        batch = data["batches"][0]
        self.assertEqual(batch["batch"], "20261208-1929")
        self.assertEqual([lane["id"] for lane in batch["lanes"]], ["A", "B"])
        events = batch["lanes"][0]["events"]
        ats = [event["at"] for event in events]
        self.assertEqual(ats, sorted(ats, reverse=True))
        pulse = [event for event in events if event["kind"] == "pulse"][0]
        self.assertEqual(pulse["count"], 1)
        self.assertIn("first_at", pulse)
        self.assertIsNone(pulse["duration_ms"])
        self.assertIsInstance(batch["decisions"][0]["at"], int)
        self.assertEqual(batch["decisions"][0]["text"], "use modes.extract")

    def test_digest_retro_shape(self):
        empty = self.run_board("digest", "--since", "1h").stdout
        self.assertIn("_No activity in this window._", empty)
        self.run_board(
            "init", "--batch", "20261208-1929", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-019", sid="ses_lead",
        )
        out = self.run_board("digest", "--format", "retro", "--since", "7d").stdout
        self.assertTrue(out.startswith("# Retro "), out)
        for section in ("## Summary", "## Shipped", "## Failed", "## Decisions",
                        "## Still open", "## Notes"):
            self.assertIn(section, out)
        self.assertIn("## Shipped\n- none", out)
        self.assertIn("## Failed\n- none", out)
        self.assertIn("## Decisions\n- none", out)
        self.assertIn("## Notes\n- none", out)
        self.assertIn("20261208-1929", out)

    def test_digest_is_read_only(self):
        self._digest_fixture()
        lock = self.state / ".lock"
        if lock.exists():
            lock.unlink()
        before = self._gc_snapshot()
        tracked = ["batches.json", "20261208-1929/status.json", "sessions.json", "current"]
        mtimes = {rel: (self.state / rel).stat().st_mtime_ns
                  for rel in tracked if (self.state / rel).exists()}
        self.run_board("digest", "--since", "1h")
        self.run_board("digest", "--json", "--since", "1h")
        self.run_board("digest", "--format", "retro", "--since", "7d")
        self.assertEqual(self._gc_snapshot(), before)
        for rel, stamp in mtimes.items():
            self.assertEqual((self.state / rel).stat().st_mtime_ns, stamp, rel)
        self.assertFalse(lock.exists())

    def test_digest_window_filter(self):
        self.run_board(
            "init", "--batch", "20261208-1929", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-019", sid="ses_lead",
        )
        sp = self.state / "20261208-1929" / "status.json"
        doc = json.loads(sp.read_text())
        now = int(time.time() * 1000)

        def iso(ms):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000))

        lane = doc["lanes"][0]
        lane["state"] = "r"
        lane["history"] = [
            {"at": now - 7200000, "t": iso(now - 7200000)[11:], "kind": "init", "state": "q"},
            {"at": now - 3600000, "t": iso(now - 3600000)[11:], "from": "q", "state": "b"},
            {"at": now - 1000, "t": iso(now - 1000)[11:], "from": "b", "state": "r"},
        ]
        sp.write_text(json.dumps(doc))

        def event_ats(*args):
            data = json.loads(self.run_board("digest", "--json", *args).stdout)
            return [event["at"] for event in data["batches"][0]["lanes"][0]["events"]]

        ats = event_ats("--since", iso(now - 3600000), "--until", iso(now + 60))
        self.assertEqual(ats, [now - 1000, now - 3600000])
        ats = event_ats("--since", "7d", "--until", iso(now - 500000))
        self.assertEqual(ats, [now - 3600000, now - 7200000])
        self.assertNotIn(now - 1000, ats)

    def test_digest_flag_errors(self):
        r = self.run_board("digest", "--since", "24x", expect=2)
        self.assertIn("needs a duration", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("digest", "--since", "1h", "--until", "2020-01-01", expect=2)
        self.assertIn("--until must be after --since", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("digest", "--format", "tldr", expect=2)
        self.assertIn("unknown --format", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("digest", "--nope", expect=2)
        self.assertIn("unknown digest flag", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_digest_all_includes_done_batches(self):
        self.run_board(
            "init", "--batch", "20261208-1929", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-019", sid="ses_lead",
        )
        self.run_board("--done", sid="ses_lead")
        data = json.loads(self.run_board("digest", "--json", "--since", "1h").stdout)
        self.assertEqual(data["batches"], [])
        data = json.loads(self.run_board("digest", "--json", "--since", "1h", "--all").stdout)
        self.assertEqual([batch["batch"] for batch in data["batches"]], ["20261208-1929"])
        self.assertIs(data["batches"][0]["done"], True)
        self.assertIs(data["all"], True)

    def test_digest_batch_filter(self):
        self.run_board(
            "init", "--batch", "b-one", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-019", sid="ses_one",
        )
        self.run_board(
            "init", "--batch", "b-two", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-020", sid="ses_two",
        )
        data = json.loads(
            self.run_board("--batch", "b-one", "digest", "--json", "--since", "1h").stdout
        )
        self.assertEqual([batch["batch"] for batch in data["batches"]], ["b-one"])
        self.assertEqual(data["batch_filter"], "b-one")
        data = json.loads(
            self.run_board("digest", "--json", "--since", "1h", "--batch", "b-two").stdout
        )
        self.assertEqual([batch["batch"] for batch in data["batches"]], ["b-two"])
        r = self.run_board("--batch", "nope", "digest", expect=2)
        self.assertIn("unknown batch", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_reviewing_state_aliases_and_liveness(self):
        self.run_board(
            "init", "--batch", "20261208-2100", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-039", sid="ses_review",
        )
        self.run_board("A=reviewing", sid="ses_review")
        doc = json.loads((self.state / "20261208-2100" / "status.json").read_text())
        self.assertEqual(doc["lanes"][0]["state"], "a")

        self.run_board("A=audit", sid="ses_review")
        self.assertEqual(
            json.loads((self.state / "20261208-2100" / "status.json").read_text())["lanes"][0]["state"],
            "a",
        )

        self.run_board("A=review", sid="ses_review")
        self.assertEqual(
            json.loads((self.state / "20261208-2100" / "status.json").read_text())["lanes"][0]["state"],
            "a",
        )
        self.assertIn("reviewing", self.run_board("show", "--md", sid="ses_review").stdout)

        # The index reflects the new state and `a` stays non-terminal: a stale
        # reviewing lane must still raise a stuck alert.
        self.run_board("index", sid="ses_review")
        idx = json.loads((self.state / "batches.json").read_text())
        row = next(r for r in idx["batches"] if r["batch"] == "20261208-2100")
        self.assertEqual(row["states"], {"a": 1})
        self._backdate_lanes(
            "20261208-2100", at_ms=int(time.time() * 1000) - 20 * 60 * 1000,
        )
        self.run_board("index", sid="ses_review")
        idx = json.loads((self.state / "batches.json").read_text())
        alerts = [a for a in idx.get("alerts") or [] if a["lane"] == "A"]
        self.assertEqual([a["reason"] for a in alerts], ["stuck"])

        # `rev` keeps its `v` meaning; only review aliases move to `a`.
        self.run_board("A=rev", sid="ses_review")
        self.assertEqual(
            json.loads((self.state / "20261208-2100" / "status.json").read_text())["lanes"][0]["state"],
            "v",
        )

        r = self.run_board("A=nope", sid="ses_review", expect=2)
        self.assertIn("use q b w r a v d x e", r.stderr)


    def test_structured_events_type_actor_and_duration(self):
        self.run_board(
            "init", "--batch", "20261208-events", "--repo", "app",
            "--lanes", "A=BUG-501", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_child", sid="ses_lead")
        self.run_board("pulse", "working on it", sid="ses_child")
        self.run_board("A=d:abc1234", sid="ses_lead")

        doc = json.loads((self.state / "20261208-events" / "status.json").read_text())
        hist = doc["lanes"][0]["history"]
        self.assertEqual(
            [ev.get("type") for ev in hist],
            ["init", "transition", "pulse", "transition"],
        )
        self.assertEqual(hist[0]["kind"], "init")
        self.assertEqual(hist[0]["actor"], "lead")
        self.assertNotIn("duration_ms", hist[0])
        self.assertEqual(hist[1]["actor"], "ses_lead")
        self.assertEqual((hist[1]["from"], hist[1]["state"]), ("q", "r"))
        self.assertEqual(hist[2]["actor"], "ses_child")
        # transition duration anchors on the last non-pulse event, not the pulse
        self.assertEqual(hist[3]["duration_ms"], hist[3]["at"] - hist[1]["at"])
        self.assertEqual(hist[2]["duration_ms"], hist[2]["at"] - hist[1]["at"])
        self.assertEqual((hist[3]["from"], hist[3]["state"]), ("r", "d"))

    def test_pulse_dedup_recomputes_duration_and_at(self):
        self.run_board(
            "init", "--batch", "20261208-dedup", "--repo", "app",
            "--lanes", "A=BUG-502", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_child", sid="ses_lead")
        self.run_board("pulse", "same activity", sid="ses_child")
        doc = json.loads((self.state / "20261208-dedup" / "status.json").read_text())
        first = [ev for ev in doc["lanes"][0]["history"] if ev.get("kind") == "pulse"][0]
        time.sleep(0.02)
        self.run_board("pulse", "same activity", sid="ses_child")

        doc = json.loads((self.state / "20261208-dedup" / "status.json").read_text())
        hist = doc["lanes"][0]["history"]
        pulses = [ev for ev in hist if ev.get("kind") == "pulse"]
        self.assertEqual(len(pulses), 1)
        anchor = hist[1]
        self.assertGreater(pulses[0]["at"], first["at"])
        self.assertEqual(pulses[0]["duration_ms"], pulses[0]["at"] - anchor["at"])

    def test_legacy_history_events_are_not_rewritten(self):
        self.run_board(
            "init", "--batch", "20261208-legacy", "--repo", "app",
            "--lanes", "A=BUG-503", sid="ses_lead",
        )
        path = self.state / "20261208-legacy" / "status.json"
        doc = json.loads(path.read_text())
        legacy = [
            {"at": 1, "t": "10:00:00", "kind": "init", "state": "q"},
            {"at": 2, "t": "10:00:01", "state": "r", "from": "q"},
        ]
        doc["lanes"][0]["history"] = [dict(ev) for ev in legacy]
        path.write_text(json.dumps(doc, indent=1) + "\n")

        self.run_board("A=d", sid="ses_lead")
        hist = json.loads(path.read_text())["lanes"][0]["history"]
        self.assertEqual(hist[0], legacy[0])
        self.assertEqual(hist[1], legacy[1])
        self.assertEqual(hist[-1]["type"], "transition")
        self.assertIn("actor", hist[-1])

    def test_retry_verify_and_budget_events_carry_structured_fields(self):
        self.run_board(
            "register", "--kind", "agent", "--repo", "app", "--base", "main@abc123",
            "--items", "BUG-504", "--id", "20261208-writers", sid="ses_impl",
        )
        self.run_board(
            "agent", "fail", "--batch", "20261208-writers", "--note", "boom", sid="ses_impl",
        )
        self.run_board(
            "retry", "A", "--batch", "20261208-writers", "--note", "resolved", sid="ses_impl",
        )
        path = self.state / "20261208-writers" / "status.json"
        lane = json.loads(path.read_text())["lanes"][0]
        retry_ev = lane["history"][-1]
        self.assertEqual(
            (retry_ev["kind"], retry_ev["type"], retry_ev["state"], retry_ev["from"]),
            ("retry", "retry", "q", "x"),
        )
        self.assertEqual(retry_ev["note"], "resolved")
        self.assertEqual(retry_ev["session"], "ses_impl")
        self.assertEqual(retry_ev["actor"], "ses_impl")
        self.assertIn("duration_ms", retry_ev)
        self.assertEqual(lane["history"][0]["actor"], "ses_impl")

        self.run_board(
            "verify-base", "20261208-writers", "--lane", "A", sid="ses_impl",
        )
        lane = json.loads(path.read_text())["lanes"][0]
        verify_ev = lane["history"][-1]
        self.assertEqual(
            (verify_ev["kind"], verify_ev["type"], verify_ev["result"]),
            ("verify", "verify", "unknown"),
        )
        self.assertEqual(verify_ev["actor"], "lead")

        self.run_board(
            "init", "--batch", "20261208-budget-ev", "--repo", "app",
            "--lanes", "A=BUG-505", "--budget", "100", sid="ses_lead",
        )
        self.run_board("A=r", "--session", "A", "ses_budget", sid="ses_lead")
        self.run_board("pulse", "--tokens-in", "200", "over budget", sid="ses_budget")
        lane = json.loads((self.state / "20261208-budget-ev" / "status.json").read_text())["lanes"][0]
        budget_ev = [ev for ev in lane["history"] if ev.get("kind") == "budget"][-1]
        self.assertEqual((budget_ev["type"], budget_ev["kind"]), ("budget", "budget"))
        self.assertEqual(budget_ev["actor"], "ses_budget")
        self.assertIn("duration_ms", budget_ev)


    def test_init_batch_wide_metadata_defaults_and_index_rollup(self):
        self.run_board(
            "init", "--batch", "20261208-meta-init", "--repo", "app", "--base", "main@aaa111",
            "--lanes", "A=BUG-601; B=BUG-602", "--priority", "P1", "--estimate", "2H",
            "--tags", "UI, cli,ui", "--owner", "Alice", "--merge-status", "VERIFIED",
            sid="ses_lead",
        )
        doc = json.loads((self.state / "20261208-meta-init" / "status.json").read_text())
        self.assertEqual(len(doc["lanes"]), 2)
        for lane in doc["lanes"]:
            self.assertEqual(lane["priority"], "p1")
            self.assertEqual(lane["estimate"], "2h")
            self.assertEqual(lane["tags"], ["ui", "cli"])
            self.assertEqual(lane["owner"], "alice")
            self.assertEqual(lane["merge_status"], "verified")
        row = [r for r in json.loads((self.state / "batches.json").read_text())["batches"]
               if r["batch"] == "20261208-meta-init"][0]
        self.assertEqual(row["meta"], {
            "priorities": ["p1"],
            "tags": ["cli", "ui"],
            "owners": ["alice"],
            "merge_status": {"verified": 2},
        })

    def test_created_stamp_is_immutable_and_indexed(self):
        self.run_board(
            "init", "--batch", "20261208-1000", "--repo", "app",
            "--lanes", "A=BUG-611", sid="ses_created",
        )
        path = self.state / "20261208-1000" / "status.json"
        created = json.loads(path.read_text())["created"]
        self.assertIsInstance(created, int)
        self.assertGreater(created, 0)
        time.sleep(0.01)
        self.run_board("--state", "A", "r", sid="ses_created")
        doc = json.loads(path.read_text())
        self.assertEqual(doc["created"], created, "created must not move on later writes")
        row = {r["batch"]: r for r in
               json.loads((self.state / "batches.json").read_text())["batches"]}["20261208-1000"]
        self.assertEqual(row["created"], created)
        self.assertEqual(row["ts"], doc["ts"])

    def test_created_survives_force_reinit(self):
        self.run_board(
            "init", "--batch", "20261208-1001", "--repo", "app",
            "--lanes", "A=BUG-612", sid="ses_force",
        )
        path = self.state / "20261208-1001" / "status.json"
        created = json.loads(path.read_text())["created"]
        time.sleep(0.01)
        self.run_board(
            "init", "--batch", "20261208-1001", "--repo", "app",
            "--lanes", "A=BUG-612", "--force", sid="ses_force",
        )
        self.assertEqual(json.loads(path.read_text())["created"], created)

    def test_index_exposes_created_stamp_for_legacy_runs(self):
        def legacy(name, **extra):
            d = self.state / name
            d.mkdir()
            (d / "status.json").write_text(json.dumps({
                "batch": name, "kind": "team", "repos": {"app": "main@aaa111"},
                "done": False, **extra,
                "lanes": [{"id": "A", "items": "BUG-613", "state": "q", "at": 1,
                           "history": [{"at": 1, "t": "10:00:00", "kind": "init", "state": "q"}]}],
            }))

        legacy("hand-named-batch", created=1234)
        legacy("no-stamp-unparseable")
        self.run_board("index", sid="ses_legacy")
        rows = {r["batch"]: r for r in json.loads((self.state / "batches.json").read_text())["batches"]}
        self.assertEqual(rows["hand-named-batch"]["created"], 1234)
        # runs written before the stamp report 0; the UI derives start order from the batch ID
        self.assertEqual(rows["no-stamp-unparseable"]["created"], 0)

    def test_lane_metadata_freeform_set_and_history_changes(self):
        self.run_board(
            "init", "--batch", "20261208-meta-set", "--repo", "app",
            "--lanes", "A=BUG-603", sid="ses_lead",
        )
        self.run_board(
            "--priority", "A", "P2", "--tags", "A", "UI, cli,ui",
            "--owner", "A", "alice", "--merge-status", "A", "VERIFIED",
            "--estimate", "A", "5", sid="ses_lead",
        )
        lane = json.loads((self.state / "20261208-meta-set" / "status.json").read_text())["lanes"][0]
        self.assertEqual(lane["priority"], "p2")
        self.assertEqual(lane["estimate"], "5")
        self.assertEqual(lane["tags"], ["ui", "cli"])
        self.assertEqual(lane["owner"], "alice")
        self.assertEqual(lane["merge_status"], "verified")
        ev = lane["history"][-1]
        self.assertEqual(ev["type"], "transition")
        for key in ("priority", "estimate", "tags", "owner", "merge_status"):
            self.assertIn(key, ev["changes"])

    def test_lane_metadata_add_in_one_invocation(self):
        self.run_board(
            "init", "--batch", "20261208-meta-add", "--repo", "app",
            "--lanes", "A=BUG-604", sid="ses_lead",
        )
        self.run_board(
            "--add", "B", "BUG-605", "--owner", "B", "bob", "--priority", "B", "p3",
            sid="ses_lead",
        )
        lanes = {l["id"]: l for l in
                 json.loads((self.state / "20261208-meta-add" / "status.json").read_text())["lanes"]}
        self.assertEqual(lanes["B"]["owner"], "bob")
        self.assertEqual(lanes["B"]["priority"], "p3")

    def test_agent_update_lane_metadata(self):
        self.run_board(
            "agent", "start", "--id", "meta-agent", "--repo", "app",
            "--task", "meta task", "--items", "BUG-606", sid="ses_agent",
        )
        self.run_board(
            "agent", "update", "--batch", "meta-agent", "--priority", "P0",
            "--tags", "backend", "--lane", "A", sid="ses_agent",
        )
        lane = json.loads((self.state / "meta-agent" / "status.json").read_text())["lanes"][0]
        self.assertEqual(lane["priority"], "p0")
        self.assertEqual(lane["tags"], ["backend"])

    def test_lane_metadata_validation_errors(self):
        self.run_board(
            "init", "--batch", "20261208-meta-bad", "--repo", "app",
            "--lanes", "A=BUG-607", sid="ses_lead",
        )
        r = self.run_board("--priority", "A", "p9", sid="ses_lead", expect=2)
        self.assertTrue(r.stderr.startswith("board: "), r.stderr)
        self.assertIn("unknown priority", r.stderr)
        r = self.run_board("--merge-status", "A", "bogus", sid="ses_lead", expect=2)
        self.assertTrue(r.stderr.startswith("board: "), r.stderr)
        self.assertIn("unknown merge_status", r.stderr)

        r = self.run_board(
            "init", "--batch", "20261208-meta-bad-init", "--repo", "app",
            "--lanes", "A=BUG-608", "--priority", "urgent", expect=2,
        )
        self.assertIn("unknown priority", r.stderr)
        self.assertFalse((self.state / "20261208-meta-bad-init" / "status.json").exists())

    def test_lane_metadata_legacy_batch_and_clear(self):
        self.run_board(
            "init", "--batch", "20261208-meta-clear", "--repo", "app",
            "--lanes", "A=BUG-609", sid="ses_lead",
        )
        lane = json.loads((self.state / "20261208-meta-clear" / "status.json").read_text())["lanes"][0]
        for key in ("priority", "estimate", "tags", "owner", "merge_status"):
            self.assertNotIn(key, lane)

        legacy = self.state / "legacy-meta-batch"
        legacy.mkdir()
        (legacy / "status.json").write_text(json.dumps({
            "batch": "legacy-meta-batch", "kind": "team", "repos": {"app": "main@aaa111"},
            "done": False,
            "lanes": [{"id": "A", "items": "BUG-610", "state": "q", "at": 1,
                       "history": [{"at": 1, "t": "10:00:00", "kind": "init", "state": "q"}]}],
        }))
        self.run_board("index", sid="ses_lead")
        rows = {r["batch"]: r for r in json.loads((self.state / "batches.json").read_text())["batches"]}
        self.assertNotIn("meta", rows["legacy-meta-batch"])
        self.assertNotIn("meta", rows["20261208-meta-clear"])

        self.run_board("--tags", "A", "ui,cli", sid="ses_lead")
        self.run_board("--tags", "A", "", sid="ses_lead")
        lane = json.loads((self.state / "20261208-meta-clear" / "status.json").read_text())["lanes"][0]
        self.assertEqual(lane["tags"], [])
        count = len(lane["history"])
        self.run_board("--tags", "A", "", sid="ses_lead")
        lane = json.loads((self.state / "20261208-meta-clear" / "status.json").read_text())["lanes"][0]
        self.assertEqual(lane["tags"], [])
        self.assertEqual(len(lane["history"]), count)


    # ---- EX-IDEA-020: board compare ----

    def _compare_fixture(self):
        self.run_board(
            "init", "--batch", "cmp-a", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-020; B=EX-IDEA-021",
            sid="ses_cmp_a",
        )
        self.run_board(
            "usage", "--batch", "cmp-a", "--lane", "A", "--model", "m",
            "--in", "100", "--out", "50", "--cache", "50", sid="ses_cmp_a",
        )
        self.run_board("A=e:abc1234", sid="ses_cmp_a")
        self.run_board("--done", sid="ses_cmp_a")
        self.run_board(
            "init", "--batch", "cmp-b", "--repo", "demo-repo",
            "--base", "main@bbb222", "--lanes", "A=EX-IDEA-020",
            "--allow-overlap", sid="ses_cmp_b",
        )
        self.run_board("A=r", sid="ses_cmp_b")

    def test_compare_json_contract_and_shared(self):
        self._compare_fixture()
        data = json.loads(self.run_board("compare", "--json", "cmp-a", "cmp-b").stdout)
        self.assertEqual(sorted(data),
                         ["batches", "command", "now", "schema_version", "shared"])
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["command"], "compare")
        self.assertIsInstance(data["now"], int)
        a, b = data["batches"]["cmp-a"], data["batches"]["cmp-b"]
        self.assertEqual(a["kind"], "team")
        self.assertIs(a["done"], True)
        self.assertEqual(a["states"], {"e": 1, "q": 1})
        self.assertEqual((a["completed"], a["failed"]), (1, 0))
        self.assertEqual(a["evidence"], {"A": "abc1234"})
        self.assertEqual(a["base"], "main@aaa111")
        self.assertEqual(b["states"], {"r": 1})
        self.assertIs(b["live"], True)
        self.assertEqual([lane["id"] for lane in b["lanes"]], ["A"])
        self.assertEqual(b["lanes"][0]["flow"]["state"], "r")
        self.assertEqual(data["shared"],
                         {"repos": ["demo-repo"], "items": ["EX-IDEA-020"],
                          "base_conflicts": [{"repo": "demo-repo",
                                              "a": "main@aaa111", "b": "main@bbb222"}]})
        # tokens are the same rollup the index/KPIs use (pricing.sum_usage)
        from agent_monitor import pricing
        doc = json.loads((self.state / "cmp-a" / "status.json").read_text())
        expected = pricing.sum_usage(doc)
        self.assertEqual({k: v for k, v in a["tokens"].items() if k != "cache_pct"}, expected)
        self.assertEqual(a["tokens"]["cache_pct"], 33.3)

    def test_compare_human_and_markdown(self):
        self._compare_fixture()
        text = self.run_board("compare", "cmp-a", "cmp-b").stdout
        self.assertIn("cmp-a vs cmp-b", text)
        self.assertIn("Metric", text)
        self.assertIn("demo-repo*", text)
        self.assertIn("shared (*): 1 repo(s), 1 item(s)", text)
        self.assertIn("base differs: main@aaa111 != main@bbb222", text)
        md = self.run_board("compare", "cmp-a", "cmp-b", "--md").stdout
        self.assertTrue(md.startswith("| Metric | cmp-a | cmp-b |"), md)
        self.assertIn("|---|---|---|", md)
        self.assertIn("| states | e=1 q=1 | r=1 |", md)

    def test_compare_is_read_only(self):
        self._compare_fixture()
        lock = self.state / ".lock"
        if lock.exists():
            lock.unlink()
        before = self._gc_snapshot()
        tracked = ["batches.json", "cmp-a/status.json", "cmp-b/status.json",
                   "sessions.json", "current"]
        mtimes = {rel: (self.state / rel).stat().st_mtime_ns
                  for rel in tracked if (self.state / rel).exists()}
        self.run_board("compare", "cmp-a", "cmp-b")
        self.run_board("compare", "cmp-a", "cmp-b", "--md")
        self.run_board("compare", "--json", "cmp-a", "cmp-b")
        self.assertEqual(self._gc_snapshot(), before)
        for rel, stamp in mtimes.items():
            self.assertEqual((self.state / rel).stat().st_mtime_ns, stamp, rel)
        self.assertFalse(lock.exists())

    def test_compare_flag_errors(self):
        self._compare_fixture()
        index = self.state / "batches.json"
        stamp = index.stat().st_mtime_ns
        r = self.run_board("compare", "--json", "cmp-a", "nope", expect=2)
        self.assertIn("unknown batch", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(index.stat().st_mtime_ns, stamp)
        r = self.run_board("compare", "cmp-a", "cmp-b", "--md", "--json", expect=2)
        self.assertIn("mutually exclusive", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("compare", "cmp-a", "cmp-b", "--wat", expect=2)
        self.assertIn("unknown compare flag", r.stderr)
        r = self.run_board("compare", "cmp-a", expect=2)
        self.assertIn("use compare", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("compare", "--json", expect=2)
        self.assertIn("use compare", r.stderr)
        self.assertEqual(r.stdout, "")


    # ---- EX-IDEA-021: board stats ----

    def _stats_fixture(self):
        self.run_board(
            "init", "--batch", "stat-a", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-020; B=EX-IDEA-021",
            sid="ses_stat_a",
        )
        self.run_board("usage", "--batch", "stat-a", "--lane", "A",
                       "--in", "10", "--out", "5", sid="ses_stat_a")
        self.run_board("A=r", "--session", "A", "ses_stat_a", sid="ses_stat_a")
        self.run_board("pulse", "--batch", "stat-a", "--lane", "A", "step",
                       sid="ses_stat_a")
        self.run_board("A=d", sid="ses_stat_a")
        self.run_board("--done", sid="ses_stat_a")

    def test_stats_json_contract(self):
        self._stats_fixture()
        r = self.run_board("stats", "--json")
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        data = json.loads(lines[0])
        self.assertEqual(lines[0], json.dumps(data, sort_keys=True))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["command"], "stats")
        for key in ("now", "since", "until", "since_arg", "until_arg", "window_ms",
                    "batch_filter", "counts", "states", "elapsed_so_far",
                    "throughput", "stuck", "batches"):
            self.assertIn(key, data)
        self.assertEqual(data["since_arg"], "all")
        self.assertEqual(data["batch_filter"], "")
        self.assertEqual(data["counts"]["batches"], 1)
        self.assertEqual(data["counts"]["lanes"], 2)
        self.assertEqual(data["states"]["r"]["count"], 1)
        self.assertEqual(data["throughput"]["completed"], 1)
        self.assertEqual(data["stuck"]["threshold_ms"], 900_000)
        self.assertEqual([row["batch"] for row in data["batches"]], ["stat-a"])
        self.assertEqual(data["elapsed_so_far"]["stat-a/B"]["state"], "q")
        self.assertNotIn("stat-a/A", data["elapsed_so_far"])

    def test_stats_human_sections(self):
        self._stats_fixture()
        out = self.run_board("stats").stdout
        self.assertTrue(out.startswith("# Cycle-Time Analytics "), out)
        for section in ("## Per-state (closed intervals)", "## Throughput",
                        "## Stuck (>= 15m)", "## Elapsed so far (unfinished)"):
            self.assertIn(section, out)
        self.assertIn("implementing", out)

    def test_stats_since_excludes_older_intervals(self):
        self.run_board(
            "init", "--batch", "stat-old", "--repo", "demo-repo",
            "--base", "main@aaa111", "--lanes", "A=EX-IDEA-020", sid="ses_old",
        )
        sp = self.state / "stat-old" / "status.json"
        doc = json.loads(sp.read_text())
        now = int(time.time() * 1000)
        doc["ts"] = now - 7200000
        doc["lanes"][0]["state"] = "d"
        doc["lanes"][0]["at"] = now - 1000
        doc["lanes"][0]["history"] = [
            {"at": now - 7200000, "kind": "init", "state": "q"},
            {"at": now - 7100000, "kind": "transition", "state": "r"},
            {"at": now - 7000000, "kind": "transition", "state": "d"},
        ]
        sp.write_text(json.dumps(doc))
        wide = json.loads(self.run_board("stats", "--json", "--since", "3h").stdout)
        narrow = json.loads(self.run_board("stats", "--json", "--since", "1h").stdout)
        self.assertEqual(wide["states"]["r"]["count"], 1)
        self.assertNotIn("r", narrow["states"])
        self.assertEqual(narrow["counts"]["closed_intervals"], 0)

    def test_stats_empty_window_exits_zero(self):
        r = self.run_board("stats", "--since", "1h")
        self.assertIn("_No completed state intervals in this window._", r.stdout)
        data = json.loads(self.run_board("stats", "--json", "--since", "1h").stdout)
        self.assertEqual(data["states"], {})
        self.assertEqual(data["counts"]["batches"], 0)
        self.assertEqual(data["throughput"]["completed"], 0)

    def test_stats_is_read_only(self):
        self._stats_fixture()
        lock = self.state / ".lock"
        if lock.exists():
            lock.unlink()
        before = self._gc_snapshot()
        tracked = ["batches.json", "stat-a/status.json", "sessions.json", "current"]
        mtimes = {rel: (self.state / rel).stat().st_mtime_ns
                  for rel in tracked if (self.state / rel).exists()}
        self.run_board("stats")
        self.run_board("stats", "--json")
        self.run_board("stats", "--since", "1h")
        self.assertEqual(self._gc_snapshot(), before)
        for rel, stamp in mtimes.items():
            self.assertEqual((self.state / rel).stat().st_mtime_ns, stamp, rel)
        self.assertFalse(lock.exists())

    def test_stats_flag_errors(self):
        r = self.run_board("stats", "--since", "24x", expect=2)
        self.assertIn("needs a duration", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("stats", "--since", "1h", "--until", "2020-01-01", expect=2)
        self.assertIn("--until must be after --since", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("stats", "--nope", expect=2)
        self.assertIn("unknown stats flag", r.stderr)
        self.assertEqual(r.stdout, "")
        r = self.run_board("--batch", "nope", "stats", expect=2)
        self.assertIn("unknown batch", r.stderr)
        self.assertEqual(r.stdout, "")


class AnalyticsTest(unittest.TestCase):
    """Pure helper tests for the shared analytics module (EX-IDEA-020/021)."""

    T0 = 1_700_000_000_000

    def _history(self, pulse_row):
        t0 = self.T0
        return [
            {"at": t0, "kind": "init", "state": "q"},
            {"at": t0 + 60000, "kind": "transition", "from": "q", "state": "b"},
            {"at": t0 + 120000, "kind": "transition", "from": "b", "state": "r"},
            pulse_row,
            {"at": t0 + 420000, "kind": "transition", "from": "r", "state": "v"},
            {"at": t0 + 480000, "kind": "transition", "from": "v", "state": "d"},
        ]

    def test_state_intervals_collapse_pulses(self):
        from agent_monitor import analytics
        t0 = self.T0
        for pulse in ({"at": t0 + 180000, "kind": "pulse", "state": "r", "text": "step"},
                      {"at": t0 + 180000, "type": "pulse", "actor": "impl", "state": "r"}):
            intervals = analytics.state_intervals(self._history(pulse), t0 + 600000)
            r = [iv for iv in intervals if iv["state"] == "r"]
            self.assertEqual(len(r), 1)
            self.assertEqual(r[0]["ms"], 300000)
            self.assertTrue(r[0]["closed"])
            self.assertFalse(any(iv["state"] == "d" for iv in intervals))

    def test_state_intervals_duration_priority(self):
        from agent_monitor import analytics
        t0 = self.T0
        history = [
            {"at": t0, "kind": "init", "state": "q", "duration_ms": 5000},
            {"at": t0 + 60000, "kind": "transition", "state": "b"},
            {"at": t0 + 120000, "kind": "transition", "state": "r"},
        ]
        by_state = {iv["state"]: iv["ms"]
                    for iv in analytics.state_intervals(history, t0 + 600000)}
        self.assertEqual(by_state["q"], 5000)   # a.duration_ms fallback
        self.assertEqual(by_state["b"], 60000)  # derived from the following gap
        explicit = [
            {"at": t0, "kind": "init", "state": "q"},
            {"at": t0 + 60000, "kind": "transition", "state": "b"},
            {"at": t0 + 120000, "kind": "transition", "state": "r", "duration_ms": 999},
        ]
        by_state = {iv["state"]: iv["ms"]
                    for iv in analytics.state_intervals(explicit, t0 + 600000)}
        self.assertEqual(by_state["b"], 999)  # next-row duration_ms wins

    def test_summarize_contract(self):
        from agent_monitor import analytics
        t0 = self.T0
        lane_one = self._history({"at": t0 + 180000, "kind": "pulse", "state": "r"})
        lane_two = [
            {"at": t0, "kind": "init", "state": "q"},
            {"at": t0 + 30000, "kind": "transition", "state": "r"},
            {"at": t0 + 45000, "kind": "pulse", "state": "r"},
            {"at": t0 + 90000, "kind": "transition", "state": "x"},
        ]
        intervals = (analytics.state_intervals(lane_one, t0 + 600000)
                     + analytics.state_intervals(lane_two, t0 + 600000))
        states = analytics.summarize(intervals)
        row = states["r"]
        self.assertEqual(row["count"], 2)
        self.assertEqual(row["total_ms"], 360000)
        self.assertEqual(row["mean_ms"], 180000)
        self.assertEqual(row["median_ms"], 60000)
        self.assertEqual(row["p90_ms"], 300000)
        self.assertNotIn("x", states)

    def test_percentile_and_formats(self):
        from agent_monitor import analytics
        self.assertIsNone(analytics.percentile([], 90))
        self.assertEqual(analytics.percentile([7], 50), 7)
        self.assertEqual(analytics.percentile([7], 90), 7)
        self.assertEqual(analytics.summarize([]), {})
        self.assertEqual(analytics.fmt_duration(None), "—")
        self.assertEqual(analytics.fmt_duration(True), "—")
        self.assertEqual(analytics.fmt_duration(45000), "45s")
        self.assertEqual(analytics.fmt_duration(12 * 60000), "12m")
        self.assertEqual(analytics.fmt_duration(65 * 60000), "1h05m")

    def test_parse_when(self):
        from agent_monitor import analytics
        now = self.T0
        self.assertIsNone(analytics.parse_when("all", "--since", now))
        self.assertEqual(analytics.parse_when("90m", "--since", now), now - 5400000)
        self.assertEqual(analytics.parse_when("2w", "--since", now), now - 1209600000)
        iso = analytics.parse_when("2026-12-08", "--since", now)
        self.assertEqual(iso, int(time.mktime((2026, 12, 8, 0, 0, 0, 0, 0, -1)) * 1000))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit):
                analytics.parse_when("bogus", "--since", now)
        self.assertIn("--since needs a duration", err.getvalue())

    def test_unfinished_lane_reported_separately(self):
        from agent_monitor import analytics, stats
        t0 = self.T0
        lane = {"id": "A", "state": "r", "at": t0 + 120000,
                "history": [{"at": t0, "kind": "init", "state": "q"},
                            {"at": t0 + 120000, "kind": "transition", "state": "r"}]}
        flow = analytics.lane_flow(lane, t0 + 600000)
        self.assertEqual(flow["elapsed_ms"], 480000)
        row, _intervals, elapsed, _done, _failed = stats._batch_stats(
            "b", {"batch": "b", "ts": t0, "lanes": [lane]},
            t0 + 600000, t0, t0 + 600000, 900000)
        self.assertEqual(elapsed["b/A"]["elapsed_ms"], 480000)
        self.assertEqual(elapsed["b/A"]["state"], "r")
        self.assertNotIn("r", row["states"])
        self.assertEqual(row["states"]["q"]["count"], 1)
        self.assertEqual(row["stuck"]["open"], 0)

    def test_stats_model_is_deterministic(self):
        from agent_monitor import stats
        t0 = self.T0
        doc = {"batch": "b", "kind": "team", "ts": t0, "lanes": [
            {"id": "A", "state": "d", "at": t0 + 120000,
             "history": [{"at": t0, "kind": "init", "state": "q"},
                         {"at": t0 + 60000, "kind": "transition", "state": "r"},
                         {"at": t0 + 120000, "kind": "transition", "state": "d"}]},
        ]}
        pairs = [("b", doc)]
        first = stats._model(pairs, t0 + 600000, t0, t0 + 600000, "all", "", "")
        second = stats._model(pairs, t0 + 600000, t0, t0 + 600000, "all", "", "")
        first.pop("now")
        second.pop("now")
        self.assertEqual(first, second)
        self.assertEqual(first["throughput"]["completed"], 1)
        self.assertNotIn("d", first["states"])


if __name__ == "__main__":
    unittest.main()
