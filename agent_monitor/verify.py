"""Advisory merge-readiness: verify pinned base SHAs with read-only git queries.

`board verify-base <batch> [--lane L]` compares each done lane's pinned
`<branch>@<sha>` base (from `repos{}` / `base` in status.json) against the
current tip of that branch in the repo, records the outcome as `lane.verify`
plus a `verify` history entry, and warns when the base moved after
registration. Advisory only: it never blocks `--done` / `A=e` and never
mutates git — `rev-parse` exclusively, no merge/checkout/stash.
"""
import pathlib
import subprocess
import time

from . import commands, profile, state

VERIFY_USAGE = "<batch> [--lane L]"
VERIFY_RESULTS = ("ok", "moved", "unknown")


def _git_rev_parse(path, *args):
    """Read-only `git -C <path> rev-parse ...`; returns stripped stdout or ''."""
    try:
        r = subprocess.run(
            ["git", "-C", str(path), "rev-parse", *args],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0:
        return ""
    return r.stdout.strip()


def _resolve_repo_path(name, lane, prof):
    """Repo path: profile repos{name}.path when a profile exists, else the lane worktree."""
    if prof is not None:
        entry = (prof.get("repos") or {}).get(name)
        if isinstance(entry, dict) and entry.get("path"):
            return profile._expand_path(entry["path"], prof["workspace_root"])
    wt = lane.get("worktree") or ""
    if wt and pathlib.Path(wt).is_dir():
        return pathlib.Path(wt)
    return None


def _record(lane, result, branch, pinned, base_tip, head, reason, now, ts_str):
    lane["verify"] = {
        "at": now, "t": ts_str, "result": result,
        "branch": branch, "pinned": pinned, "base_tip": base_tip,
        "head": head, "reason": reason,
    }
    lane.setdefault("history", []).append(
        {"at": now, "t": ts_str, "kind": "verify", "result": result}
    )
    line = (
        f"VERIFY: {lane['id']} {result} base {branch or '?'} "
        f"tip {base_tip or '?'} pinned {pinned or '?'}"
    )
    if reason:
        line += f" ({reason})"
    print(line)
    if result == "moved":
        print("WARN: base moved after registration — advisory only, re-check before merging")


def _verify_lane(d, lane, prof, now, ts_str):
    name = lane.get("repo") or ""
    base_str = (d.get("repos") or {}).get(name, "")
    if not name or name == d.get("repo"):
        base_str = base_str or d.get("base", "")
    branch, pinned = "", ""
    if base_str and "@" in base_str:
        branch, pinned = base_str.rsplit("@", 1)
    if not branch or not pinned:
        _record(lane, "unknown", branch, pinned, "", "", "no base registered", now, ts_str)
        return "unknown"
    repo_path = _resolve_repo_path(name, lane, prof)
    if repo_path is None:
        _record(lane, "unknown", branch, pinned, "", "", "repo path unresolved", now, ts_str)
        return "unknown"
    base_tip = _git_rev_parse(repo_path, "--short", branch)
    repo_head = _git_rev_parse(repo_path, "--short", "HEAD")
    wt = lane.get("worktree") or ""
    wt_head = _git_rev_parse(wt, "--short", "HEAD") if wt and wt != str(repo_path) else ""
    if not base_tip:
        _record(lane, "unknown", branch, pinned, "", wt_head or repo_head,
                "base tip unresolved", now, ts_str)
        return "unknown"
    reason = ""
    if base_tip != pinned:
        result = "moved"
    else:
        result = "ok"
        if lane.get("evidence") and wt_head and wt_head != lane["evidence"]:
            reason = f"evidence mismatch (lane {lane['evidence']} vs worktree HEAD {wt_head})"
    _record(lane, result, branch, pinned, base_tip, wt_head or repo_head, reason, now, ts_str)
    return result


def cmd_verify_base(a):
    if not a:
        state.die(f"verify-base needs a batch id; usage: board verify-base {VERIFY_USAGE}")
    batch = a[0]
    opts = commands._parse_flags(a[1:], frozenset({"lane"}), "verify-base", VERIFY_USAGE)
    state.lock()
    p, d = state.load(batch)
    if opts.get("lane"):
        targets = [state.lane_or_die(d, opts["lane"])]
    else:
        targets = [l for l in d["lanes"] if l.get("state") == "d" and l.get("evidence")]
    if not targets:
        print("no lanes ready to merge")
        return 0
    prof = None
    if (state.ROOT / "project.json").exists():
        prof = profile.load_project_profile()
    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    counts = {r: 0 for r in VERIFY_RESULTS}
    for lane in targets:
        counts[_verify_lane(d, lane, prof, now, ts_str)] += 1
    state.save(p, d)
    print(f"VERIFY: {counts['ok']} ok, {counts['moved']} moved, {counts['unknown']} unknown")
    return 0