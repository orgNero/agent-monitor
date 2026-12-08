import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
BOARD_BIN = REPO_DIR / "board"
WATCHER_BIN = REPO_DIR / "adapters" / "opencode_watcher.py"


def _load_watcher_module():
    spec = importlib.util.spec_from_file_location(
        "opencode_watcher_under_test", WATCHER_BIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OpenCodeWatcherTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self._td.name)
        self.state = self.ws / ".team-status"
        self.state.mkdir()
        self.board = self.state / "board"
        self.board.symlink_to(BOARD_BIN)
        self.db_path = self.ws / "opencode.db"
        self._init_db()

    def tearDown(self):
        self._td.cleanup()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                agent TEXT,
                time_busy INTEGER,
                time_idle INTEGER,
                idle_outcome TEXT,
                time_updated INTEGER,
                tokens_input INTEGER DEFAULT 0,
                tokens_output INTEGER DEFAULT 0,
                tokens_reasoning INTEGER DEFAULT 0,
                tokens_cache_read INTEGER DEFAULT 0,
                model TEXT
            );
            CREATE TABLE session_part (
                message_id TEXT,
                session_id TEXT,
                ordinal INTEGER,
                type TEXT,
                call_id TEXT,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            );
            CREATE TABLE session_message (
                id TEXT,
                session_id TEXT,
                type TEXT,
                seq INTEGER,
                time_created INTEGER,
                time_updated INTEGER,
                data TEXT
            );
        """)
        conn.commit()
        conn.close()

    def _run_board(self, *args, sid=None):
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_MONITOR_SESSION_ID", "OPENCODE_SESSION_ID",
                         "CLAUDE_SESSION_ID", "CODEX_SESSION_ID",
                         "ANTIGRAVITY_CONVERSATION_ID", "BOARD_BATCH",
                         "AGENT_MONITOR_DIR", "BOARD_DIR")
        }
        if sid:
            env["OPENCODE_SESSION_ID"] = sid
        r = subprocess.run([sys.executable, str(self.board), *args],
                           capture_output=True, text=True, env=env, check=True)
        return r

    def _run_watcher_once(self):
        r = subprocess.run(
            [sys.executable, str(WATCHER_BIN), "run", "--once",
             "--board", str(self.board), "--db", str(self.db_path)],
            capture_output=True, text=True, check=True,
        )
        return r

    def _batch_doc(self, batch="20261203-1300"):
        return json.loads((self.state / batch / "status.json").read_text())

    def _lanes(self, batch="20261203-1300"):
        return {lane["id"]: lane for lane in self._batch_doc(batch)["lanes"]}

    def _last_transition_ms(self, lane):
        return max(ev["at"] for ev in lane.get("history") or [] if ev.get("from"))

    def _insert_session(self, sid, parent_id, *, time_busy, time_idle, time_updated,
                        outcome=None, tokens=(0, 0, 0, 0), agent="implementer", model=None):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, parent_id, agent, time_busy, time_idle, outcome, time_updated, *tokens, model),
        )
        conn.commit()
        conn.close()

    def _update_session(self, sid, **fields):
        assignments = ", ".join(f"{name} = ?" for name in fields)
        conn = sqlite3.connect(self.db_path)
        conn.execute(f"UPDATE session_v2 SET {assignments} WHERE id = ?",
                     (*fields.values(), sid))
        conn.commit()
        conn.close()

    def _insert_part(self, sid, part_type, data, time_updated):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (f"m-{sid}", sid, 0, part_type, f"c-{sid}",
             time_updated, time_updated, json.dumps(data)),
        )
        conn.commit()
        conn.close()

    def _relaunched_lane_setup(self):
        """Lane A on ses_old, one poll, then a sessionless terminal->run reopen."""
        batch = "20261203-1300"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=BUG-005", sid="ses_lead",
        )
        self._run_board("A=w", "--session", "A", "ses_old", sid="ses_lead")
        now = int(time.time() * 1000)
        self._insert_session("ses_old", "ses_lead", time_busy=now - 5000,
                             time_idle=now, time_updated=now, outcome="succeeded",
                             tokens=(500, 50, 0, 2000))
        self._run_watcher_once()
        self._run_board("A=d:abc123", sid="ses_lead")
        self._run_board("A=r", "--note", "A", "fix pass", sid="ses_lead")
        return batch, self._last_transition_ms(self._lanes(batch)["A"])

    def test_watcher_follows_relaunched_session_after_sessionless_reopen(self):
        batch, transition_ms = self._relaunched_lane_setup()
        self._insert_session(
            "ses_new", "ses_lead",
            time_busy=transition_ms + 1000, time_idle=transition_ms - 5000,
            time_updated=transition_ms + 1000, tokens=(1234, 321, 77, 555),
        )
        self._insert_part("ses_new", "tool", {
            "tool": "shell",
            "state": {"status": "running", "input": {"command": "pytest -q"}},
        }, transition_ms + 1000)

        self._run_watcher_once()

        doc = self._batch_doc(batch)
        lane = self._lanes(batch)["A"]
        self.assertEqual(lane["session"], "ses_new")
        self.assertEqual(lane["activity"], "running tests")
        session_changes = [ev["changes"]["session"] for ev in lane["history"]
                           if isinstance(ev.get("changes"), dict) and ev["changes"].get("session")]
        self.assertIn("ses_new", session_changes)
        self.assertIn("ses_new", doc["usage"])
        self.assertEqual(doc["usage"]["ses_new"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_new"]["in"], 1234)
        self.assertEqual(doc["usage"]["ses_new"]["out"], 321)
        self.assertEqual(doc["usage"]["ses_new"]["cache"], 555)
        self.assertEqual(doc["usage"]["ses_new"]["reasoning"], 77)

    def test_watcher_sends_model_attribution_and_reresends_on_model_change(self):
        batch = "20261203-1300"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=BUG-006", sid="ses_lead",
        )
        self._run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        now = int(time.time() * 1000)
        self._insert_session(
            "ses_impl", "ses_lead", time_busy=now - 5000, time_idle=now,
            time_updated=now, outcome="succeeded", tokens=(100, 10, 0, 0),
            model=json.dumps({"id": "claude-x", "providerID": "anthropic"}),
        )
        self._run_watcher_once()
        doc = self._batch_doc(batch)
        self.assertEqual(doc["usage"]["ses_impl"]["model"], "anthropic/claude-x")
        # Model-only change (same token totals) re-sends and updates attribution
        self._update_session(
            "ses_impl", model=json.dumps({"id": "gpt-y", "providerID": "openai"}),
        )
        self._run_watcher_once()
        doc = self._batch_doc(batch)
        self.assertEqual(doc["usage"]["ses_impl"]["model"], "openai/gpt-y")
        self.assertEqual(doc["usage"]["ses_impl"]["in"], 100)

    def test_watcher_malformed_model_json_is_dropped_without_crash(self):
        batch = "20261203-1300"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=BUG-007", sid="ses_lead",
        )
        self._run_board("A=r", "--session", "A", "ses_impl", sid="ses_lead")
        now = int(time.time() * 1000)
        self._insert_session(
            "ses_impl", "ses_lead", time_busy=now - 5000, time_idle=now,
            time_updated=now, outcome="succeeded", tokens=(100, 10, 0, 0),
            model="{not-json",
        )
        self._run_watcher_once()
        doc = self._batch_doc(batch)
        self.assertEqual(doc["usage"]["ses_impl"]["in"], 100)
        self.assertNotIn("model", doc["usage"]["ses_impl"])

    def test_watcher_skips_ambiguous_unrecorded_relaunch(self):
        batch, transition_ms = self._relaunched_lane_setup()
        for sid in ("ses_new1", "ses_new2"):
            self._insert_session(
                sid, "ses_lead",
                time_busy=transition_ms + 1000, time_idle=transition_ms + 1000,
                time_updated=transition_ms + 1000, tokens=(10, 1, 0, 0),
            )

        self._run_watcher_once()

        doc = self._batch_doc(batch)
        lane = self._lanes(batch)["A"]
        self.assertEqual(lane["session"], "ses_old")
        self.assertNotIn("activity", lane)
        self.assertNotIn("ses_new1", doc.get("usage", {}))
        self.assertNotIn("ses_new2", doc.get("usage", {}))

    def test_self_heal_query_error_does_not_propagate_from_poll_once(self):
        """A transient sqlite error in the self-heal lookup is swallowed.

        The snapshot query is already guarded; the follow-up query for the
        relaunched session must be too, or one transient sqlite3.Error kills the
        daemon loop and stops every pulse.
        """
        self._relaunched_lane_setup()
        watcher = _load_watcher_module()
        original_query = watcher.query_sessions
        original_find = watcher.find_relaunched_session
        calls = []

        def fake_query(_db_path, session_ids, part_sids=None):
            calls.append((list(session_ids), part_sids))
            if len(calls) == 1:
                return {"ses_old": ({
                    "time_busy": 0,
                    "time_idle": 1,
                    "time_updated": 0,
                    "tokens_input": 0,
                    "tokens_output": 0,
                    "tokens_cache_read": 0,
                    "tokens_reasoning": 0,
                }, None)}
            raise sqlite3.Error("transient self-heal lookup failure")

        watcher.query_sessions = fake_query
        watcher.find_relaunched_session = lambda *a, **k: "ses_alt"
        try:
            sent = watcher.poll_once(
                self.board, self.state, self.db_path, {}, {})
        finally:
            watcher.query_sessions = original_query
            watcher.find_relaunched_session = original_find

        self.assertEqual(sent, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0], ["ses_alt"])

    def test_watcher_keeps_recorded_session_that_is_still_busy(self):
        batch, transition_ms = self._relaunched_lane_setup()
        resumed_at = transition_ms + 1000
        self._update_session("ses_old", time_busy=resumed_at, time_idle=transition_ms - 5000,
                             time_updated=resumed_at)
        self._insert_part("ses_old", "tool", {
            "tool": "shell",
            "state": {"status": "running", "input": {"command": "pytest -q"}},
        }, resumed_at)
        self._insert_session(
            "ses_stray", "ses_lead",
            time_busy=resumed_at, time_idle=resumed_at,
            time_updated=resumed_at, tokens=(10, 1, 0, 0),
        )

        self._run_watcher_once()

        doc = self._batch_doc(batch)
        lane = self._lanes(batch)["A"]
        self.assertEqual(lane["session"], "ses_old")
        self.assertEqual(lane["activity"], "running tests")
        self.assertNotIn("ses_stray", doc.get("usage", {}))

    def test_watcher_does_not_adopt_without_reopen_transition(self):
        batch = "20261203-1300"
        self._run_board(
            "init", "--batch", batch, "--repo", "app",
            "--lanes", "A=BUG-005", sid="ses_lead",
        )
        self._run_board("A=w", "--session", "A", "ses_old", sid="ses_lead")
        transition_ms = self._last_transition_ms(self._lanes(batch)["A"])
        updated_at = transition_ms + 5000
        self._insert_session("ses_old", "ses_lead", time_busy=updated_at - 3000,
                             time_idle=updated_at, time_updated=updated_at,
                             outcome="succeeded", tokens=(500, 50, 0, 2000))
        self._insert_session(
            "ses_new", "ses_lead",
            time_busy=updated_at + 1000, time_idle=updated_at + 1000,
            time_updated=updated_at + 1000, tokens=(10, 1, 0, 0),
        )

        self._run_watcher_once()

        doc = self._batch_doc(batch)
        lane = self._lanes(batch)["A"]
        self.assertEqual(lane["session"], "ses_old")
        self.assertEqual(lane["activity"], "finished turn (awaiting lead)")
        self.assertNotIn("ses_new", doc.get("usage", {}))

    def test_watcher_translates_tools_and_outcomes_into_pulses(self):
        self._run_board(
            "init", "--batch", "20261203-1300", "--repo", "app",
            "--lanes", "A=JIRA-10; B=JIRA-11; C=JIRA-12", sid="ses_lead",
        )
        # Lane A runs brief-writer first (ses_a_bw), then implementer (ses_a)
        self._run_board("A=b", "--session", "A", "ses_a_bw", sid="ses_lead")
        self._run_board("A=r", "--session", "A", "ses_a", sid="ses_lead")
        self._run_board("B=b", "--session", "B", "ses_b", sid="ses_lead")
        self._run_board("C=d:abc123", "--session", "C", "ses_c", sid="ses_lead")

        now = int(time.time() * 1000)
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("ses_lead", None, "lead", now - 2000, now - 1000, "succeeded", now, 10000, 1500, 500, 80000, None),
                ("ses_a_bw", "ses_lead", "brief-writer", now - 8000, now - 6000, "succeeded", now - 6000, 20000, 2000, 1000, 100000, None),
                ("ses_a", "ses_lead", "implementer", now, now - 5000, None, now, 50000, 6000, 4000, 250000, None),
                ("ses_b", "ses_lead", "brief-writer", now - 5000, now, "failed", now, 8000, 900, 200, 40000, None),
                ("ses_c", "ses_lead", "implementer", now - 4000, now - 2000, "succeeded", now, 30000, 3500, 1500, 120000, None),
            ],
        )
        conn.executemany(
            "INSERT INTO session_part VALUES ('m1', ?, 0, ?, 'c1', ?, ?, ?)",
            [
                ("ses_a", "tool", now, now, json.dumps({
                    "tool": "shell",
                    "state": {"status": "running", "input": {"command": "SECRET=123 pytest -q tests/test_parser.py"}},
                })),
                ("ses_c", "tool", now, now, json.dumps({
                    "tool": "edit",
                    "state": {"status": "running", "input": {"filePath": "/tmp/should_not_pulse.py"}},
                })),
            ],
        )
        conn.executemany(
            "INSERT INTO session_message VALUES (?, ?, 'assistant', ?, ?, ?, ?)",
            [
                ("m_a1", "ses_a", 0, now - 3000, now - 3000, json.dumps({"tokens": {"input": 10000, "cache": {"read": 50000}}})),
                ("m_a2", "ses_a", 1, now - 2000, now - 2000, json.dumps({"tokens": {"input": 2000, "cache": {"read": 61000}}})),
                ("m_a3", "ses_a", 2, now - 1000, now - 1000, json.dumps({"tokens": {"input": 30000, "cache": {"read": 5000}}})),
            ],
        )
        conn.commit()
        conn.close()

        self._run_watcher_once()

        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        lanes = {l["id"]: l for l in doc["lanes"]}
        # Lane A got secret-free classified milestone
        self.assertEqual(lanes["A"]["activity"], "running tests")
        self.assertNotIn("SECRET", lanes["A"]["activity"])
        self.assertEqual(lanes["A"]["state"], "r")
        # Lane B surfaced error outcome
        self.assertEqual(lanes["B"]["activity"], "session error")
        self.assertEqual(lanes["B"]["state"], "b")
        # Lane C is terminal (d) so it gets no pulse, but still gets final token usage
        self.assertNotIn("activity", lanes["C"])
        # All 5 sessions (lead + past brief-writer + active A/B + terminal C) recorded in usage
        self.assertEqual(set(doc["usage"].keys()), {"ses_lead", "ses_a_bw", "ses_a", "ses_b", "ses_c"})
        self.assertEqual(doc["usage"]["ses_lead"]["lane"], "LEAD")
        self.assertEqual(doc["usage"]["ses_a_bw"]["lane"], "A")
        self.assertEqual(doc["usage"]["ses_a"]["in"], 50000)
        self.assertEqual(doc["usage"]["ses_c"]["out"], 3500)
        # Per-step cache metrics come from session_message; sessions without
        # assistant rows keep no metric keys (absence != a real zero).
        self.assertEqual(doc["usage"]["ses_a"]["peak_ctx"], 63000)
        self.assertEqual(doc["usage"]["ses_a"]["cache_drops"], 1)
        self.assertEqual(doc["usage"]["ses_a"]["cold_in"], 30000)
        self.assertEqual(doc["usage"]["ses_a"]["steps"], 3)
        self.assertNotIn("peak_ctx", doc["usage"]["ses_lead"])
        idx = json.loads((self.state / "batches.json").read_text())
        self.assertEqual(
            idx["batches"][0]["tokens"],
            {"in": 118000, "out": 13900, "cache": 590000, "reasoning": 7200,
             "peak_ctx": 63000, "cache_drops": 1, "cold_in": 30000, "steps": 3},
        )

        # Update lane A to an edit tool call and re-poll -> basename only, no full path
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO session_part VALUES ('m2', 'ses_a', 1, 'tool', 'c2', ?, ?, ?)",
            (now + 1000, now + 1000, json.dumps({
                "tool": "edit",
                "state": {"status": "running", "input": {"filePath": "/home/secret/repo/src/parser.py"}},
            })),
        )
        conn.commit()
        conn.close()

        self._run_watcher_once()
        doc = json.loads((self.state / "20261203-1300" / "status.json").read_text())
        lane_a = doc["lanes"][0]
        self.assertEqual(lane_a["activity"], "editing parser.py")
        pulses = [ev["text"] for ev in lane_a["history"] if ev.get("kind") == "pulse"]
        self.assertEqual(pulses, ["running tests", "editing parser.py"])


if __name__ == "__main__":
    unittest.main()
