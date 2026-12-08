"""Tests for the read-only /events SSE stream (EX-IDEA-010)."""
import http.client
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_monitor import live, server, state


class LiveUnitTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name)
        patcher = mock.patch.object(state, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _batch(self, name, done=False):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "status.json").write_text('{"ts": 1, "lanes": []}')
        return d / "status.json"

    def _index(self, rows):
        (self.root / "batches.json").write_text(json.dumps({"batches": rows}))
        return self.root / "batches.json"

    def test_read_index_filters_done_rows_and_caps(self):
        for name in ("b1", "b2", "b3", "b4"):
            self._batch(name)
        index = self._index([
            {"batch": "b1", "done": True},
            {"batch": "b2"},
            {"batch": "b3", "done": False},
            {"batch": "b4"},
            {"batch": None},
            "not-a-row",
        ])
        index_ns, names = live.read_index(self.root)
        self.assertEqual(names, ["b2", "b3", "b4"])
        self.assertEqual(index_ns, index.stat().st_mtime_ns)
        with mock.patch.object(live, "MAX_WATCH", 2):
            self.assertEqual(live.read_index(self.root)[1], ["b2", "b3"])
        self.assertEqual(live.read_index(self.root / "missing")[0:2], (0, []))
        (self.root / "batches.json").write_text("{not json")
        self.assertEqual(live.read_index(self.root), (0, []))

    def test_diff_reports_status_and_index_changes_only(self):
        path = self._batch("b1")
        index = self._index([{"batch": "b1"}])
        index_ns, names = live.read_index(self.root)
        snap = live.scan(self.root, names, server._is_path_allowed)
        snap[live.INDEX_KEY] = index_ns
        self.assertEqual(live.diff(snap, dict(snap)), [])

        target = 1_765_220_000_123_456_789
        os.utime(path, ns=(target, target))
        cur = live.scan(self.root, names, server._is_path_allowed)
        cur[live.INDEX_KEY] = index_ns
        self.assertEqual(live.diff(snap, cur), [("batch", "b1", target)])

        new_index_ns = 1_765_220_000_999_999_999
        os.utime(index, ns=(new_index_ns, new_index_ns))
        self.assertEqual(
            live.diff(snap, {live.INDEX_KEY: new_index_ns}),
            [("index", "", new_index_ns)],
        )
        # A batch leaving the watch set is silent.
        self.assertEqual(live.diff(snap, {live.INDEX_KEY: index_ns}), [])

    def test_scan_is_stat_only_and_stable(self):
        self._batch("b1")
        self._batch("b2")
        self._index([{"batch": "b1"}, {"batch": "b2"}])
        real_read_text = pathlib.Path.read_text
        reads = []

        def counting(path_self, *args, **kwargs):
            reads.append(str(path_self))
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "read_text", counting):
            index_ns, names = live.read_index(self.root)
            self.assertEqual(reads, [str(self.root / "batches.json")])
            del reads[:]
            first = live.scan(self.root, names, server._is_path_allowed)
            second = live.scan(self.root, names, server._is_path_allowed)
            self.assertEqual(reads, [])
        self.assertEqual(first, second)
        self.assertEqual(sorted(first), ["b1", "b2"])
        self.assertNotEqual(index_ns, 0)

    def test_scan_and_frames_never_leak_paths_or_secret_names(self):
        safe = self._batch("ok")
        self._batch(".hidden")
        self._batch("__pycache__")
        self._batch("sessions.json")
        outside_td = tempfile.TemporaryDirectory()
        self.addCleanup(outside_td.cleanup)
        outside = pathlib.Path(outside_td.name) / "status.json"
        outside.write_text('{"ts": 1, "secret": "do-not-emit"}')
        link = self.root / "link" / "status.json"
        link.parent.mkdir()
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable")

        names = ["ok", ".hidden", "__pycache__", "sessions.json", "link"]
        stats = live.scan(self.root, names, server._is_path_allowed)
        self.assertEqual(sorted(stats), ["ok"])

        evil = "evil\nname"
        for name in list(stats) + [evil]:
            raw = live.frame("batch", name, stats.get(name, 1)).decode("utf-8")
            lines = raw.split("\n\n")
            self.assertEqual(lines[-1], "")
            body = lines[0].split("\n")
            self.assertEqual(body[0], "event: batch")
            self.assertTrue(body[1].startswith("data: "))
            payload = body[1][len("data: "):]
            self.assertNotIn("/", payload)
            self.assertNotIn("status.json", payload)
            self.assertFalse(payload.startswith('{"batch": ".'))
            # Exactly one data line even for names containing newlines.
            self.assertEqual(len(body), 2)
        escaped = live.frame("batch", evil, 2).decode("utf-8")
        self.assertIn('\\n', escaped)
        self.assertNotIn("do-not-emit", escaped)
        self.assertEqual(
            json.loads(live.frame("index", "", 5).decode().split("data: ")[1]),
            {"mtime_ns": 5},
        )


class LiveHTTPTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name)
        (self.root / "live1").mkdir()
        (self.root / "live1" / "status.json").write_text(
            '{"ts": 1, "lanes": [{"id": "A", "items": "X-1"}]}'
        )
        self.status_path = self.root / "live1" / "status.json"
        (self.root / "batches.json").write_text(
            json.dumps({"batches": [{"batch": "live1", "done": False}]})
        )
        self.port_patch = mock.patch.object(state, "ROOT", self.root)
        self.port_patch.start()
        self.addCleanup(self.port_patch.stop)
        for name, value in (("POLL_SEC", 0.02), ("HEARTBEAT_SEC", 999.0),
                            ("RETRY_MS", 3000)):
            patcher = mock.patch.object(live, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def _handler(*args, **kwargs):
            return server.SafeBoardHandler(*args, directory=str(self.root), **kwargs)

        self.httpd = server._ReusableThreadingHTTPServer(("127.0.0.1", 0), _handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._drain_streams)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def _drain_streams(self):
        deadline = time.monotonic() + 2
        while live.active_streams() and time.monotonic() < deadline:
            time.sleep(0.01)

    def _open(self, path="/events"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        conn.request("GET", path)
        return conn, conn.getresponse()

    def _status(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            try:
                resp.read()
                return resp.status
            finally:
                resp.close()
        finally:
            conn.close()

    def _ready(self, resp):
        self.assertEqual(resp.fp.readline(), b"retry: 3000\n")
        self.assertEqual(resp.fp.readline(), b"\n")
        self.assertEqual(resp.fp.readline(), b": ready\n")
        self.assertEqual(resp.fp.readline(), b"\n")

    def test_contract_headers_and_ready_frame(self):
        conn, resp = self._open()
        try:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")
            self.assertIsNone(resp.headers.get("Content-Length"))
            self._ready(resp)
        finally:
            resp.close()
            conn.close()
        self._drain_streams()
        self.assertEqual(live.active_streams(), 0)

    def test_events_route_is_exact_and_never_serves_shadowed_file(self):
        (self.root / "events").write_text("TOP SECRET FILE BODY")
        (self.root / "sessions.json").write_text('{"sid": "leak"}')
        conn, resp = self._open()
        try:
            self.assertEqual(resp.status, 200)
            first = resp.fp.readline()
            self.assertEqual(first, b"retry: 3000\n")
            self.assertNotIn(b"TOP SECRET", first)
        finally:
            resp.close()
            conn.close()
        self.assertEqual(self._status("/events/x"), 404)
        self.assertEqual(self._status("/events/../sessions.json"), 403)
        self.assertEqual(self._status("/sessions.json"), 403)

    def test_batch_delta_is_metadata_only(self):
        conn, resp = self._open()
        try:
            self.assertEqual(resp.status, 200)
            self._ready(resp)
            time.sleep(0.05)  # let the connect-time snapshot finish before bumping
            target = 1_765_220_000_123_456_789
            os.utime(self.status_path, ns=(target, target))
            event = data = None
            for _ in range(20):
                line = resp.fp.readline()
                self.assertTrue(line, "stream closed before a batch delta")
                if line.startswith(b"event: "):
                    event = line[len(b"event: "):].strip().decode()
                elif line.startswith(b"data: "):
                    payload = line[len(b"data: "):]
                    self.assertNotIn(b"lanes", payload)
                    data = json.loads(payload)
                    if event == "batch":
                        break
            self.assertEqual(event, "batch")
            self.assertEqual(data, {"batch": "live1", "mtime_ns": target})
        finally:
            resp.close()
            conn.close()

    def test_heartbeat_ping(self):
        with mock.patch.object(live, "HEARTBEAT_SEC", 0.05):
            conn, resp = self._open()
            try:
                self._ready(resp)
                seen = False
                for _ in range(20):
                    line = resp.fp.readline()
                    self.assertTrue(line, "stream closed before heartbeat")
                    if line == b": ping\n":
                        seen = True
                        break
                self.assertTrue(seen, "no heartbeat within the read budget")
            finally:
                resp.close()
                conn.close()

    def test_disconnect_cleanup(self):
        conn, resp = self._open()
        self._ready(resp)
        self.assertGreaterEqual(live.active_streams(), 1)
        resp.close()
        conn.close()
        deadline = time.monotonic() + 2
        while live.active_streams() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(live.active_streams(), 0)


if __name__ == "__main__":
    unittest.main()
