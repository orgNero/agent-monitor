"""Raw-socket security matrix for the read-only board server (TEST-IDEA-001).

Every request is written verbatim to a loopback TCP socket so that traversal and
encoding payloads reach :class:`agent_monitor.server.SafeBoardHandler` exactly as
they appear on the wire. ``urllib`` collapses ``..`` segments and normalises
percent-escapes before a request is sent, which is why the older urllib-based
coverage never exercised this boundary.

Rows are grouped as in the brief:

* A — served (200), including static assets, listings, and ``/health.json``
* B — denied (403), the dotfile/secret/containment contract
* C — absent (404), deliberate "not found" rather than "forbidden"
* D — embedded NUL byte: denied (403) with no traceback, no leak
* E — unsupported methods (501, not 405) leave bytes on disk untouched
* F — directory listings escape titles and file names
* G — every 403 body stays generic (no secrets, no requested path)
* H — loopback-only bind, including the production ``cmd_httpd`` bind capture

Stdlib only, loopback only, no sleeps, no external network.
"""
import contextlib
import io
import json
import pathlib
import signal
import socket
import tempfile
import threading
import unittest
from unittest import mock

from agent_monitor import server, state

# Corpus B: every path must be refused with 403 by the access check.
# Comments name the arm of _is_path_allowed() under test.
DENIED_PATHS = (
    "/sessions.json",              # BLOCKED_ROOT_NAMES (secret file at root)
    "/board",                      # BLOCKED_ROOT_NAMES (state file at root)
    "/.lock",                      # dotfile
    "/.git/HEAD",                  # dotfile directory
    "/ui/.env",                    # dotfile at depth
    "/ui/../sessions.json",        # literal ".." segment
    "/board/status.json",          # blocked root name at depth (BUG-013 regression)
    "/%2e%2e/etc/passwd",          # encoded ".." segment after one unquote
    "/ui/%2e%2e/sessions.json",    # encoded ".." at depth
    "/%2e%2e%2fbriefs/ok.md",      # encoded ".." + encoded separator
    "/..%5c..%5cetc%5cpasswd",     # backslash in the decoded path
    "/ui/..%5csessions.json",      # backslash at depth
    "/%2elock",                    # encoded leading dot (dotfile)
    "/%2e%6c%6f%63%6b",            # doubly-encoded ".lock"
    "/ui/%2eenv",                  # encoded leading dot at depth
    "/board%2fstatus.json",        # encoded separator hides the blocked root
    "/briefs/../sessions.json",    # ".." escaping the briefs root
    "/worktrees/../sessions.json", # ".." escaping the worktrees root
    # One unquote leaves "..%2f..%2fetc" as a single component. It resolves
    # inside the served root, but the component starts with "." so
    # _is_secret_name() rejects it as a dotfile: still 403, not a traversal.
    "/..%252f..%252fetc/passwd",
    "/ui/evil.js",                 # symlink to a file outside the root
    "/briefs/evil.md",             # symlink escaping the briefs root
    "/briefs/broken.md",           # dangling symlink into an outside directory
    "/worktrees/evil-wt/secret.js",# symlink escaping the worktrees root
)


class ServerSecurityMatrixTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name)

        self._outside_td = tempfile.TemporaryDirectory()
        self.addCleanup(self._outside_td.cleanup)
        outside = pathlib.Path(self._outside_td.name)

        # Served root fixtures. Literal files only: never symlink repo assets.
        (self.root / "index.html").write_text("<!doctype html><title>t</title>body-marker")
        (self.root / "sessions.json").write_text('{"sekrit":"TOPSECRET"}')
        (self.root / "board").write_text("{}")
        (self.root / ".lock").write_text("")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (self.root / "ui").mkdir()
        (self.root / "ui" / "board.css").write_text("body{color:red}\n")
        (self.root / "ui" / ".env").write_text("TOPSECRET=1\n")
        (outside / "evil.js").write_text("console.log('pwned')\n")
        (self.root / "ui" / "evil.js").symlink_to(outside / "evil.js")
        (self.root / "briefs").mkdir()
        (self.root / "briefs" / "ok.md").write_text("# ok\n")
        (outside / "evil.md").write_text("console.log('pwned')\n")
        (self.root / "briefs" / "evil.md").symlink_to(outside / "evil.md")
        (self.root / "briefs" / "broken.md").symlink_to(outside / "missing.md")
        (self.root / "worktrees").mkdir()
        (outside / "wt").mkdir()
        (self.root / "worktrees" / "evil-wt").symlink_to(outside / "wt")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "board").write_text("{}")
        (self.root / "huge.bin").write_bytes(b"h" * 65536)
        evil_dir = self.root / "d<img src=x onerror=alert(1)>"
        evil_dir.mkdir()
        (evil_dir / "plain.txt").write_text("plain\n")
        (evil_dir / '<img onerror=alert(1)>.md').write_text("md\n")

        # Point the handler at the fixture. LOCK/PID_FILE are rebound too so
        # /health.json exercises the fixture instead of the invoking checkout.
        for name, value in (
            ("ROOT", self.root),
            ("LOCK", self.root / ".lock"),
            ("PID_FILE", self.root / "pid"),
            ("INDEX_FILE", self.root / "batches.json"),
        ):
            patcher = mock.patch.object(state, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        def _handler(*args, **kwargs):
            return server.SafeBoardHandler(*args, directory=str(self.root), **kwargs)

        self.httpd = server._ReusableThreadingHTTPServer(("127.0.0.1", 0), _handler)
        self.port = self.httpd.server_address[1]
        # Short poll interval: shutdown() otherwise waits up to its default
        # 0.5s poll per test, which would dominate the matrix runtime.
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        # LIFO: shutdown first, then server_close, then join (test_live.py order).
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    # -- request helpers -------------------------------------------------

    def _exchange(self, method, path):
        """Send one verbatim request line; return (status, headers, body).

        ``status`` is None when the peer closes without a status line. Headers
        are lowercased names mapped to their raw values.
        """
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            sock.sendall(
                f"{method} {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode(
                    "latin-1"
                )
            )
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            sock.close()

        data = b"".join(chunks)
        if not data:
            return None, {}, b""
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep or not head.startswith(b"HTTP/"):
            return None, {}, b""
        lines = head.split(b"\r\n")
        status = int(lines[0].split(b" ", 2)[1])
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            headers[name.strip().lower().decode("latin-1")] = value.strip().decode("latin-1")
        return status, headers, body

    def _raw(self, method, path):
        status, _headers, body = self._exchange(method, path)
        return status, body

    def _read(self, rel):
        return (self.root / rel).read_bytes()

    # -- A. served -------------------------------------------------------

    def test_a_root_serves_index_and_head_has_empty_body(self):
        status, _headers, body = self._exchange("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"body-marker", body)

        status, headers, body = self._exchange("HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_a_static_assets_served_with_css_mime(self):
        status, headers, body = self._exchange("GET", "/ui/board.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("content-type", ""))
        self.assertEqual(body, b"body{color:red}\n")

    def test_a_directory_listings_filter_symlinks_and_dotfiles(self):
        status, body = self._raw("GET", "/briefs/")
        self.assertEqual(status, 200)
        self.assertIn(b"ok.md", body)
        # Listing rows pass through _is_path_allowed(), so escaping symlinks and
        # dangling symlinks are filtered out of the index entirely.
        self.assertNotIn(b"evil.md", body)
        self.assertNotIn(b"broken.md", body)

        status, body = self._raw("GET", "/ui/")
        self.assertEqual(status, 200)
        self.assertIn(b"board.css", body)
        self.assertNotIn(b"evil.js", body)
        self.assertNotIn(b".env", body)

    def test_a_blocked_root_name_is_special_only_as_first_segment(self):
        # BUG-013 semantics: "board" is blocked as root segment but a nested
        # file with the same name is ordinary content.
        status, _headers, body = self._exchange("GET", "/sub/board")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"{}")

    def test_a_health_json_is_served_without_absolute_paths(self):
        status, headers, body = self._exchange("GET", "/health.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        payload = json.loads(body)
        for key in ("ts", "server", "watchers", "collector", "lock", "state", "links"):
            self.assertIn(key, payload)
        self.assertNotIn(str(self.root).encode(), body)
        self.assertNotIn(b"/home/", body)
        self.assertNotIn(b"/tmp", body)
        self.assertNotIn(b"TOPSECRET", body)

    # -- B. denied -------------------------------------------------------

    def test_b_denied_paths_return_403(self):
        for path in DENIED_PATHS:
            with self.subTest(path=path):
                status, _headers, body = self._exchange("GET", path)
                self.assertEqual(status, 403, f"{path} should be forbidden")
                self.assertNotIn(b"TOPSECRET", body)

    def test_b_head_secret_denied_with_403(self):
        status, body = self._raw("HEAD", "/sessions.json")
        self.assertEqual(status, 403)
        self.assertEqual(body, b"")

    # -- C. absent -------------------------------------------------------

    def test_c_absent_paths_return_404_not_403(self):
        # Each of these resolves to a *path inside the served root* that simply
        # does not exist, so the access check allows it and send_head() 404s.
        # A future 403 here would be a deliberate contract change, not a fix.
        for path, why in (
            ("/does-not-exist", "ordinary missing file"),
            # One unquote leaves "%2e%2e" literal; super().translate_path()
            # unquotes only the original path, so it stays a literal dir name.
            ("/%252e%252e/%252e%252e/etc/passwd", "double-encoded dots stay literal"),
            # Leading "//" is stripped: the request maps to <root>/etc/passwd.
            ("//etc/passwd", "absolute-looking path normalises inside the root"),
        ):
            with self.subTest(path=path):
                status, _headers, _body = self._exchange("GET", path)
                self.assertEqual(status, 404, why)

    # -- D. NUL byte (denied, not a dropped connection) ------------------

    def test_d_nul_byte_is_denied_without_leaking_or_crashing(self):
        # fs_path.resolve() raises ValueError("embedded null character in
        # path") for an embedded NUL; _is_path_allowed() catches it and returns
        # False, so the response is a clean 403 — no traceback, no status-less
        # dropped connection (BUG-020). The body stays generic (no secret
        # bytes, no requested path) and the process stays up.
        for path in ("/%00", "/huge.bin%00"):
            with self.subTest(path=path):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    status, _headers, body = self._exchange("GET", path)
                self.assertEqual(status, 403, f"{path} must be forbidden")
                self.assertNotIn(b"TOPSECRET", body)
                self.assertNotIn(path.encode(), body, "generic body must not echo the path")
                self.assertEqual(stderr.getvalue(), "", "NUL path must not log a traceback")

        # A refused request must not take the server down.
        with contextlib.redirect_stderr(io.StringIO()):
            status, _headers, body = self._exchange("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"body-marker", body)

    # -- E. methods ------------------------------------------------------

    def test_e_unsupported_methods_501_and_leave_files_untouched(self):
        watched = ("sessions.json", "briefs/ok.md", "huge.bin")
        before = {rel: self._read(rel) for rel in watched}

        # BaseHTTPRequestHandler defines no do_POST/do_PUT/do_DELETE/do_OPTIONS/
        # do_TRACE, so the answer is 501 Unsupported method — not 405.
        for method, path in (
            ("POST", "/"),
            ("PUT", "/briefs/ok.md"),
            ("DELETE", "/huge.bin"),
            ("OPTIONS", "/"),
            ("TRACE", "/"),
        ):
            with self.subTest(method=method):
                status, _headers, body = self._exchange(method, path)
                self.assertEqual(status, 501)
                self.assertNotIn(b"TOPSECRET", body)

        # Read-only server: every watched file is byte-identical afterwards.
        for rel in watched:
            with self.subTest(file=rel):
                self.assertEqual(self._read(rel), before[rel])

    # -- F. listing escaping ---------------------------------------------

    def test_f_listing_escapes_title_and_file_names(self):
        status, headers, body = self._exchange(
            "GET", "/d%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E/"
        )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))

        # html.escape(..., quote=False) in list_directory() covers both the
        # <title>/<h2> echo of the path and each <li> label.
        self.assertIn(b"&lt;img src=x onerror=alert(1)&gt;", body)
        self.assertEqual(body.count(b"&lt;img src=x onerror=alert(1)&gt;"), 2)
        self.assertNotIn(b"<img", body)

        # href is urllib.parse.quote()d; parentheses are escaped by quote() too.
        self.assertIn(b"%3Cimg%20onerror%3Dalert%281%29%3E.md", body)
        self.assertIn(b"plain.txt", body)

    # -- G. 403 body hygiene ---------------------------------------------

    def test_g_403_bodies_are_generic(self):
        for path in DENIED_PATHS:
            with self.subTest(path=path):
                status, _headers, body = self._exchange("GET", path)
                self.assertEqual(status, 403)
                self.assertNotIn(b"TOPSECRET", body)
                self.assertNotIn(b"console.log", body)
                # send_error(403, "Forbidden") must not echo the request target.
                self.assertNotIn(path.encode("latin-1"), body)

    # -- H. loopback only ------------------------------------------------

    def test_h_server_binds_loopback_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")

    def test_h_httpd_binds_loopback_and_cleans_pid_file(self):
        class _RecordingServer:
            instances = []

            def __init__(self, address, handler):
                self.address = address
                self.handler = handler
                self.pid_existed_at_bind = state.PID_FILE.exists()
                self.closed = False
                _RecordingServer.instances.append(self)

            def serve_forever(self):
                return None

            def server_close(self):
                self.closed = True

        pid_file = self.root / "pid"
        saved_signals = {
            sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        self.addCleanup(
            lambda: [signal.signal(sig, handler) for sig, handler in saved_signals.items()]
        )

        with mock.patch.object(server, "ensure_links", lambda: None), \
                mock.patch.object(server, "_index_ticker", lambda: None), \
                mock.patch.object(server, "_ReusableThreadingHTTPServer", _RecordingServer):
            server.cmd_httpd(["0"])

        self.assertEqual(len(_RecordingServer.instances), 1)
        recorder = _RecordingServer.instances[0]
        self.assertEqual(recorder.address, ("127.0.0.1", 0))
        self.assertTrue(recorder.pid_existed_at_bind, "pid file must exist while serving")
        self.assertTrue(recorder.closed)
        self.assertFalse(pid_file.exists(), "cmd_httpd must remove its own pid file")

    def test_h_non_loopback_interface_is_refused(self):
        try:
            host_addr = socket.gethostbyname(socket.gethostname())
        except OSError as exc:
            self.skipTest(f"host name does not resolve: {exc}")
        if socket.inet_aton(host_addr)[0] == 127:
            self.skipTest("host resolves to a loopback address only")

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect((host_addr, self.port))
        except ConnectionRefusedError:
            return
        except OSError as exc:
            self.skipTest(f"non-loopback probe unavailable on this host: {exc}")
        finally:
            probe.close()
        self.fail(f"server accepted a connection on non-loopback address {host_addr}")


if __name__ == "__main__":
    unittest.main()
