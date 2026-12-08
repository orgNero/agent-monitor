"""Rate-limited upstream-drift reporting for the zero-token harness adapters.

A watcher that silently stops matching its harness freezes lanes on `starting`;
drift becomes one rate-limited stderr line plus a per-state JSON file that
`status` renders. Stdlib-only; it does nothing when the harness is healthy.
"""
import json
import os
import pathlib
import sqlite3
import sys
import time

_ADAPTERS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _ADAPTERS_DIR not in sys.path:
    sys.path.insert(0, _ADAPTERS_DIR)

import _common  # noqa: E402

DRIFT_COOLDOWN_SEC = 600.0
DRIFT_MIN_RECORDS = 20
DRIFT_MISS_POLLS = 30
_TRANSIENT_MARKERS = ("locked", "busy", "unable to open database file", "disk i/o")

_REGISTRY = {}


def _count(val):
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


class DriftReporter:
    """One reporter per (state dir, adapter); repeats stay quiet for a cooldown."""

    def __init__(self, state_dir, pid_name, prog, *, now_fn=time.time, stream=None):
        self.state_dir = pathlib.Path(state_dir)
        self.pid_name = pid_name
        self.prog = prog
        self.now_fn = now_fn
        self.stream = stream
        self.path = _common.drift_path(self.state_dir, pid_name)
        self.kind = ""
        self.detail = ""
        self.first_seen_ms = 0
        self.last_seen_ms = 0
        self.last_ok_ms = 0
        self.count = 0
        self._emit_at = 0.0
        self._misses = {}
        self._load()

    def _load(self):
        try:
            doc = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict):
            return
        self.kind = str(doc.get("kind") or "")
        self.detail = str(doc.get("detail") or "")
        self.first_seen_ms = _count(doc.get("first_seen_ms"))
        self.last_seen_ms = _count(doc.get("last_seen_ms"))
        self.last_ok_ms = _count(doc.get("last_ok_ms"))
        self.count = _count(doc.get("count"))
        if self.last_seen_ms:
            self._emit_at = self.last_seen_ms / 1000.0

    def _write(self):
        doc = {
            "adapter": self.prog,
            "kind": self.kind,
            "detail": self.detail,
            "first_seen_ms": self.first_seen_ms,
            "last_seen_ms": self.last_seen_ms,
            "last_ok_ms": self.last_ok_ms,
            "count": self.count,
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(doc))
            os.replace(tmp, self.path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _stream(self):
        return self.stream if self.stream is not None else sys.stderr

    def report(self, kind, detail):
        now = float(self.now_fn())
        now_ms = int(now * 1000)
        same = kind == self.kind and detail == self.detail
        if same and (now - self._emit_at) < DRIFT_COOLDOWN_SEC:
            return False
        if same:
            self.count += 1
        else:
            self.kind, self.detail = kind, detail
            self.first_seen_ms = now_ms
            self.count = 1
        self.last_seen_ms = now_ms
        self._emit_at = now
        age = _common._fmt_stamp_age(self.first_seen_ms, now_ms)
        print(
            f"{self.prog}: drift: {kind}: {detail} "
            f"({self.count}x since {age}; see {self.path})",
            file=self._stream(),
        )
        self._write()
        return True

    def ok(self):
        self.last_ok_ms = int(float(self.now_fn()) * 1000)
        if self.path.exists():
            self._write()

    def note_missing(self, sid):
        misses = self._misses.get(sid, 0) + 1
        self._misses[sid] = misses
        if misses == DRIFT_MISS_POLLS:
            return f"no transcript for session {sid} after {DRIFT_MISS_POLLS} polls"
        return None

    def note_found(self, sid):
        self._misses.pop(sid, None)


def for_state(state_dir, pid_name, prog):
    """Return the process-wide reporter for a state dir (works for `run --once`)."""
    key = (str(state_dir), pid_name)
    reporter = _REGISTRY.get(key)
    if reporter is None or reporter.prog != prog:
        reporter = DriftReporter(state_dir, pid_name, prog)
        _REGISTRY[key] = reporter
    return reporter


def is_transient_sqlite_error(exc):
    """True for lock/IO contention; False means the schema itself moved."""
    text = str(exc).lower()
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def schema_drift_detail(db_path, required):
    """Return a drift detail for a missing required table/column, else None.

    Extra upstream tables and columns are tolerated: only the documented
    read-subset has to exist.
    """
    path = pathlib.Path(db_path)
    if not path.is_file():
        return None
    uri = f"file:{path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    except sqlite3.Error as exc:
        return None if is_transient_sqlite_error(exc) else f"cannot inspect schema: {exc}"
    try:
        for table, columns in required.items():
            try:
                rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            except sqlite3.Error as exc:
                if is_transient_sqlite_error(exc):
                    return None
                return f"cannot inspect schema: {exc}"
            if not rows:
                return f"missing table {table}"
            names = {row[1] for row in rows}
            for column in columns:
                if column not in names:
                    return f"{table} missing column {column}"
        return None
    finally:
        conn.close()


def transcript_drift(snap):
    """Return a drift detail when a transcript parses to nothing, else None."""
    records = snap.get("records") if isinstance(snap, dict) else None
    if not isinstance(records, dict):
        return None
    total = _count(records.get("total"))
    recognized = _count(records.get("recognized"))
    if total < DRIFT_MIN_RECORDS:
        return None
    if recognized == 0:
        return f"unrecognized transcript record types ({total} records)"
    try:
        usage = tuple(int(part or 0) for part in (snap.get("usage") or ()))
    except (TypeError, ValueError):
        usage = ()
    if snap.get("activity") == "starting" and not any(usage):
        return f"no activity or usage parsed from {total} records"
    return None
