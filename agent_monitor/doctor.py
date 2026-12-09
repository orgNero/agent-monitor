"""Read-only workspace state validation: `board doctor [--json]`.

Nine checks over `.team-status` (status.json health, dangling sessions, lane
sessions, lane paths, base pins, stale index, lock probe, broken symlinks,
retention). Strictly read-only: never takes the write lock, never rebuilds
the index, never writes any file, and git access is `rev-parse` only. Lock
probing uses a non-blocking flock on a temp-opened handle (the
`health._lock_section()` pattern) so doctor cannot hang and is safe while
server/watchers are active.

Findings carry `severity` (error|warning), `check` slug, `batch`/`lane`
context (nullable), `message`, and a suggested `fix`. Exit 0 when zero
errors (warnings allowed), 1 when any error, 2 for usage errors via
`state.die()`.
"""
import fcntl
import json
import os
import pathlib
import sys
import time

from . import health, profile, state, verify

DOCTOR_USAGE = "[--json]"
AGED_BATCH_MS = 7 * 86400 * 1000


def _finding(severity, check, message, batch=None, lane=None, fix=""):
    return {
        "severity": severity, "check": check,
        "batch": batch, "lane": lane,
        "message": message, "fix": fix,
    }


def _walk_batch_dirs():
    """Candidate batch dirs under state.ROOT (same filter as iter_batches)."""
    try:
        entries = sorted(state.ROOT.iterdir())
    except OSError:
        return []
    out = []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in state.BLOCKED_ROOT_NAMES:
            continue
        out.append((entry.name, entry))
    return out


def _load_status_docs(findings):
    """Check 1: status.json health. Returns {batch: doc} for valid dicts."""
    docs = {}
    for name, path in _walk_batch_dirs():
        sp = path / "status.json"
        if not sp.is_file():
            findings.append(_finding(
                "warning", "orphan-batch",
                f"batch dir {name!r} has no status.json", batch=name))
            continue
        try:
            doc = json.loads(sp.read_text())
        except (OSError, ValueError):
            findings.append(_finding(
                "error", "malformed-status",
                f"{name}/status.json is not valid JSON", batch=name))
            continue
        if not isinstance(doc, dict):
            findings.append(_finding(
                "error", "malformed-status",
                f"{name}/status.json must be a JSON object", batch=name))
            continue
        lanes = doc.get("lanes")
        bad_lanes = not isinstance(lanes, list) or any(
            not isinstance(l, dict) or "state" not in l for l in lanes
        )
        if bad_lanes or "done" not in doc:
            findings.append(_finding(
                "error", "malformed-status",
                f"{name}/status.json missing lanes list, done field, or lane state fields",
                batch=name))
            continue
        docs[name] = doc
    return docs


def _check_dangling_sessions(docs, findings):
    """Check 2: session bindings pointing at missing/unreadable batches."""
    for sid, batch in state.bindings().items():
        if not isinstance(batch, str) or batch in docs:
            continue
        findings.append(_finding(
            "warning", "dangling-session",
            f"session {sid!r} is bound to batch {batch!r} which has no readable status.json",
            batch=batch, fix="board gc --session <sid> or prune the binding from sessions.json"))


def _check_lane_sessions(docs, findings):
    """Check 3: lane sessions absent from bindings() or bound elsewhere."""
    bmap = state.bindings()
    for name, doc in docs.items():
        for lane in doc.get("lanes") or []:
            sid = lane.get("session") or ""
            if not sid:
                continue
            bound = bmap.get(sid)
            if bound is None or bound != name:
                lid = lane.get("id", "?")
                findings.append(_finding(
                    "warning", "unknown-lane-session",
                    f"lane {lid!r} session {sid!r} is not bound to batch {name!r}",
                    batch=name, lane=lid))


def _briefs_source():
    """Briefs dir per server.ensure_links() precedence; None when unresolved."""
    env = os.environ.get("AGENT_MONITOR_BRIEFS") or os.environ.get("BOARD_BRIEFS")
    if env:
        return pathlib.Path(env).expanduser()
    try:
        value = json.loads((state.ROOT / "project.json").read_text())["briefs"]["dir"]
    except (OSError, ValueError, KeyError, TypeError):
        value = None
    if isinstance(value, str) and value.strip():
        return pathlib.Path(value).expanduser()
    root_file = state.ROOT / "briefs-root"
    if root_file.exists():
        try:
            text = root_file.read_text().strip()
        except OSError:
            text = ""
        if text:
            return pathlib.Path(text)
    return None


def _lane_path_candidates(value, root):
    p = pathlib.Path(value).expanduser()
    if p.is_absolute():
        return [p]
    cands = [state.ROOT.parent / p, state.ROOT / p]
    if root is not None:
        cands.append(root / p)
    return cands


def _under(path, root):
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _check_lane_paths(docs, findings):
    """Check 4: lane worktree/brief existence and allowed-root containment."""
    briefs_root = _briefs_source()
    wt_root = profile._worktrees_root()
    for name, doc in docs.items():
        for lane in doc.get("lanes") or []:
            lid = lane.get("id", "?")
            for field, root in (("worktree", wt_root), ("brief", briefs_root)):
                val = (lane.get(field) or "").strip()
                if not val:
                    continue
                existing = next((c for c in _lane_path_candidates(val, root) if c.exists()), None)
                if existing is None:
                    findings.append(_finding(
                        "error", "missing-path",
                        f"lane {lid!r} {field} {val!r} does not exist on disk",
                        batch=name, lane=lid))
                elif root is not None and not _under(existing, root):
                    findings.append(_finding(
                        "warning", "path-outside-roots",
                        f"lane {lid!r} {field} {val!r} resolves outside the allowed roots",
                        batch=name, lane=lid))


def _check_base_pins(docs, findings, prof):
    """Check 5: branch@sha pins — parse, reachability, and tip drift."""
    for name, doc in docs.items():
        for rname, rbase in state._effective_repos(doc).items():
            branch, sep, pinned = str(rbase).rpartition("@")
            if not sep or not branch or not pinned:
                findings.append(_finding(
                    "warning", "bad-base-pin",
                    f"repo {rname!r} base {rbase!r} is not branch@sha", batch=name))
                continue
            if prof is None:
                continue
            lane = next((l for l in doc.get("lanes") or []
                         if isinstance(l, dict) and l.get("repo") == rname), {})
            repo_path = verify._resolve_repo_path(rname, lane, prof)
            if repo_path is None or not pathlib.Path(repo_path).is_dir():
                continue
            if not verify._git_rev_parse(repo_path, "--short", pinned):
                findings.append(_finding(
                    "warning", "base-sha-unreachable",
                    f"repo {rname!r} pinned sha {pinned!r} is not reachable in the repo",
                    batch=name))
                continue
            tip = verify._git_rev_parse(repo_path, "--short", branch)
            if tip and tip != pinned:
                findings.append(_finding(
                    "warning", "base-moved",
                    f"repo {rname!r} branch {branch!r} tip {tip} != pinned {pinned} (advisory)",
                    batch=name))


def _check_stale_index(findings):
    """Check 6: batches.json rows naming directories that no longer exist."""
    try:
        payload = json.loads(state.INDEX_FILE.read_text())
    except (OSError, ValueError):
        return
    rows = payload.get("batches") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        bid = row.get("batch") or ""
        if bid and not (state.ROOT / bid).is_dir():
            findings.append(_finding(
                "warning", "stale-index",
                f"index names batch {bid!r} whose directory is gone",
                batch=bid, fix="board index"))


def _check_lock(findings):
    """Check 7: non-blocking lock probe; stale-lock only when no live holder."""
    try:
        fh = open(state.LOCK, "a+")
    except OSError:
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            pid = int(state.PID_FILE.read_text().strip())
        except (OSError, ValueError):
            pid = 0
        live = bool(pid) and health._pid_alive(pid, ("board",))
        if not live:
            findings.append(_finding(
                "warning", "stale-lock",
                "board lock is held but no live board/server pid was found",
                fix="rm .team-status/.lock after confirming no writers"))
    finally:
        fh.close()


def _check_links(findings):
    """Check 8: briefs/worktrees symlinks whose target is missing."""
    for name, info in health._links_section().items():
        if info["broken"]:
            findings.append(_finding(
                "error", "broken-link",
                f"state.ROOT/{name} is a symlink whose target is missing",
                fix=f"recreate the {name} link (board serve/monitor recreates it)"))


def _check_retention(docs, findings, now_ms):
    """Check 9: done batches older than 7 days, unowned (read-only cmd_gc mirror)."""
    owned = set(state.bindings().values())
    for name, doc in docs.items():
        if not doc.get("done") or name in owned:
            continue
        if state.is_live_batch(doc, now_ms):
            continue
        if now_ms - (doc.get("ts") or 0) > AGED_BATCH_MS:
            findings.append(_finding(
                "warning", "aged-batch",
                f"done batch {name!r} is older than 7 days and unowned",
                batch=name, fix="board gc"))


def _human_line(f):
    ctx = f["batch"] or ""
    if f["lane"]:
        ctx = f"{ctx}/{f['lane']}" if ctx else f["lane"]
    loc = f" [{ctx}]" if ctx else ""
    line = f"{f['severity']}: {f['check']}{loc}: {f['message']}"
    if f["fix"]:
        line += f" (fix: {f['fix']})"
    return line


def cmd_doctor(a):
    as_json = False
    for tok in a:
        if tok == "--json":
            as_json = True
        else:
            state.die(f"unknown doctor flag {tok!r}; use board doctor {DOCTOR_USAGE}")
    now_ms = int(time.time() * 1000)
    findings = []
    docs = {}
    try:
        docs = _load_status_docs(findings)
    except Exception:
        pass
    prof = None
    if (state.ROOT / "project.json").exists():
        try:
            prof = profile.load_project_profile()
        except (SystemExit, Exception):
            prof = None
    for probe in (
        lambda: _check_dangling_sessions(docs, findings),
        lambda: _check_lane_sessions(docs, findings),
        lambda: _check_lane_paths(docs, findings),
        lambda: _check_base_pins(docs, findings, prof),
        lambda: _check_stale_index(findings),
        lambda: _check_lock(findings),
        lambda: _check_links(findings),
        lambda: _check_retention(docs, findings, now_ms),
    ):
        try:
            probe()
        except Exception:
            pass
    findings.sort(key=lambda f: 0 if f["severity"] == "error" else 1)
    counts = {
        "error": sum(1 for f in findings if f["severity"] == "error"),
        "warning": sum(1 for f in findings if f["severity"] == "warning"),
    }
    if as_json:
        print(json.dumps({"ts": now_ms, "counts": counts, "findings": findings}))
    else:
        for f in findings:
            print(_human_line(f))
        print(f"doctor: {counts['error']} error(s), {counts['warning']} warning(s)")
    if counts["error"]:
        sys.exit(1)