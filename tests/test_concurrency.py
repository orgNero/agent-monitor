"""Cross-process concurrency and locking contract for the board state layer.

Every mutation path is `flock` -> load -> mutate -> atomic save, so an unlocked
writer would silently lose a whole document update. These tests drive real
subprocesses through the repo `board` shim: parallel pulses, parallel decision
writes, a SIGKILLed lock holder, and two concurrent `monitor` starts racing for
one server + one configured port set. Stdlib only, POSIX (fcntl) only.
"""

import json
import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows only
    fcntl = None

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"
URL_RE = re.compile(r"^http://127\.0\.0\.1:(\d+)/$")

SCRUBBED_ENV = (
    "AGENT_MONITOR_SESSION_ID",
    "OPENCODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGENT_MONITOR_DIR",
    "BOARD_DIR",
    "AGENT_MONITOR_BRIEFS",
    "BOARD_BRIEFS",
    "AGENT_MONITOR_WORKTREES",
    "BOARD_WORKTREES",
    "AGENT_MONITOR_ITEM_REGEX",
    "AGENT_MONITOR_WATCHER",
    "AGENT_MONITOR_NO_WATCHER",
    "AGENT_MONITOR_PORTS",
    "BOARD_BATCH",
    "BOARD_INDEX_REFRESH_MS",
)


def _free_port():
    """Reserve and release an ephemeral loopback port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _listening(port, timeout=0.2):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _port_pair():
    """Two distinct closed loopback ports (re-pick if one got grabbed)."""
    for _ in range(10):
        first, second = _free_port(), _free_port()
        if first == second:
            continue
        if not _listening(first) and not _listening(second):
            return first, second
    raise AssertionError("could not reserve two closed loopback ports")


@unittest.skipUnless(
    fcntl is not None and hasattr(fcntl, "flock"), "requires POSIX flock"
)
class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        # Registered first so it runs last (addCleanup is LIFO): the temp tree
        # must outlive every stop/kill that reads pid/port files in it.
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)
        (self.ws / "prompts").mkdir()
        (self.ws / ".worktrees").mkdir()

        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED_ENV}
        env["AGENT_MONITOR_BRIEFS"] = str(self.ws / "prompts")
        env["AGENT_MONITOR_NO_WATCHER"] = "1"
        self.env = env

        self._procs = []
        self._server_pids = []

    def tearDown(self):
        try:
            self.run_board("stop", sid=None, expect=None, timeout=20)
        except Exception:
            pass
        for pid in self._server_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for proc in self._procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            # Always drain: an early assertion failure can leave pipes unread.
            self._collect(proc, timeout=10)

    # -- fixture helpers -------------------------------------------------

    def env_for(self, sid=None, extra=None):
        env = dict(self.env)
        if sid:
            env["AGENT_MONITOR_SESSION_ID"] = sid
        if extra:
            env.update(extra)
        return env

    def run_board(self, *args, sid="ses_lead", env=None, expect=0, timeout=30):
        r = subprocess.run(
            [sys.executable, str(self.board), *args],
            capture_output=True, text=True, cwd=str(self.ws),
            env=self.env_for(sid, env), timeout=timeout,
        )
        if expect is not None:
            self.assertEqual(
                r.returncode, expect,
                f"args={args} sid={sid} rc={r.returncode} (want {expect})\n"
                f"out={r.stdout}\nerr={r.stderr}",
            )
        return r

    def _spawn(self, *args, sid=None, env=None):
        proc = subprocess.Popen(
            [sys.executable, str(self.board), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(self.ws), env=self.env_for(sid, env),
        )
        self._procs.append(proc)
        return proc

    def _collect(self, proc, timeout=30):
        """communicate() once and cache it so cleanup can re-collect safely."""
        cached = getattr(proc, "_concurrency_result", None)
        if cached is None:
            try:
                cached = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                cached = proc.communicate(timeout=timeout)
            proc._concurrency_result = cached
        return cached

    def _assert_rc(self, proc, label):
        out, err = self._collect(proc)
        self.assertEqual(
            proc.returncode, 0,
            f"{label} rc={proc.returncode}\nout={out}\nerr={err}",
        )
        return out, err

    def _record_server_pid(self):
        pid = int((self.state / "pid").read_text().strip())
        self._server_pids.append(pid)
        return pid

    def _status(self, batch):
        return json.loads((self.state / batch / "status.json").read_text())

    def _assert_no_tmp_leftovers(self):
        leftovers = [str(p) for p in self.state.rglob("*") if ".tmp." in p.name]
        self.assertEqual(leftovers, [], f"atomic-save temp files left behind: {leftovers}")

    def _wait_closed(self, port, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not _listening(port):
                return True
            time.sleep(0.02)
        return False

    # -- tests -----------------------------------------------------------

    def test_parallel_pulses_keep_every_lane_update(self):
        batch = "20261208-2200"
        lanes = list("ABCDEFGH")
        spec = "; ".join(f"{lid}=BUG-{i}" for i, lid in enumerate(lanes, start=1))
        self.run_board("init", "--batch", batch, "--repo", "app", "--lanes", spec)
        for lid in lanes:
            self.run_board(
                "--batch", batch, "--session", lid, f"ses_lane_{lid}", sid=None,
            )

        procs = [
            (lid, self._spawn(
                "pulse", "--batch", batch, "--lane", lid, f"activity-{lid}",
                sid=f"ses_lane_{lid}",
            ))
            for lid in lanes
        ]
        for lid, proc in procs:
            self._assert_rc(proc, f"pulse {lid}")

        doc = self._status(batch)
        self.assertEqual([lane["id"] for lane in doc["lanes"]], lanes)
        for lid, lane in zip(lanes, doc["lanes"]):
            self.assertEqual(lane["activity"], f"activity-{lid}")
            self.assertGreater(lane["heartbeat_at"], 0)
            self.assertEqual(lane["state"], "q")
            pulse_texts = [
                ev.get("text") for ev in lane["history"] if ev.get("kind") == "pulse"
            ]
            self.assertEqual(
                pulse_texts, [f"activity-{lid}"],
                f"lane {lid} lost or duplicated its pulse: {pulse_texts}",
            )

        index = json.loads((self.state / "batches.json").read_text())
        rows = [row for row in index["batches"] if row["batch"] == batch]
        self.assertEqual(len(rows), 1, index)
        self.assertEqual(rows[0]["ts"], doc["ts"])
        self.assertIs(rows[0]["live"], True)
        self._assert_no_tmp_leftovers()

        lock_file = self.state / ".lock"
        self.assertTrue(lock_file.exists(), "flock lock file missing")
        self.assertEqual(lock_file.stat().st_size, 0, "lock file must stay empty (flock-only)")

    def test_parallel_decisions_do_not_lose_updates(self):
        batch = "20261208-2210"
        self.run_board("init", "--batch", batch, "--repo", "app", "--lanes", "A=BUG-1")
        procs = [
            self._spawn("--batch", batch, "--decision", f"d-{i}", sid=None)
            for i in range(12)
        ]
        for proc in procs:
            self._assert_rc(proc, "decision write")

        doc = self._status(batch)
        texts = sorted(decision["text"] for decision in doc["decisions"])
        self.assertEqual(texts, sorted(f"d-{i}" for i in range(12)))
        self.assertGreater(doc["ts"], 0)
        self._assert_no_tmp_leftovers()
        json.loads((self.state / batch / "status.json").read_text())

    def test_sigkill_lock_holder_does_not_wedge_writers(self):
        batch = "20261208-2220"
        self.run_board("init", "--batch", batch, "--repo", "app", "--lanes", "A=BUG-1")

        lock_file = self.state / ".lock"
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,sys,time; fh=open(sys.argv[1],'a+'); "
             "fcntl.flock(fh, fcntl.LOCK_EX); print('locked', flush=True); "
             "time.sleep(60)",
             str(lock_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self._procs.append(holder)
        try:
            held = False
            deadline = time.time() + 2.0
            while time.time() < deadline:
                fh = open(lock_file, "a+")
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except OSError:
                    held = True
                finally:
                    fh.close()
                if held:
                    break
                time.sleep(0.02)
            self.assertTrue(held, "helper never acquired the exclusive flock")
            holder.kill()
            self._collect(holder, timeout=10)
        finally:
            if holder.poll() is None:
                holder.kill()
                self._collect(holder, timeout=10)

        try:
            r = self.run_board(
                "--batch", batch, "--decision", "after-kill", sid=None, timeout=10,
            )
        except subprocess.TimeoutExpired as exc:
            self.fail(f"writer wedged after SIGKILL of the lock holder: {exc}")
        self.assertEqual(r.stderr, "", f"unexpected board stderr: {r.stderr!r}")
        doc = self._status(batch)
        self.assertIn("after-kill", [decision["text"] for decision in doc["decisions"]])
        self._assert_no_tmp_leftovers()

    def test_concurrent_monitor_starts_share_one_server(self):
        first_port, second_port = _port_pair()
        port_env = {"AGENT_MONITOR_PORTS": f"{first_port},{second_port}"}
        procs = [
            self._spawn("monitor", "--no-watcher", sid=None, env=port_env)
            for _ in range(2)
        ]
        urls = []
        for proc in procs:
            out, _err = self._assert_rc(proc, "monitor")
            lines = out.splitlines()
            self.assertEqual(len(lines), 1, f"monitor stdout={out!r}")
            match = URL_RE.match(lines[0])
            self.assertIsNotNone(match, f"unexpected monitor URL {lines[0]!r}")
            urls.append(match)

        ports = [int(match.group(1)) for match in urls]
        self.assertEqual(ports[0], ports[1], f"two servers: {ports}")
        self.assertIn(ports[0], (first_port, second_port))
        port = ports[0]
        self.assertEqual((self.state / "port").read_text().strip(), str(port))
        pid = self._record_server_pid()
        self.assertGreater(pid, 0)

        r = self.run_board("health", "--json", sid=None, env=port_env)
        payload = json.loads(r.stdout)
        self.assertEqual(
            payload["server"],
            {"pid": pid, "alive": True, "port": port, "listening": True},
        )
        self.assertIs(payload["lock"]["contended"], False)

        other = second_port if port == first_port else first_port
        self.assertFalse(
            _listening(other), f"a second server answered on the unused port {other}",
        )

        self.run_board("stop", sid=None)
        self.assertFalse((self.state / "pid").exists(), "pid file survived stop")
        self.assertTrue(self._wait_closed(port), f"server on {port} still accepting")

    def test_stale_pid_and_port_files_never_kill_unrelated_processes(self):
        port_one, port_two = _port_pair()
        port_env = {"AGENT_MONITOR_PORTS": f"{port_one},{port_two}"}
        victim = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self._procs.append(victim)
        try:
            (self.state / "pid").write_text(f"{victim.pid}\n")
            (self.state / "port").write_text(f"{port_one}\n")

            r = self.run_board("monitor", "--no-watcher", sid=None, env=port_env)
            match = URL_RE.match(r.stdout.strip())
            self.assertIsNotNone(match, f"unexpected monitor URL {r.stdout!r}")
            self.assertEqual(int(match.group(1)), port_one)
            self.assertIsNone(victim.poll(), "stale pid file led to killing the victim")
            first_pid = self._record_server_pid()
            self.assertNotEqual(first_pid, victim.pid)
            payload = json.loads(self.run_board("health", "--json", sid=None, env=port_env).stdout)
            self.assertIs(payload["server"]["alive"], True)

            self.run_board("stop", sid=None)
            self.assertIsNone(victim.poll(), "stop killed the unrelated victim")
            self.assertTrue(self._wait_closed(port_one), f"server on {port_one} still accepting")

            # Now pretend the victim owns the tracked pid while the server is down,
            # then ask for a restart: the victim must survive and a server must start.
            (self.state / "pid").write_text(f"{victim.pid}\n")
            r = self.run_board(
                "monitor", "--restart", "--no-watcher", sid=None, env=port_env,
            )
            match = URL_RE.match(r.stdout.strip())
            self.assertIsNotNone(match, f"unexpected monitor URL {r.stdout!r}")
            self.assertEqual(int(match.group(1)), port_one)
            self.assertIsNone(victim.poll(), "restart killed the unrelated victim")
            second_pid = self._record_server_pid()
            self.assertNotEqual(second_pid, victim.pid)
            self.assertTrue(_listening(port_one), "restart did not bring a server up")
            payload = json.loads(self.run_board("health", "--json", sid=None, env=port_env).stdout)
            self.assertIs(payload["server"]["alive"], True)
            self.assertEqual(payload["server"]["pid"], second_pid)
        finally:
            if victim.poll() is None:
                victim.kill()
                self._collect(victim, timeout=10)


if __name__ == "__main__":
    unittest.main()
