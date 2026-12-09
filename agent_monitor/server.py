"""Hardened read-only HTTP server and lifecycle commands (serve, monitor, stop, _httpd)."""
import fnmatch
import html
import http.server
import io
import json
import os
import pathlib
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse

from . import health, live, profile, state, watcher_ctl
from .ports import _configured_ports, _parse_port_arg

STATIC_ASSETS = frozenset({
    "index.html",
    "brief.html",
    "ui/board.css",
    "ui/board_feed.js",
    "ui/board_help.js",
    "ui/board_logic.js",
    "ui/board_ui.js",
    "ui/brief.css",
    "ui/brief_ui.js",
})


_PKG_ASSETS_DIR = pathlib.Path(__file__).resolve().parent / "_assets"


def _static_asset_path(rel_path):
    """Resolve a bundled static UI asset path (single chokepoint for packaging)."""
    pkg_asset = _PKG_ASSETS_DIR / rel_path
    if pkg_asset.is_file():
        return pkg_asset
    return state.CODE_DIR / rel_path


SECRET_NAME_PATTERNS = (
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "*.secret", "*.secret.*", "secrets.*",
    "id_rsa*", "id_ed25519*", "credentials*",
    "service.json", "cli.json",
)


def ensure_links():
    """Expose briefs and worktrees inside the served tree."""
    watcher_ctl.ensure_repo_links(state.ROOT)

    def link(name, src):
        link_path = state.ROOT / name
        try:
            if link_path.is_symlink():
                if link_path.resolve() == src.resolve():
                    return
                link_path.unlink()
            elif link_path.exists():
                return
            link_path.symlink_to(src.resolve())
        except OSError:
            pass

    def _profile_briefs_dir():
        """Profile source for the briefs link; a malformed profile must never stop serve."""
        try:
            value = json.loads((state.ROOT / "project.json").read_text())["briefs"]["dir"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not isinstance(value, str) or not value.strip():
            return None
        return pathlib.Path(os.path.expandvars(value)).expanduser()

    src = None
    profile_src = False
    root_file = state.ROOT / "briefs-root"
    if os.environ.get("AGENT_MONITOR_BRIEFS") or os.environ.get("BOARD_BRIEFS"):
        src = pathlib.Path(os.environ.get("AGENT_MONITOR_BRIEFS") or os.environ["BOARD_BRIEFS"])
    else:
        src = _profile_briefs_dir()
        profile_src = src is not None
        if src is None and root_file.exists():
            src = pathlib.Path(root_file.read_text().strip())
    if src and src.is_dir():
        if profile_src and not root_file.exists():
            try:
                root_file.write_text(f"{src}\n")
            except OSError:
                pass
        link("briefs", src)

    wt = profile._worktrees_root()
    if wt.is_dir():
        link("worktrees", wt)


def _is_secret_name(name):
    low = name.lower()
    if low == "__pycache__" or name.startswith("."):
        return True
    return any(fnmatch.fnmatch(low, pat) for pat in SECRET_NAME_PATTERNS)


def _allowed_roots():
    root_res = state.ROOT.resolve()
    briefs = (state.ROOT / "briefs").resolve() if (state.ROOT / "briefs").exists() else None
    wt = (state.ROOT / "worktrees").resolve() if (state.ROOT / "worktrees").exists() else None
    return root_res, briefs, wt


def _is_path_allowed(url_parts, fs_path):
    """Enforce dotfile/secret blocking and symlink containment within allowed roots."""
    if not url_parts:
        return True
    if url_parts[0] in state.BLOCKED_ROOT_NAMES:
        return False
    for part in url_parts:
        if part in ("", ".", "..") or "\\" in part or _is_secret_name(part):
            return False

    try:
        resolved = fs_path.resolve()
    except (OSError, ValueError):
        # ValueError covers an embedded NUL byte ("lstat: embedded null
        # character in path"), which must be a clean 403, not a dropped socket.
        return False

    # Allow static UI assets served from packaged _assets/ or CODE_DIR
    rel = "/".join(url_parts)
    if rel in STATIC_ASSETS:
        code_asset = _static_asset_path(rel).resolve()
        if resolved == code_asset:
            return True

    root_res, briefs_res, wt_res = _allowed_roots()
    head = url_parts[0]
    if head == "briefs":
        allowed = briefs_res
    elif head == "worktrees":
        allowed = wt_res
    else:
        allowed = root_res
    if allowed is None:
        return False
    if not resolved.is_relative_to(allowed):
        return False
    rel_parts = resolved.relative_to(allowed).parts
    if any(_is_secret_name(p) for p in rel_parts):
        return False
    return True


class _ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def server_bind(self):
        # Skip HTTPServer's socket.getfqdn("127.0.0.1"), which can block
        # 5-15s on macOS reverse-DNS/mDNS before listen() is called.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class SafeBoardHandler(http.server.SimpleHTTPRequestHandler):
    """Read-only HTTP handler blocking dotfiles, secrets, and out-of-tree symlinks."""

    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
    }

    def translate_path(self, path):
        raw = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
        parts = [p for p in raw.split("/") if p]
        if not parts:
            cand = state.ROOT / "index.html"
            if cand.exists():
                return str(cand)
            return str(_static_asset_path("index.html"))
        rel = "/".join(parts)
        if rel in STATIC_ASSETS:
            cand = state.ROOT / rel
            if cand.exists():
                return str(cand)
            return str(_static_asset_path(rel))
        return super().translate_path(path)

    def _url_parts(self):
        raw = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if "\\" in raw:
            return None
        return [p for p in raw.split("/") if p]

    def _check_access(self):
        parts = self._url_parts()
        if parts is None:
            return False
        fs_path = pathlib.Path(self.translate_path(self.path))
        return _is_path_allowed(parts, fs_path)

    def do_GET(self):
        if self._url_parts() == [live.EVENTS_PATH]:
            live.serve(self, state.ROOT, _is_path_allowed)
            return
        super().do_GET()

    def send_head(self):
        if self._url_parts() == ["health.json"]:
            # Synthetic read-only endpoint; never serves file contents, never mutates state.
            try:
                body = json.dumps(health.collect()).encode("utf-8")
            except Exception:
                self.send_error(500, "Internal Server Error")
                return None
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return io.BytesIO(body)
        if not self._check_access():
            self.send_error(403, "Forbidden")
            return None
        return super().send_head()

    def list_directory(self, path):
        parts = self._url_parts()
        if parts is None or not _is_path_allowed(parts, pathlib.Path(path)):
            self.send_error(403, "Forbidden")
            return None
        try:
            entries = sorted(os.listdir(path), key=lambda s: s.lower())
        except OSError:
            self.send_error(404, "No permission to list directory")
            return None

        dir_path = pathlib.Path(path)
        items = []
        for name in entries:
            if not _is_path_allowed(parts + [name], dir_path / name):
                continue
            full = dir_path / name
            display = name + ("/" if full.is_dir() else "")
            href = urllib.parse.quote(name, errors="surrogatepass") + ("/" if full.is_dir() else "")
            items.append(f'<li><a href="{href}">{html.escape(display, quote=False)}</a></li>')

        title = html.escape(urllib.parse.unquote(urllib.parse.urlsplit(self.path).path), quote=False)
        body = (
            f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title></head>"
            f"<body><h2>Index of {title}</h2><hr><ul>{''.join(items)}</ul><hr></body></html>\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        return io.BytesIO(body)

    def log_message(self, format, *args):
        return


def _is_board_pid(pid):
    proc_cmd = pathlib.Path(f"/proc/{pid}/cmdline")
    if proc_cmd.exists():
        try:
            cmdline = proc_cmd.read_bytes().decode("utf-8", "ignore")
        except OSError:
            return False
    else:
        try:
            r = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode != 0:
                return False
            cmdline = r.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    return ("_httpd" in cmdline and ("agent_monitor" in cmdline or "board" in cmdline)) or ("http.server" in cmdline and ".team-status" in cmdline)


def stop_server():
    stopped = False
    if state.PID_FILE.exists():
        try:
            pid = int(state.PID_FILE.read_text().strip())
            if _is_board_pid(pid):
                os.kill(pid, signal.SIGTERM)
                for _ in range(30):
                    if not _is_board_pid(pid):
                        break
                    time.sleep(0.05)
                stopped = True
        except (ValueError, OSError):
            pass
        try:
            state.PID_FILE.unlink()
        except OSError:
            pass
    return stopped


def cmd_stop(_a):
    if stop_server():
        print("stopped board server")
    else:
        print("no tracked board server running")
    print(watcher_ctl.watcher_summary(state.ROOT))


def _index_ticker():
    """Refresh the index/alerts while a live batch exists; the HTTP handler stays read-only."""
    while True:
        try:
            state.refresh_index_if_stale()
        except Exception:
            pass
        time.sleep(max(0.05, state.index_refresh_ms() / 1000))


def cmd_httpd(a):
    if not a:
        state.die("_httpd needs <port>")
    port = int(a[0])
    ensure_links()
    state.PID_FILE.write_text(f"{os.getpid()}\n")

    def _handler(*args, **kwargs):
        return SafeBoardHandler(*args, directory=str(state.ROOT), **kwargs)

    httpd = _ReusableThreadingHTTPServer(("127.0.0.1", port), _handler)

    def _shutdown(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    threading.Thread(target=_index_ticker, name="board-index-ticker", daemon=True).start()
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        try:
            if state.PID_FILE.exists() and state.PID_FILE.read_text().strip() == str(os.getpid()):
                state.PID_FILE.unlink()
        except OSError:
            pass


def _ensure_server(restart=False, exclude_batch=None, request_port=None):
    ports, spec = _configured_ports()
    requested = None
    if request_port is not None:
        try:
            requested = int(request_port)
        except (TypeError, ValueError):
            state.die(f"--port needs an integer, got {request_port!r}")
        if requested not in ports:
            state.die(f"--port {requested} not in configured ports {spec}")
    port_file = state.ROOT / "port"
    ensure_links()

    def listening(port):
        with socket.socket() as s:
            s.settimeout(0.2)
            return s.connect_ex(("127.0.0.1", port)) == 0

    if restart:
        others = [bid for bid, doc in state.iter_batches(exclude=exclude_batch) if state.is_live_batch(doc)]
        if others:
            print(
                f"board: warning: restarting shared server while other active batch(es) exist: {', '.join(others)}",
                file=sys.stderr,
            )
        stop_server()

    port = None
    if not restart and port_file.exists():
        try:
            cand = int(port_file.read_text().strip())
        except ValueError:
            cand = None
        if cand is not None and cand in ports and listening(cand) and (
            requested is None or cand == requested
        ):
            port = cand
    if port is None and requested is not None and not restart and listening(requested):
        port = requested
    if port is None:
        preferred = []
        if requested is not None:
            preferred.append(requested)
        elif port_file.exists():
            try:
                cand = int(port_file.read_text().strip())
                if cand in ports:
                    preferred.append(cand)
            except ValueError:
                pass
        for cand in preferred + [p for p in ports if p not in preferred]:
            if not listening(cand):
                port = cand
                break
        if port is None:
            state.die(f"no free port in {spec}")
        port_file.write_text(str(port) + "\n")
        env = dict(os.environ)
        env["AGENT_MONITOR_DIR"] = str(state.ROOT)
        board_script = state.CODE_DIR / "board"
        cmd = (
            [sys.executable, str(board_script), "_httpd", str(port)]
            if board_script.is_file()
            else [sys.executable, "-m", "agent_monitor", "_httpd", str(port)]
        )
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True,
        )
        for _ in range(50):
            if listening(port):
                break
            time.sleep(0.1)
        else:
            state.die("server did not start")
    if not port_file.exists() or port_file.read_text().strip() != str(port):
        port_file.write_text(str(port) + "\n")
    return port


def _warn_if_no_collector():
    """Warn once on stderr when live batches exist but no watcher writes them.

    Auto-start (`watcher_ctl.ensure_watcher`, EX-IDEA-023) usually provides one;
    with `--no-watcher` (or a failed start) nothing writes the board, and a
    silent page is the worst outcome while a loud one is not.
    """
    try:
        col = health.collector_status()
    except Exception:
        return
    if (col.get("live_batches") or 0) <= 0:
        return
    if col.get("state") not in ("off", "stale"):
        return
    fix = col.get("fix") or "adapters/opencode_watcher.py start --board .team-status/board"
    print(
        "board: warning: no harness watcher is running for this workspace — "
        f"lane activity and tokens will not update; fix: {fix}",
        file=sys.stderr,
    )


def cmd_serve(a):
    rest, opted_out = watcher_ctl.split_no_watcher(a)
    port_arg, rest = _parse_port_arg(rest)
    restart = "--restart" in rest
    rest = [x for x in rest if x != "--restart"]
    batch = rest[0] if rest and not rest[0].startswith("-") else state.current_batch()
    port = _ensure_server(restart=restart, exclude_batch=batch, request_port=port_arg)
    if not watcher_ctl.disabled(opted_out=opted_out):
        watcher_ctl.ensure_watcher(state.ROOT)
    print(f"http://127.0.0.1:{port}/?batch={batch}")
    _warn_if_no_collector()


def cmd_monitor(a):
    rest, opted_out = watcher_ctl.split_no_watcher(a)
    port_arg, rest = _parse_port_arg(rest)
    restart = "--restart" in rest
    rest = [x for x in rest if x != "--restart"]
    state.lock()
    state.rebuild_index()
    port = _ensure_server(restart=restart, request_port=port_arg)
    if not watcher_ctl.disabled(opted_out=opted_out):
        watcher_ctl.ensure_watcher(state.ROOT)
    print(f"http://127.0.0.1:{port}/")
    _warn_if_no_collector()
