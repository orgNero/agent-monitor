"""Write-time alert rules for the board: stuck lanes, stale heartbeats, dead sessions.

`evaluate_and_notify()` runs inside `state.rebuild_index()` (every board write) and
in periodic stale-index refreshes (`state.refresh_index_if_stale()`, driven by the
monitor server ticker and watcher daemons), and adds an additive `alerts` array to
batches.json. Rules are a pure function of the current status.json docs; episodes
persist via cooldown carry-over of `notified_at` in the previous index — there is no
separate alert state file.

Notifiers (webhook/desktop) are optional, env-configured, best-effort, and
allowlist-redacted: only batch, lane, kind, reason, since, age_ms ever leave the
process — never activity/note/evidence/items text, paths, or env values.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

from . import state

COOLDOWN_ENV = "BOARD_ALERT_COOLDOWN_MS"
DEFAULT_COOLDOWN_MS = 900000
WEBHOOK_ENV = "BOARD_ALERT_WEBHOOK_URL"
DESKTOP_ENV = "BOARD_ALERT_DESKTOP"
NOTIFY_TIMEOUT_S = 2

# reason -> (label, css class); advisory only — the UI mapping lives in
# ui/board_logic.js ALERT_RECORD_LABELS
REASON_LABELS = {
    "stuck": ("STUCK", "warn"),
    "heartbeat": ("HEARTBEAT STALE", "warn"),
    "dead-session": ("DEAD SESSION", "err"),
    "budget-warn": ("BUDGET 80%", "warn"),
    "budget-hard": ("BUDGET EXCEEDED", "err"),
}


def _cooldown_ms():
    try:
        val = int(os.environ.get(COOLDOWN_ENV) or "")
    except ValueError:
        val = 0
    return val if val > 0 else DEFAULT_COOLDOWN_MS


def _watchers_alive():
    """True when any watcher pid file under state.ROOT names a live process."""
    try:
        from . import health  # lazy: health imports state; avoids an import cycle
        for pid_name, _name, marker, subcommand in health.WATCHERS:
            try:
                pid = int((state.ROOT / pid_name).read_text().strip())
            except (OSError, ValueError):
                continue
            if health._pid_alive(pid, (marker, subcommand)):
                return True
        return False
    except Exception:
        return False


def _dead_watcher_evidence():
    """True when a watcher pid file exists but no watcher pid is alive.

    A pid file is positive evidence a watcher ran; its dead pid means the
    watcher stopped, so a session-owned lane with a stale heartbeat is
    presumed dead. With no pid file at all the condition stays a plain
    `heartbeat` alert (the brief's test plan: dead pid escalates).
    """
    try:
        from . import health
        present = any((state.ROOT / pid_name).is_file() for pid_name, *_ in health.WATCHERS)
    except Exception:
        return False
    return present and not _watchers_alive()


def evaluate(now_ms):
    """Pure evaluation: one record per (batch, lane) alerting on a live batch.

    Precedence per lane: dead-session > heartbeat > stuck. Terminal lanes
    (state.TERMINAL_STATES), done batches, and non-live batches never alert.
    """
    records = []
    dead_watcher = None
    for bid, doc in state.iter_batches():
        if doc.get("done") or not state.is_live_batch(doc, now_ms):
            continue
        batch = doc.get("batch") or bid
        kind = doc.get("kind") or "team"
        for lane in doc.get("lanes") or []:
            if lane.get("state", "q") in state.TERMINAL_STATES:
                continue
            hb = lane.get("heartbeat_at") or 0
            at = lane.get("at") or 0
            hb_stale = bool(hb) and now_ms - hb >= state.THRESHOLDS["heartbeat_warn_ms"]
            stuck = bool(at) and now_ms - at >= state.THRESHOLDS["stuck_ms"]
            reason, since = "", 0
            if hb_stale and lane.get("session"):
                if dead_watcher is None:
                    dead_watcher = _dead_watcher_evidence()
                if dead_watcher:
                    reason, since = "dead-session", hb
            if not reason and hb_stale:
                reason, since = "heartbeat", hb
            if not reason and stuck:
                reason, since = "stuck", at
            if reason:
                records.append({
                    "batch": batch,
                    "lane": lane.get("id", ""),
                    "kind": kind,
                    "reason": reason,
                    "since": since,
                })
    records.extend(_budget_records(now_ms))
    return records


def _budget_records(now_ms):
    """Batch-level budget alerts: lane "ALL", one record per batch per kind.

    Token budget counts in+out only; the cost budget fires only when at least
    one usage record is priceable. Lane "ALL" keeps the `_previous_alerts()`
    cooldown carry-over working (it requires a truthy lane).
    """
    from . import pricing  # lazy: pricing is pure; alerts<->state cycle guard
    prices = pricing.load_prices(state.ROOT)
    records = []
    for bid, doc in state.iter_batches():
        if doc.get("done") or not state.is_live_batch(doc, now_ms):
            continue
        budget, budget_cost, total_in_out, cost, has_cost = pricing.budget_totals(doc, prices)
        if budget is None and budget_cost is None:
            continue
        since = 0
        for rec in (doc.get("usage") or {}).values():
            if not isinstance(rec, dict):
                continue
            at = rec.get("at")
            if isinstance(at, (int, float)) and at > since:
                since = int(at)
        batch = doc.get("batch") or bid
        kind = doc.get("kind") or "team"
        for _reason, limit, value in (
            ("tokens", budget, total_in_out),
            ("cost", budget_cost, cost if has_cost else None),
        ):
            if limit is None or value is None:
                continue
            if value >= limit:
                alert_reason = "budget-hard"
            elif value >= 0.8 * limit:
                alert_reason = "budget-warn"
            else:
                continue
            records.append({
                "batch": batch,
                "lane": "ALL",
                "kind": kind,
                "reason": alert_reason,
                "since": since,
            })
    return records


def _previous_alerts():
    """Map (batch, lane, reason) -> previous record from the on-disk index."""
    try:
        payload = json.loads(state.INDEX_FILE.read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    out = {}
    for rec in payload.get("alerts") or []:
        if isinstance(rec, dict) and rec.get("batch") and rec.get("lane"):
            out[(rec["batch"], rec["lane"], rec.get("reason"))] = rec
    return out


def _notifiers_configured():
    return bool(os.environ.get(WEBHOOK_ENV, "").strip() or os.environ.get(DESKTOP_ENV, "").strip())


def _fmt_age(ms):
    ms = max(0, int(ms))
    m = ms // 60000
    if m < 60:
        return f"{m}m"
    h = m // 60
    if h < 24:
        return f"{h}h{m % 60:02d}m"
    return f"{h // 24}d{h % 24:02d}h"


def _notify_webhook(rec, now_ms):
    url = os.environ.get(WEBHOOK_ENV, "").strip()
    if not url:
        return
    age_ms = now_ms - rec["since"]
    payload = {
        "text": f"board alert: {rec['reason']} {rec['batch']}/{rec['lane']} ({_fmt_age(age_ms)})",
        "batch": rec["batch"],
        "lane": rec["lane"],
        "kind": rec["kind"],
        "reason": rec["reason"],
        "since": rec["since"],
        "age_ms": age_ms,
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=NOTIFY_TIMEOUT_S):
            pass
    except Exception:
        pass  # best-effort: never fail a board command on notifier errors


def _applescript_literal(text):
    """Escape `text` for interpolation into an AppleScript string literal.

    Backslash first, then quote, then CR/LF, so the escapes just introduced are
    never doubled; the result contains no raw CR/LF (`osascript` would reject
    the script and silently drop the notification).
    """
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _notify_desktop(rec, now_ms):
    if not os.environ.get(DESKTOP_ENV, "").strip():
        return
    title = "board alert"
    body = f"{rec['reason']} {rec['batch']}/{rec['lane']} ({_fmt_age(now_ms - rec['since'])})"
    try:
        subprocess.run(
            ["notify-send", title, body],
            capture_output=True, timeout=NOTIFY_TIMEOUT_S,
        )
        return
    except (OSError, subprocess.SubprocessError):
        pass
    if sys.platform == "darwin":
        script = (
            f'display notification "{_applescript_literal(body)}"'
            f' with title "{_applescript_literal(title)}"'
        )
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=NOTIFY_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return  # must return: `proc` is unbound otherwise
        rc = getattr(proc, "returncode", 0)
        if isinstance(rc, int) and rc != 0:
            print(f"board: desktop alert not delivered (osascript rc={rc})", file=sys.stderr)


def evaluate_and_notify(now_ms):
    """Evaluate, carry cooldown `notified_at` forward, notify fresh records.

    Callers are board writes (`state.rebuild_index`) and periodic stale-index
    refreshes (`state.refresh_index_if_stale`). A record whose
    (batch, lane, reason) was notified within the cooldown window keeps its old
    `notified_at` and is not re-notified, so repeated refreshes never duplicate
    records or re-notify (no alert storm).
    """
    records = evaluate(now_ms)
    prev = _previous_alerts()
    cooldown_ms = _cooldown_ms()
    notify = _notifiers_configured()
    for rec in records:
        old = prev.get((rec["batch"], rec["lane"], rec["reason"])) or {}
        old_at = old.get("notified_at")
        if isinstance(old_at, (int, float)) and 0 <= now_ms - old_at < cooldown_ms:
            rec["notified_at"] = old_at
        elif notify:
            _notify_webhook(rec, now_ms)
            _notify_desktop(rec, now_ms)
            rec["notified_at"] = now_ms
    return records


def print_active(now_ms=None):
    """Print one line per alert currently recorded in the on-disk index."""
    try:
        payload = json.loads(state.INDEX_FILE.read_text())
    except (OSError, ValueError):
        return
    alerts = [r for r in payload.get("alerts") or [] if isinstance(r, dict)]
    if not alerts:
        return
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    print(f"ACTIVE ALERTS ({len(alerts)}):")
    for rec in alerts:
        since = rec.get("since") or 0
        age = _fmt_age(now_ms - since) if since else "?"
        print(f"  [{rec.get('reason', '?')}] {rec.get('batch', '?')}/{rec.get('lane', '?')} ({age})")