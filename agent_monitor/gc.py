"""`board gc`: archive old done batches, prune one session binding, or retire one done batch."""
import gzip
import shutil
import time

from . import modes, state
from .commands import _parse_flags

GC_USAGE = '[--older-than DAYS] [--session SID] [--batch ID] [--dry-run]'


def _gc_archive(name):
    """Gzip one batch's status.json into archive/ and remove its directory."""
    adir = state.ROOT / "archive"
    adir.mkdir(exist_ok=True)
    gz = adir / f"{name}.json.gz"
    with gzip.open(gz, "wb") as fh:
        fh.write(state.status_path(name).read_bytes())
    if not gz.is_file(): state.die(f"failed to archive {name}")
    shutil.rmtree(state.ROOT / name)
    return gz


def _gc_binding(sid, bid):
    """Prune one session binding, or retire one done batch named by id."""
    state.lock()
    sess = state.bindings()
    now_ms = int(time.time() * 1000)
    cur = state.CUR.read_text().strip() if state.CUR.exists() else ""
    batches = dict(state.iter_batches())
    if sid is not None:
        if sid not in sess:
            state.die(f"session {sid!r} is not bound to any batch")
        batch = sess[sid]
        doc = batches.get(batch)
        if doc is not None and not doc.get("done"):
            state.die(
                f"refusing to prune session {sid!r}: batch {batch!r} is open "
                f"(use --batch only after done)"
            )
        dangling = doc is None
        pruned = {k: v for k, v in sess.items() if k != sid}
        if modes.dry():
            if modes.json_mode():
                modes.suppress(state.SESS)
                plan = {
                    "count": 1,
                    "prune_sessions": [sid],
                    "clear_current": "",
                    "candidates": [{"batch": batch, "sessions": [sid]}],
                }
                modes.finish("gc", "", plan)
                return
            suffix = ", dangling" if dangling else ""
            print(f"would prune session {sid} (batch {batch}{suffix})")
            print("1 session binding would be pruned; nothing written")
            return
        state.save(state.SESS, pruned, keep_ts=True)
        modes.finish("gc", f"pruned session {sid} (batch {batch})")
        return
    doc = batches.get(bid)
    if doc is None:
        state.die(f"no such batch {bid!r}")
    if not doc.get("done"):
        state.die(f"refusing to retire open batch {bid!r}")
    gz = state.ROOT / "archive" / f"{bid}.json.gz"
    bound = sorted(k for k, v in sess.items() if v == bid)
    pruned = {k: v for k, v in sess.items() if v != bid}
    clears_current = cur == bid
    age_days = round((now_ms - (doc.get("ts") or 0)) / 86400000, 1)
    if modes.dry():
        if modes.json_mode():
            modes.suppress(gz)
            modes.suppress(state.SESS)
            if clears_current: modes.suppress(state.CUR)
            plan = {
                "count": 1,
                "prune_sessions": bound,
                "clear_current": bid if clears_current else "",
                "candidates": [{"batch": bid, "age_days": age_days,
                                "sessions": bound, "clears_current": clears_current}],
            }
            modes.finish("gc", "", plan)
            return
        print(f"would archive {bid} (done, {age_days:.1f}d)")
        if bound: print(f"would prune session bindings: {', '.join(bound)}")
        if clears_current: print(f"would clear current ({bid})")
        print("1 batch(es) would be archived; nothing written")
        return
    _gc_archive(bid)
    if len(pruned) != len(sess): state.save(state.SESS, pruned, keep_ts=True)
    if clears_current:
        state.CUR.unlink()
    state.rebuild_index()
    modes.finish("gc", f"archived 1 batch(es) -> {state.ROOT / 'archive'}")


def cmd_gc(a):
    opts = _parse_flags(a, {"older_than", "session", "batch"}, "gc", GC_USAGE,
                        defaults={"older_than": "7", "session": None, "batch": None})
    if opts["session"] is not None and opts["batch"] is not None:
        state.die("--session and --batch are mutually exclusive")
    if opts["session"] is not None or opts["batch"] is not None:
        _gc_binding(opts["session"], opts["batch"])
        return
    try: days = float(opts["older_than"])
    except ValueError: days = 0
    if not days > 0: state.die(f"--older-than must be positive days, got {opts['older_than']!r}")
    state.lock()
    now_ms = int(time.time() * 1000)
    owned = set(state.bindings().values())
    cands = sorted((name, doc) for name, doc in state.iter_batches()
                   if doc.get("done") and name not in owned and not state.is_live_batch(doc, now_ms)
                   and now_ms - (doc.get("ts") or 0) > days * 86400 * 1000)
    if modes.dry():
        sess = state.bindings()
        cur = state.CUR.read_text().strip() if state.CUR.exists() else ""
        if modes.json_mode():
            for name, _doc in cands:
                modes.suppress(state.ROOT / "archive" / f"{name}.json.gz")
            plan = {
                "count": len(cands),
                "prune_sessions": sorted(sid for sid, b in sess.items() if b in dict(cands)),
                "clear_current": cur if cur in dict(cands) else "",
                "candidates": [
                    {"batch": name,
                     "age_days": round((now_ms - (doc.get("ts") or 0)) / 86400000, 1),
                     "sessions": sorted(sid for sid, b in sess.items() if b == name),
                     "clears_current": name == cur}
                    for name, doc in cands
                ],
            }
            modes.finish("gc", "", plan)
            return
        for name, doc in cands:
            print(f"would archive {name} (done, {(now_ms - (doc.get('ts') or 0)) / 86400000:.1f}d)")
        drop = sorted(sid for sid, b in sess.items() if b in dict(cands))
        if drop: print(f"would prune session bindings: {', '.join(drop)}")
        if cur in dict(cands): print(f"would clear current ({cur})")
        print(f"{len(cands)} batch(es) would be archived; nothing written")
        return
    archived, adir = [], state.ROOT / "archive"
    for name, _doc in cands:
        _gc_archive(name)
        archived.append(name)
    sess = state.bindings()
    pruned = {sid: b for sid, b in sess.items() if b not in archived}
    if len(pruned) != len(sess): state.save(state.SESS, pruned, keep_ts=True)
    cur = state.CUR.read_text().strip() if state.CUR.exists() else ""
    if cur in archived:
        state.CUR.unlink()
    state.rebuild_index()
    modes.finish("gc", f"archived {len(archived)} batch(es) -> {adir}" if archived else "nothing to archive")
