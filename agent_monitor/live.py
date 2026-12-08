"""Read-only Server-Sent Events stream: stat-only change deltas for `/events`.

The stream carries the batch directory name and `st_mtime_ns` only; file
contents never leave the server. `batches.json` stays the client's
initial-render source of truth.
"""
import json
import pathlib
import select
import socket
import stat
import threading
import time

EVENTS_PATH = "events"
POLL_SEC = 1.0
HEARTBEAT_SEC = 10.0
RETRY_MS = 3000
MAX_WATCH = 64
# Snapshot key for the index mtime; batch directory names are never empty.
INDEX_KEY = ""

_ACTIVE = 0
_LOCK = threading.Lock()


def active_streams():
    """Number of streams currently held open (test/observability only)."""
    with _LOCK:
        return _ACTIVE


def _adjust(delta):
    global _ACTIVE
    with _LOCK:
        _ACTIVE += delta


def read_index(root):
    """Read `batches.json` once: `(index_mtime_ns, live_batch_dir_names)`.

    Missing or corrupt index yields `(0, [])`; rows with truthy `done` are
    skipped and the watch list is capped at `MAX_WATCH` (read at call time).
    """
    root = pathlib.Path(root)
    index_path = root / "batches.json"
    try:
        mtime_ns = index_path.stat().st_mtime_ns
        doc = json.loads(index_path.read_text())
    except (OSError, ValueError):
        return 0, []
    rows = doc.get("batches") if isinstance(doc, dict) else None
    batches = []
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or row.get("done"):
                continue
            name = row.get("batch")
            if not isinstance(name, str) or not name or name in batches:
                continue
            batches.append(name)
            if len(batches) >= MAX_WATCH:
                break
    return mtime_ns, batches


def scan(root, batches, allowed):
    """Stat only: map batch dir name -> status.json mtime_ns for allowed files."""
    root = pathlib.Path(root)
    stats = {}
    for name in batches:
        path = root / name / "status.json"
        try:
            if not allowed([name, "status.json"], path):
                continue
            st = path.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        stats[name] = st.st_mtime_ns
    return stats


def diff(prev, cur):
    """Compare snapshots (`INDEX_KEY` -> index ns, name -> status ns)."""
    events = []
    if cur.get(INDEX_KEY, 0) != prev.get(INDEX_KEY, 0):
        events.append(("index", "", cur.get(INDEX_KEY, 0)))
    for name in sorted(n for n in cur if n != INDEX_KEY):
        mtime_ns = cur[name]
        if prev.get(name) != mtime_ns:
            events.append(("batch", name, mtime_ns))
    return events


def frame(kind, batch, mtime_ns):
    """Encode one SSE frame; `json.dumps` keeps hostile names on one line."""
    if kind == "index":
        payload = {"mtime_ns": int(mtime_ns)}
    else:
        payload = {"batch": batch, "mtime_ns": int(mtime_ns)}
    data = json.dumps(payload, sort_keys=True)
    return ("event: " + kind + "\ndata: " + data + "\n\n").encode("utf-8")


def _write(handler, data):
    handler.wfile.write(data)
    handler.wfile.flush()


def _peer_closed(conn):
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return False
        return conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _index_mtime(root):
    try:
        return (root / "batches.json").stat().st_mtime_ns
    except OSError:
        return 0


def serve(handler, root, allowed):
    """Stream deltas until the peer disconnects; always closes the connection."""
    root = pathlib.Path(root)
    _adjust(1)
    handler.protocol_version = "HTTP/1.1"
    handler.close_connection = True
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()
        _write(handler, ("retry: " + str(RETRY_MS) + "\n\n").encode("utf-8"))
        _write(handler, b": ready\n\n")

        index_ns, batches = read_index(root)
        snapshot = scan(root, batches, allowed)
        snapshot[INDEX_KEY] = index_ns
        last_beat = time.monotonic()

        while True:
            time.sleep(POLL_SEC)
            if _peer_closed(handler.connection):
                break
            index_ns = _index_mtime(root)
            if index_ns != snapshot[INDEX_KEY]:
                read_ns, batches = read_index(root)
                _write(handler, frame("index", "", index_ns or read_ns))
                # Silent re-baseline: the client refetches the index itself.
                snapshot = scan(root, batches, allowed)
                snapshot[INDEX_KEY] = read_ns or index_ns
                last_beat = time.monotonic()
                continue
            current = scan(root, batches, allowed)
            current[INDEX_KEY] = snapshot[INDEX_KEY]
            for kind, batch, mtime_ns in diff(snapshot, current):
                _write(handler, frame(kind, batch, mtime_ns))
            snapshot = current
            if time.monotonic() - last_beat >= HEARTBEAT_SEC:
                _write(handler, b": ping\n\n")
                last_beat = time.monotonic()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            handler.close_connection = True
        finally:
            _adjust(-1)
