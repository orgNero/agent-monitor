"""Diagnostics contract tests: `board doctor` checks and the health payload.

Every doctor check gets a positive and a negative fixture asserting the full
finding tuple `(severity, check, batch, lane, message, fix)`; `cmd_doctor` is
driven for the exit-code rule (0 warnings-only, 1 with errors, 2 usage).
`health.collect()` is pinned to its exact key sets, `_human_lines` is asserted
line-for-line against synthetic payloads, and one loopback request proves the
`/health.json` body is the same payload shape as `collect()`.

In-process only: state path globals are patched per test, every fixture lives
under one `TemporaryDirectory`, git and pid probes are mocked, and nothing
sleeps or polls the wall clock.
"""
import contextlib
import fcntl
import io
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

from agent_monitor import doctor, health, server, state, verify

NOW_MS = 1_700_000_000_000
NOW_S = 1_700_000_000.0
COLLECTOR_KEYS = {
    "state", "running", "last_poll_ms", "live_batches",
    "live_lanes", "unbound", "unbound_count", "fix",
}


class _StateIsolation(unittest.TestCase):
    """Point every state path global at one throwaway tree (never the repo)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.base = pathlib.Path(self._td.name)
        self.root = self.base / "state"
        self.root.mkdir()
        self.briefs_root = self.base / "src-briefs"
        self.wt_root = self.base / "src-worktrees"
        self.briefs_root.mkdir()
        self.wt_root.mkdir()
        for name, value in (
            ("ROOT", self.root),
            ("SESS", self.root / "sessions.json"),
            ("INDEX_FILE", self.root / "batches.json"),
            ("LOCK", self.root / ".lock"),
            ("PID_FILE", self.root / "pid"),
        ):
            patcher = mock.patch.object(state, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {
            "AGENT_MONITOR_BRIEFS": str(self.briefs_root),
            "AGENT_MONITOR_WORKTREES": str(self.wt_root),
        })
        env.start()
        self.addCleanup(env.stop)

    # -- fixtures -----------------------------------------------------------
    def _batch(self, name, doc):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "status.json").write_text(json.dumps(doc))
        return d

    def _raw_batch(self, name, text):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "status.json").write_text(text)
        return d

    def _bindings(self, mapping):
        (self.root / "sessions.json").write_text(json.dumps(mapping))

    def _hold_lock(self):
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def _run_doctor(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                doctor.cmd_doctor(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# Doctor check matrix: one positive + one negative fixture per check.
# ---------------------------------------------------------------------------

class StatusDocsTests(_StateIsolation):
    def test_malformed_orphan_and_non_object_docs(self):
        self._raw_batch("b1", "{")
        (self.root / "b2").mkdir()
        self._raw_batch("b3", "[]")
        self._batch("b4", {"ts": 1, "done": False, "lanes": [{"id": "A", "state": "q"}]})
        findings = []
        docs = doctor._load_status_docs(findings)
        self.assertEqual(
            [(f["severity"], f["check"], f["batch"], f["message"], f["fix"]) for f in findings],
            [
                ("error", "malformed-status", "b1", "b1/status.json is not valid JSON", ""),
                ("warning", "orphan-batch", "b2", "batch dir 'b2' has no status.json", ""),
                ("error", "malformed-status", "b3", "b3/status.json must be a JSON object", ""),
            ],
        )
        self.assertEqual(sorted(docs), ["b4"])
        self.assertEqual(docs["b4"]["lanes"], [{"id": "A", "state": "q"}])
        # Finding tuple shape is pinned, lane stays nullable for doc-level findings
        self.assertEqual(
            set(findings[0]),
            {"severity", "check", "batch", "lane", "message", "fix"},
        )
        self.assertIsNone(findings[0]["lane"])

    def test_missing_done_or_lane_state_is_malformed(self):
        self._batch("b1", {"ts": 1, "lanes": []})
        self._batch("b2", {"ts": 1, "done": False, "lanes": [{"id": "A"}]})
        findings = []
        docs = doctor._load_status_docs(findings)
        self.assertEqual([f["check"] for f in findings], ["malformed-status", "malformed-status"])
        self.assertEqual([f["severity"] for f in findings], ["error", "error"])
        self.assertEqual(docs, {})

    def test_valid_docs_produce_no_findings(self):
        self._batch("b1", {"ts": 1, "done": False, "lanes": [{"id": "A", "state": "r"}]})
        self._batch("b2", {"ts": 2, "done": True, "lanes": []})
        findings = []
        docs = doctor._load_status_docs(findings)
        self.assertEqual(findings, [])
        self.assertEqual(sorted(docs), ["b1", "b2"])


class DanglingSessionTests(_StateIsolation):
    def test_binding_to_missing_batch_warns(self):
        self._bindings({"s": "gone"})
        findings = []
        doctor._check_dangling_sessions({}, findings)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "dangling-session",
            "batch": "gone", "lane": None,
            "message": "session 's' is bound to batch 'gone' which has no readable status.json",
            "fix": "board gc --session <sid> or prune the binding from sessions.json",
        }])

    def test_binding_with_valid_doc_has_no_finding(self):
        self._bindings({"s": "b1", "t": "b1"})
        findings = []
        doctor._check_dangling_sessions({"b1": {"done": False, "lanes": []}}, findings)
        self.assertEqual(findings, [])


class LaneSessionTests(_StateIsolation):
    def test_session_bound_elsewhere_warns(self):
        self._bindings({"s1": "other"})
        doc = {"done": False, "lanes": [{"id": "A", "state": "r", "session": "s1"}]}
        findings = []
        doctor._check_lane_sessions({"b1": doc}, findings)
        self.assertEqual(len(findings), 1)
        self.assertEqual(
            (findings[0]["severity"], findings[0]["check"], findings[0]["batch"], findings[0]["lane"]),
            ("warning", "unknown-lane-session", "b1", "A"),
        )
        self.assertIn("is not bound to batch 'b1'", findings[0]["message"])
        self.assertEqual(findings[0]["fix"], "")

    def test_matching_binding_and_sessionless_lane_are_clean(self):
        self._bindings({"s1": "b1"})
        doc = {"done": False, "lanes": [
            {"id": "A", "state": "r", "session": "s1"},
            {"id": "B", "state": "r"},
        ]}
        findings = []
        doctor._check_lane_sessions({"b1": doc}, findings)
        self.assertEqual(findings, [])


class LanePathTests(_StateIsolation):
    def test_missing_worktree_is_error(self):
        missing = self.root / "no-such-worktree"
        doc = {"done": False, "lanes": [{"id": "A", "worktree": str(missing)}]}
        findings = []
        doctor._check_lane_paths({"b1": doc}, findings)
        self.assertEqual(findings, [{
            "severity": "error", "check": "missing-path",
            "batch": "b1", "lane": "A",
            "message": f"lane 'A' worktree '{missing}' does not exist on disk",
            "fix": "",
        }])

    def test_brief_outside_roots_warns(self):
        outside = self.base / "outside-brief.md"
        outside.write_text("brief")
        doc = {"done": False, "lanes": [{"id": "A", "brief": str(outside)}]}
        findings = []
        doctor._check_lane_paths({"b1": doc}, findings)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "path-outside-roots",
            "batch": "b1", "lane": "A",
            "message": f"lane 'A' brief '{outside}' resolves outside the allowed roots",
            "fix": "",
        }])

    def test_paths_inside_roots_and_empty_fields_are_clean(self):
        wt = self.wt_root / "wt-a"
        wt.mkdir()
        brief = self.briefs_root / "brief-a.md"
        brief.write_text("brief")
        doc = {"done": False, "lanes": [
            {"id": "A", "worktree": str(wt), "brief": str(brief)},
            {"id": "B", "worktree": "", "brief": "   "},
            {"id": "C"},
        ]}
        findings = []
        doctor._check_lane_paths({"b1": doc}, findings)
        self.assertEqual(findings, [])


class BasePinTests(_StateIsolation):
    def _check(self, base, prof, rev_parse):
        doc = {"done": False, "repos": {"r": base},
               "lanes": [{"id": "A", "repo": "r"}]}
        findings = []
        with mock.patch.object(verify, "_resolve_repo_path", return_value=self.root), \
                mock.patch.object(verify, "_git_rev_parse", side_effect=rev_parse) as rev:
            doctor._check_base_pins({"b1": doc}, findings, prof)
        return findings, rev

    def test_base_without_sha_is_bad_pin_and_skips_git(self):
        findings, rev = self._check("main", None, lambda *a: "unexpected")
        self.assertEqual(findings, [{
            "severity": "warning", "check": "bad-base-pin", "batch": "b1", "lane": None,
            "message": "repo 'r' base 'main' is not branch@sha", "fix": "",
        }])
        rev.assert_not_called()

    def test_unreachable_pinned_sha_warns(self):
        calls = []

        def rev_parse(_path, *_args):
            calls.append(_args[-1])
            return ""

        findings, _ = self._check("main@aaa1111", {}, rev_parse)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "base-sha-unreachable", "batch": "b1", "lane": None,
            "message": "repo 'r' pinned sha 'aaa1111' is not reachable in the repo", "fix": "",
        }])
        self.assertEqual(calls, ["aaa1111"])

    def test_moved_branch_tip_warns(self):
        def rev_parse(_path, *_args):
            return "abc9999" if _args[-1] == "main" else "aaa1111"

        findings, _ = self._check("main@aaa1111", {}, rev_parse)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "base-moved", "batch": "b1", "lane": None,
            "message": "repo 'r' branch 'main' tip abc9999 != pinned aaa1111 (advisory)",
            "fix": "",
        }])

    def test_matching_tip_is_clean(self):
        findings, _ = self._check("main@aaa1111", {}, lambda *a: "aaa1111")
        self.assertEqual(findings, [])


class StaleIndexTests(_StateIsolation):
    def test_index_row_with_deleted_dir_warns(self):
        (self.root / "b1").mkdir()
        (self.root / "batches.json").write_text(json.dumps({
            "batches": [{"batch": "gone"}, {"batch": "b1"}, {"batch": None}, "not-a-row"],
        }))
        findings = []
        doctor._check_stale_index(findings)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "stale-index", "batch": "gone", "lane": None,
            "message": "index names batch 'gone' whose directory is gone",
            "fix": "board index",
        }])

    def test_existing_rows_and_unreadable_index_are_clean(self):
        (self.root / "b1").mkdir()
        (self.root / "batches.json").write_text(json.dumps({"batches": [{"batch": "b1"}]}))
        findings = []
        doctor._check_stale_index(findings)
        self.assertEqual(findings, [])
        for payload in ("not json", json.dumps({"batches": "nope"}), json.dumps([1, 2])):
            (self.root / "batches.json").write_text(payload)
            doctor._check_stale_index(findings)
        self.assertEqual(findings, [])


class LockProbeTests(_StateIsolation):
    def test_free_lock_has_no_finding(self):
        findings = []
        doctor._check_lock(findings)
        self.assertEqual(findings, [])

    def test_held_lock_without_pid_file_is_stale(self):
        self._hold_lock()
        findings = []
        doctor._check_lock(findings)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "stale-lock", "batch": None, "lane": None,
            "message": "board lock is held but no live board/server pid was found",
            "fix": "rm .team-status/.lock after confirming no writers",
        }])

    def test_held_lock_with_dead_pid_is_stale(self):
        self._hold_lock()
        (self.root / "pid").write_text("1\n")
        findings = []
        with mock.patch.object(health, "_pid_alive", return_value=False):
            doctor._check_lock(findings)
        self.assertEqual([f["check"] for f in findings], ["stale-lock"])

    def test_held_lock_with_live_board_pid_is_clean(self):
        self._hold_lock()
        (self.root / "pid").write_text("4242\n")
        findings = []
        with mock.patch.object(health, "_pid_alive", return_value=True) as alive:
            doctor._check_lock(findings)
        self.assertEqual(findings, [])
        alive.assert_called_once_with(4242, ("board",))


class BrokenLinkTests(_StateIsolation):
    def test_dangling_briefs_symlink_is_error(self):
        (self.root / "briefs").symlink_to(self.root / "missing-target")
        (self.root / "worktrees").mkdir()
        findings = []
        doctor._check_links(findings)
        self.assertEqual(findings, [{
            "severity": "error", "check": "broken-link", "batch": None, "lane": None,
            "message": "state.ROOT/briefs is a symlink whose target is missing",
            "fix": "recreate the briefs link (board serve/monitor recreates it)",
        }])

    def test_present_links_are_clean(self):
        (self.root / "briefs").mkdir()
        (self.root / "worktrees").mkdir()
        findings = []
        doctor._check_links(findings)
        self.assertEqual(findings, [])


class RetentionTests(_StateIsolation):
    def test_aged_unowned_done_batch_warns(self):
        doc = {"ts": NOW_MS - doctor.AGED_BATCH_MS - 1, "done": True, "lanes": []}
        findings = []
        doctor._check_retention({"b_old": doc}, findings, NOW_MS)
        self.assertEqual(findings, [{
            "severity": "warning", "check": "aged-batch", "batch": "b_old", "lane": None,
            "message": "done batch 'b_old' is older than 7 days and unowned",
            "fix": "board gc",
        }])

    def test_fresh_owned_and_open_batches_are_clean(self):
        self._bindings({"s": "owned"})
        fresh = {"ts": NOW_MS - doctor.AGED_BATCH_MS + 1, "done": True, "lanes": []}
        owned = {"ts": NOW_MS - doctor.AGED_BATCH_MS - 1, "done": True, "lanes": []}
        open_doc = {"ts": NOW_MS - doctor.AGED_BATCH_MS - 1, "done": False, "lanes": []}
        findings = []
        doctor._check_retention(
            {"fresh": fresh, "owned": owned, "open": open_doc}, findings, NOW_MS)
        self.assertEqual(findings, [])


class DoctorCommandTests(_StateIsolation):
    def test_mixed_run_exits_1_with_sorted_json(self):
        self._raw_batch("b_err", "{")
        (self.root / "b_orphan").mkdir()
        with mock.patch.object(doctor, "time", mock.Mock(time=lambda: NOW_S)):
            code, out, err = self._run_doctor(["--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["ts"], NOW_MS)
        self.assertEqual(payload["counts"], {"error": 1, "warning": 1})
        self.assertEqual(
            [(f["severity"], f["check"], f["batch"]) for f in payload["findings"]],
            [("error", "malformed-status", "b_err"), ("warning", "orphan-batch", "b_orphan")],
        )

    def test_warnings_only_exits_0_and_renders_human_lines(self):
        (self.root / "b_orphan").mkdir()
        with mock.patch.object(doctor, "time", mock.Mock(time=lambda: NOW_S)):
            code, out, err = self._run_doctor([])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.splitlines(), [
            "warning: orphan-batch [b_orphan]: batch dir 'b_orphan' has no status.json",
            "doctor: 0 error(s), 1 warning(s)",
        ])

    def test_error_run_exits_1_and_renders_fix_suffix(self):
        (self.root / "briefs").symlink_to(self.root / "nope")
        code, out, _ = self._run_doctor([])
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [
            "error: broken-link: state.ROOT/briefs is a symlink whose target is missing "
            "(fix: recreate the briefs link (board serve/monitor recreates it))",
            "doctor: 1 error(s), 0 warning(s)",
        ])

    def test_unknown_flag_exits_2(self):
        code, out, err = self._run_doctor(["--bogus"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("unknown doctor flag '--bogus'", err)

    def test_human_line_lane_context_and_fix(self):
        self.assertEqual(
            doctor._human_line(doctor._finding("warning", "x", "msg", batch="b", lane="A", fix="do it")),
            "warning: x [b/A]: msg (fix: do it)",
        )
        self.assertEqual(
            doctor._human_line(doctor._finding("error", "y", "m", lane="A")),
            "error: y [A]: m",
        )


# ---------------------------------------------------------------------------
# Health payload contract.
# ---------------------------------------------------------------------------

class HealthCollectTests(_StateIsolation):
    def test_collect_pins_top_level_and_section_keys(self):
        (self.root / "b1").mkdir()
        status = json.dumps({"ts": NOW_MS - 1000, "done": False, "lanes": []})
        (self.root / "b1" / "status.json").write_text(status)
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            payload = health.collect()
        self.assertEqual(
            set(payload), {"ts", "server", "watchers", "collector", "lock", "state", "links"})
        self.assertEqual(payload["ts"], NOW_MS)
        self.assertEqual(set(payload["server"]), {"pid", "alive", "port", "listening"})
        self.assertIsNone(payload["server"]["pid"])
        self.assertFalse(payload["server"]["alive"])
        self.assertIsNone(payload["server"]["port"])
        self.assertFalse(payload["server"]["listening"])
        self.assertEqual(
            [w["name"] for w in payload["watchers"]],
            [entry[1] for entry in health.WATCHERS],
        )
        for watcher in payload["watchers"]:
            self.assertEqual(set(watcher), {"name", "pid", "running", "last_poll_ms"})
            self.assertIsNone(watcher["pid"])
            self.assertFalse(watcher["running"])
            self.assertIsNone(watcher["last_poll_ms"])
        self.assertEqual(set(payload["collector"]), COLLECTOR_KEYS)
        self.assertEqual(payload["collector"]["state"], "off")
        self.assertEqual(payload["collector"]["live_batches"], 1)
        self.assertEqual(payload["lock"], {"contended": False})
        self.assertEqual(set(payload["state"]), {"bytes", "files", "index_age_ms"})
        # b1/status.json plus the .lock file created by the lock probe
        self.assertEqual(payload["state"]["files"], 2)
        self.assertEqual(payload["state"]["bytes"], len(status))
        self.assertIsNone(payload["state"]["index_age_ms"])
        self.assertEqual(payload["links"], {
            "briefs": {"present": False, "broken": False},
            "worktrees": {"present": False, "broken": False},
        })

    def test_collect_payload_is_path_free(self):
        (self.root / "briefs").symlink_to(self.briefs_root)
        (self.root / "worktrees").symlink_to(self.wt_root)
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            serialized = json.dumps(health.collect())
        self.assertNotIn(str(self.root), serialized)
        self.assertNotIn(str(self.briefs_root), serialized)
        self.assertNotIn(str(self.wt_root), serialized)

    def test_collect_index_age_uses_health_clock(self):
        index = self.root / "batches.json"
        index.write_text("{}")
        os.utime(index, ns=(1_699_999_958 * 10 ** 9, 1_699_999_958 * 10 ** 9))
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            payload = health.collect()
        self.assertEqual(payload["state"]["index_age_ms"], 42_000)
        self.assertEqual(payload["state"]["files"], 2)  # batches.json + .lock

    def test_collect_reports_lock_contention(self):
        self._hold_lock()
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            payload = health.collect()
        self.assertTrue(payload["lock"]["contended"])

    def test_collect_running_watcher_feeds_collector(self):
        (self.root / ".opencode-watcher.pid").write_text("7\n")
        (self.root / ".opencode-watcher.pid.lastpoll").write_text(str(NOW_MS - 120_000))
        self._batch("b1", {"ts": NOW_MS, "done": False,
                           "lanes": [{"id": "A", "state": "r", "session": "s1"}]})
        with mock.patch.object(health, "_pid_alive", return_value=True), \
                mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            payload = health.collect()
        watcher = payload["watchers"][0]
        self.assertEqual(
            (watcher["name"], watcher["pid"], watcher["running"], watcher["last_poll_ms"]),
            ("opencode-watcher", 7, True, NOW_MS - 120_000),
        )
        collector = payload["collector"]
        self.assertEqual(collector["state"], "stale")
        self.assertEqual(collector["running"], ["opencode-watcher"])
        self.assertEqual(collector["live_batches"], 1)
        self.assertEqual(collector["live_lanes"], 1)
        self.assertEqual(collector["unbound"], [])
        self.assertIn("opencode_watcher.py stop", collector["fix"])


class CollectorStatusTests(_StateIsolation):
    def _live_batch(self, name, lanes):
        self._batch(name, {"ts": NOW_MS, "done": False, "lanes": lanes})

    def _status(self, watchers):
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            return health.collector_status(watchers)

    def test_idle_without_watchers_or_batches(self):
        collector = self._status([])
        self.assertEqual(collector["state"], "idle")
        self.assertEqual(collector["running"], [])
        self.assertIsNone(collector["last_poll_ms"])
        self.assertEqual(collector["live_batches"], 0)
        self.assertEqual(collector["live_lanes"], 0)
        self.assertEqual(collector["unbound"], [])
        self.assertEqual(collector["unbound_count"], 0)
        self.assertEqual(collector["fix"], "")

    def test_off_with_live_batch_reports_unbound_lane(self):
        self._live_batch("b1", [{"id": "A", "state": "r"}, {"id": "B", "state": "q"}])
        collector = self._status([])
        self.assertEqual(collector["state"], "off")
        self.assertEqual(collector["live_batches"], 1)
        self.assertEqual(collector["live_lanes"], 2)
        self.assertEqual(collector["unbound"], [{"batch": "b1", "lane": "A"}])
        self.assertEqual(collector["unbound_count"], 1)
        self.assertIn("opencode_watcher.py start", collector["fix"])

    def test_unbound_ignores_queued_bound_terminal_and_history(self):
        self._live_batch("b1", [
            {"id": "A", "state": "q"},
            {"id": "B", "state": "r", "session": "s1"},
            {"id": "C", "state": "d"},
            {"id": "D", "state": "r", "history": [{"changes": {"session": "s2"}}]},
        ])
        collector = self._status([])
        self.assertEqual(collector["live_lanes"], 3)
        self.assertEqual(collector["unbound"], [])
        self.assertEqual(collector["unbound_count"], 0)

    def test_unbound_list_is_capped_but_count_is_total(self):
        self._live_batch("b1", [{"id": f"L{i}", "state": "r"} for i in range(9)])
        collector = self._status([])
        self.assertEqual(collector["live_lanes"], 9)
        self.assertEqual(len(collector["unbound"]), 8)
        self.assertEqual(collector["unbound_count"], 9)

    def test_stale_running_watcher(self):
        collector = self._status([{
            "name": "opencode-watcher", "pid": 7, "running": True,
            "last_poll_ms": NOW_MS - 120_000,
        }])
        self.assertEqual(collector["state"], "stale")
        self.assertEqual(collector["running"], ["opencode-watcher"])
        self.assertEqual(collector["last_poll_ms"], NOW_MS - 120_000)
        self.assertIn("opencode_watcher.py stop", collector["fix"])
        self.assertIn("opencode_watcher.py start", collector["fix"])

    def test_on_with_fresh_watcher(self):
        collector = self._status([{
            "name": "opencode-watcher", "pid": 7, "running": True,
            "last_poll_ms": NOW_MS - 1_000,
        }])
        self.assertEqual(collector["state"], "on")
        self.assertEqual(collector["fix"], "")


# ---------------------------------------------------------------------------
# `_human_lines` / `_fmt_age` rendering (pure, synthetic payloads).
# ---------------------------------------------------------------------------

class HumanLinesTests(unittest.TestCase):
    def _payload(self, **overrides):
        payload = {
            "ts": NOW_MS,
            "server": {"pid": None, "alive": False, "port": None, "listening": False},
            "watchers": [],
            "collector": {
                "state": "idle", "running": [], "last_poll_ms": None,
                "live_batches": 0, "live_lanes": 0, "unbound": [],
                "unbound_count": 0, "fix": "",
            },
            "lock": {"contended": False},
            "state": {"bytes": 0, "files": 0, "index_age_ms": None},
            "links": {
                "briefs": {"present": False, "broken": False},
                "worktrees": {"present": False, "broken": False},
            },
        }
        payload.update(overrides)
        return payload

    def test_server_line_variants(self):
        stopped = health._human_lines(self._payload())
        self.assertEqual(stopped[0], "server: not running; fix with: board serve --restart")
        stale = health._human_lines(self._payload(
            server={"pid": 4242, "alive": False, "port": None, "listening": False}))
        self.assertEqual(
            stale[0], "server: stale pid file (pid 4242); fix with: board serve --restart")
        live = health._human_lines(self._payload(
            server={"pid": 4242, "alive": True, "port": 8777, "listening": True}))
        self.assertEqual(live[0], "server: pid 4242 alive, port 8777 listening")

    def test_watchers_line(self):
        lines = health._human_lines(self._payload(watchers=[
            {"name": "opencode-watcher", "pid": 7, "running": True,
             "last_poll_ms": NOW_MS - 120_000},
            {"name": "codex-watcher", "pid": None, "running": False, "last_poll_ms": None},
        ]))
        self.assertEqual(
            lines[1],
            "watchers: opencode-watcher running (pid 7, last poll 2m ago); codex-watcher stopped",
        )

    def test_lock_state_and_links_lines(self):
        lines = health._human_lines(self._payload(
            lock={"contended": True},
            state={"bytes": 2048, "files": 3, "index_age_ms": None},
            links={
                "briefs": {"present": True, "broken": True},
                "worktrees": {"present": False, "broken": False},
            },
        ))
        self.assertEqual(lines[2], "lock: CONTENDED")
        self.assertEqual(lines[3], "state: 3 files, 2 KB, index no index")
        self.assertEqual(lines[4], "links: briefs BROKEN, worktrees missing")

        clean = health._human_lines(self._payload(
            state={"bytes": 0, "files": 0, "index_age_ms": 42_000},
            links={
                "briefs": {"present": True, "broken": False},
                "worktrees": {"present": True, "broken": False},
            },
        ))
        self.assertEqual(clean[3], "state: 0 files, 0 KB, index 42s old")
        self.assertEqual(clean[4], "links: briefs ok, worktrees ok")

    def test_collector_stale_line(self):
        lines = health._human_lines(self._payload(collector={
            "state": "stale", "running": ["opencode-watcher"],
            "last_poll_ms": NOW_MS - 120_000, "live_batches": 0, "live_lanes": 0,
            "unbound": [], "unbound_count": 0, "fix": "restart the watcher",
        }))
        self.assertEqual(
            lines[5], "collector: STALE (opencode-watcher; last poll 2m ago)")
        self.assertEqual(lines[6], "  ACTION: restart the watcher")

    def test_collector_off_line_with_live_batch(self):
        lines = health._human_lines(self._payload(collector={
            "state": "off", "running": [], "last_poll_ms": None,
            "live_batches": 1, "live_lanes": 2, "unbound": [],
            "unbound_count": 0, "fix": "start the watcher",
        }))
        self.assertEqual(
            lines[5],
            "collector: OFF (no harness watcher running, 1 live batch will not update)",
        )

    def test_collector_idle_line_and_no_action(self):
        lines = health._human_lines(self._payload(collector={
            "state": "idle", "running": [], "last_poll_ms": None,
            "live_batches": 0, "live_lanes": 0, "unbound": [],
            "unbound_count": 0, "fix": "",
        }))
        self.assertEqual(lines[5], "collector: IDLE (no harness watcher running)")
        self.assertEqual(len(lines), 6)
        self.assertFalse(any(line.startswith("  ACTION:") for line in lines))

    def test_collector_action_lists_unbound_pairs_with_overflow(self):
        lines = health._human_lines(self._payload(collector={
            "state": "off", "running": [], "last_poll_ms": None,
            "live_batches": 1, "live_lanes": 3,
            "unbound": [{"batch": "b1", "lane": "A"}], "unbound_count": 3,
            "fix": "board --batch b1 --session A <child-session-id>",
        }))
        self.assertEqual(
            lines[6],
            "  ACTION: unbound lane(s): b1/A (+2 more) — "
            "board --batch b1 --session A <child-session-id>",
        )

    def test_missing_collector_section_falls_back_to_unknown(self):
        payload = self._payload()
        del payload["collector"]
        lines = health._human_lines(payload)
        self.assertEqual(lines[5], "collector: UNKNOWN (no harness watcher running)")

    def test_full_payload_renders_exact_lines(self):
        lines = health._human_lines(self._payload(
            server={"pid": 4242, "alive": True, "port": 8777, "listening": True},
            watchers=[
                {"name": "opencode-watcher", "pid": 7, "running": True,
                 "last_poll_ms": NOW_MS - 120_000},
                {"name": "codex-watcher", "pid": None, "running": False,
                 "last_poll_ms": None},
            ],
            collector={
                "state": "stale", "running": ["opencode-watcher"],
                "last_poll_ms": NOW_MS - 120_000, "live_batches": 1,
                "live_lanes": 3, "unbound": [{"batch": "b1", "lane": "A"}],
                "unbound_count": 3,
                "fix": "board --batch b1 --session A <child-session-id>",
            },
            state={"bytes": 2048, "files": 3, "index_age_ms": 42_000},
            links={
                "briefs": {"present": True, "broken": False},
                "worktrees": {"present": True, "broken": False},
            },
        ))
        self.assertEqual(lines, [
            "server: pid 4242 alive, port 8777 listening",
            "watchers: opencode-watcher running (pid 7, last poll 2m ago); codex-watcher stopped",
            "lock: free",
            "state: 3 files, 2 KB, index 42s old",
            "links: briefs ok, worktrees ok",
            "collector: STALE (opencode-watcher; last poll 2m ago)",
            "  ACTION: unbound lane(s): b1/A (+2 more) — "
            "board --batch b1 --session A <child-session-id>",
        ])

    def test_fmt_age_boundaries(self):
        self.assertEqual(health._fmt_age(None, NOW_MS), "never")
        self.assertEqual(health._fmt_age(NOW_MS - 59_999, NOW_MS), "59s ago")
        self.assertEqual(health._fmt_age(NOW_MS - 60_000, NOW_MS), "1m ago")
        self.assertEqual(health._fmt_age(NOW_MS - 3_600_000, NOW_MS), "1h ago")
        self.assertEqual(health._fmt_age(NOW_MS + 5_000, NOW_MS), "0s ago")


# ---------------------------------------------------------------------------
# `/health.json` is literally `json.dumps(health.collect())`.
# ---------------------------------------------------------------------------

class HealthEndpointTests(_StateIsolation):
    def setUp(self):
        super().setUp()
        self._batch("live1", {"ts": NOW_MS, "done": False, "lanes": [{"id": "A", "state": "q"}]})

        def _handler(*args, **kwargs):
            return server.SafeBoardHandler(*args, directory=str(self.root), **kwargs)

        self.httpd = server._ReusableThreadingHTTPServer(("127.0.0.1", 0), _handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        # No proxy lookup: loopback only, deterministic and offline.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def test_health_json_key_sets_match_collect(self):
        with mock.patch.object(health, "time", mock.Mock(time=lambda: NOW_S)):
            expected = health.collect()
            with self.opener.open(
                    f"http://127.0.0.1:{self.port}/health.json", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("application/json", resp.headers.get("Content-Type", ""))
                body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(set(body), set(expected))
        self.assertEqual(
            set(body), {"ts", "server", "watchers", "collector", "lock", "state", "links"})
        self.assertEqual(body["ts"], NOW_MS)
        self.assertEqual(set(body["server"]), {"pid", "alive", "port", "listening"})
        self.assertEqual(len(body["watchers"]), 5)
        self.assertEqual(
            [w["name"] for w in body["watchers"]],
            [entry[1] for entry in health.WATCHERS],
        )
        self.assertEqual(set(body["collector"]), COLLECTOR_KEYS)
        self.assertEqual(set(body["lock"]), {"contended"})
        self.assertEqual(set(body["state"]), {"bytes", "files", "index_age_ms"})
        self.assertEqual(set(body["links"]), {"briefs", "worktrees"})
        self.assertNotIn(str(self.root), json.dumps(body))


if __name__ == "__main__":
    unittest.main()
