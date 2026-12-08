"""Reset a failed (x) lane back to queued for a fresh attempt (EX-IDEA-015)."""
import os
import time

from . import events, modes, state
from .commands import _parse_flags

RETRY_USAGE = "board retry LANE [--batch B] [--note T] [--keep-session]"
RETRY_FLAGS = frozenset({"batch", "note"})


def cmd_retry(a):
    """x → q: clear stale evidence/session/heartbeat, append an append-only retry event."""
    if not a or a[0].startswith("--"):
        state.die(f"retry needs a lane id: {RETRY_USAGE}")
    lane_id = a[0]
    opts = _parse_flags(
        a[1:], RETRY_FLAGS, "retry", RETRY_USAGE,
        boolean_flags=("keep_session",),
        defaults={"keep_session": False},
    )

    if opts.get("batch"):
        os.environ["BOARD_BATCH"] = opts["batch"]
    batch = state.current_batch(for_write=True)
    sid = state.session_id()
    if sid:
        owned = state.bindings().get(sid)
        if owned and owned != batch:
            state.die(f"session {sid} owns batch {owned!r}; refusing to mutate {batch!r}")

    state.lock()
    p, d = state.load(batch)
    lane = state.lane_or_die(d, lane_id)
    if sid:
        owner = lane.get("session") or ""
        if owner and owner != sid:
            state.die(
                f"retry rejected: session {sid!r} does not own lane "
                f"{lane['id']!r} in {batch!r} (owner: {owner!r})"
            )

    st = lane.get("state")
    if st != "x":
        state.die(
            f"retry rejected: lane {lane['id']!r} in {batch!r} is in state {st!r}; "
            f"only failed (x) lanes can be retried"
        )

    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    lane["state"] = "q"
    for key in ("evidence", "activity", "heartbeat_at"):
        lane.pop(key, None)
    if not opts["keep_session"]:
        lane.pop("session", None)
    lane["at"] = now

    event = events.append_event(lane, now, ts_str, type="retry", kind="retry",
                                actor=sid or "lead", state="q", **{"from": "x"})
    if opts.get("note"):
        event["note"] = opts["note"]
    if sid:
        event["session"] = sid

    state.save(p, d)
    modes.finish("retry", f"{batch} {lane['id']}={lane['state']} (retried)",
                 {"batch": batch, "lane": lane["id"], "from": "x", "to": "q"})