"""Direct-import unit coverage for pricing rollups and alert error paths (TEST-IDEA-006).

Pins `agent_monitor/pricing.py` parsing/precedence and cost/budget/usage/burn-rate
math, plus `agent_monitor/alerts.py` evaluation precedence, threshold/cooldown
boundaries, formatting, notifier argv and payload allowlists, and cooldown
carry-over. Everything is offline: `subprocess.run` and `urllib.request.urlopen`
are mocked, `state.iter_batches`/`ROOT`/`INDEX_FILE` are rebound onto a temporary
directory, and no test sleeps or invokes a real notify binary.
"""
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

from agent_monitor import alerts, pricing, state

NOW_MS = 1_700_000_000_000

# Hostile batch id: a double quote, one backslash, one real newline. Reachable
# through `board init --batch` (`agent_monitor/commands.py` has no charset check).
HOSTILE = '"q\\z' + chr(10) + "NL"

SECRET_KEYS = ("note", "evidence", "activity", "items", "brief", "path", "token")


def _applescript_unescape(text):
    """Decode an AppleScript string literal body (inverse of the desired escaping)."""
    simple = {"\\": "\\", '"': '"', "n": "\n", "r": "\r", "t": "\t"}
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append(simple.get(nxt, "\\" + nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _Harness(unittest.TestCase):
    """Temporary board root/index plus a clean notifier environment."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.index_file = self.root / "batches.json"
        for name, value in (("ROOT", self.root), ("INDEX_FILE", self.index_file)):
            patcher = mock.patch.object(state, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in (pricing.PRICES_ENV, alerts.WEBHOOK_ENV, alerts.DESKTOP_ENV, alerts.COOLDOWN_ENV):
            os.environ.pop(key, None)

    def _write_prices(self, table):
        (self.root / "prices.json").write_text(json.dumps(table))

    def _write_index(self, records):
        self.index_file.write_text(json.dumps({"alerts": records}))

    def _set_docs(self, pairs):
        patcher = mock.patch.object(state, "iter_batches", return_value=list(pairs))
        patcher.start()
        self.addCleanup(patcher.stop)
        return list(pairs)

    def _doc(self, lanes, batch="20261208-2143", ts=None, **extra):
        doc = {
            "batch": batch,
            "kind": "team",
            "ts": NOW_MS - 1000 if ts is None else ts,
            "lanes": list(lanes),
        }
        doc.update(extra)
        return doc

    def _lane(self, lane_id="A", **fields):
        lane = {"id": lane_id, "state": "r"}
        lane.update(fields)
        return lane

    def _rec(self, reason="stuck", batch="20261208-2143", lane="A", kind="team", since=None):
        return {
            "batch": batch,
            "lane": lane,
            "kind": kind,
            "reason": reason,
            "since": NOW_MS - 60_000 if since is None else since,
        }


# ---- 1. Pricing parsing and precedence ------------------------------------


class PricingCleanTableTests(_Harness):
    def test_non_dict_input_returns_empty(self):
        for raw in (None, [], "nope", 42):
            with self.subTest(raw=raw):
                self.assertEqual(pricing._clean_table(raw), {})

    def test_drops_invalid_keys_and_entries(self):
        raw = {1: {"in": 1}, "": {"in": 1}, "gone": "nope", "keep": {"in": 2}}
        # The non-str key survives `.items()` access but must be dropped.
        self.assertEqual(pricing._clean_table(raw), {"keep": {"in": 2.0}})

    def test_drops_bool_negative_non_numeric_and_unknown_counters(self):
        raw = {
            "bool": {"in": True},
            "negative": {"out": -1},
            "string": {"in": "3"},
            "numeric-string": {"in": "3.5"},
            "unknown": {"peak_ctx": 5},
            "zero": {"cache": 0},
        }
        self.assertEqual(pricing._clean_table(raw), {"zero": {"cache": 0.0}})

    def test_keeps_entry_when_one_counter_survives(self):
        raw = {"m": {"in": 3, "out": None, "cache": "x", "reasoning": True}}
        self.assertEqual(pricing._clean_table(raw), {"m": {"in": 3.0}})

    def test_zero_is_kept_as_float(self):
        self.assertEqual(pricing._clean_table({"z": {"cache": 0}}), {"z": {"cache": 0.0}})


class PricingLoadTests(_Harness):
    def test_file_then_env_wins_per_model_key_as_whole_entry(self):
        self._write_prices({"m1": {"in": 1, "out": 2}, "m2": {"in": 4}})
        with mock.patch.dict(os.environ, {pricing.PRICES_ENV: json.dumps({"m1": {"in": 9}})}):
            table = pricing.load_prices(self.root)
        self.assertEqual(table, {"m1": {"in": 9.0}, "m2": {"in": 4.0}})
        # Entry-level replace (table.update), never a per-counter merge.
        self.assertNotIn("out", table["m1"])

    def test_blank_env_uses_file_only(self):
        self._write_prices({"m": {"in": 1}})
        with mock.patch.dict(os.environ, {pricing.PRICES_ENV: "   "}):
            self.assertEqual(pricing.load_prices(self.root), {"m": {"in": 1.0}})

    def test_missing_directory_returns_empty(self):
        missing = self.root / "does-not-exist"
        self.assertEqual(pricing.load_prices(missing), {})

    def test_malformed_file_is_ignored_without_raising(self):
        for payload in ("{not json", json.dumps([1, 2]), json.dumps("nope")):
            with self.subTest(payload=payload):
                (self.root / "prices.json").write_text(payload)
                self.assertEqual(pricing.load_prices(self.root), {})

    def test_prices_json_directory_is_swallowed(self):
        (self.root / "prices.json").mkdir()
        self.assertEqual(pricing.load_prices(self.root), {})

    def test_malformed_file_does_not_suppress_env(self):
        (self.root / "prices.json").write_text("{not json")
        with mock.patch.dict(os.environ, {pricing.PRICES_ENV: json.dumps({"e": {"in": 7}})}):
            self.assertEqual(pricing.load_prices(self.root), {"e": {"in": 7.0}})

    def test_malformed_env_does_not_suppress_file(self):
        self._write_prices({"m": {"in": 2}})
        for env in ("not json", json.dumps([1, 2]), json.dumps(None)):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, {pricing.PRICES_ENV: env}):
                    self.assertEqual(pricing.load_prices(self.root), {"m": {"in": 2.0}})


class RecordCostTests(_Harness):
    def test_unit_math_per_million(self):
        rec = {"model": "m", "in": 1_000_000, "out": 100_000, "cache": 1_000_000}
        prices = {"m": {"in": 3, "out": 15, "cache": 0.3}}
        self.assertEqual(pricing.record_cost(rec, prices), 4.8)

    def test_suffix_fallback(self):
        rec = {"model": "anthropic/claude-x", "in": 1_000_000}
        self.assertEqual(pricing.record_cost(rec, {"claude-x": {"in": 2}}), 2.0)

    def test_suffix_fallback_takes_last_segment_only(self):
        # `rsplit("/", 1)[1]`: "a/b/c" resolves to "c", not "b/c".
        rec = {"model": "a/b/c", "in": 1_000_000}
        self.assertEqual(pricing.record_cost(rec, {"c": {"in": 4}}), 4.0)

    def test_exact_key_wins_over_suffix(self):
        rec = {"model": "anthropic/claude-x", "in": 1_000_000}
        prices = {"anthropic/claude-x": {"in": 1}, "claude-x": {"in": 9}}
        self.assertEqual(pricing.record_cost(rec, prices), 1.0)

    def test_returns_none_for_unpriceable_or_invalid_inputs(self):
        priced = {"m": {"in": 3}}
        cases = (
            ({}, priced),
            ({"model": ""}, priced),
            ({"model": None}, priced),
            ({"model": 7}, priced),
            ({"model": "m"}, None),
            ({"model": "m"}, {}),
            ({"model": "unknown"}, priced),
            ({"model": "m"}, {"m": "not-a-dict"}),
        )
        for rec, prices in cases:
            with self.subTest(rec=rec, prices=prices):
                self.assertIsNone(pricing.record_cost(rec, prices))

    def test_missing_counters_count_as_zero(self):
        # Absent/None counters are coerced to 0 without raising; the priced
        # counter alone drives the total.
        self.assertEqual(pricing.record_cost({"model": "m"}, {"m": {"in": 3}}), 0.0)
        self.assertEqual(
            pricing.record_cost({"model": "m", "in": 1_000_000, "out": None}, {"m": {"in": 3, "out": 15}}),
            3.0,
        )

    def test_non_numeric_counters_count_as_zero(self):
        # Present-but-malformed counters are ignored, never raised on; numeric
        # strings are not coerced (same contract as prices/budget sanitizers).
        prices = {"m": {"in": 3, "out": 15, "cache": 0.3, "reasoning": 1}}
        self.assertEqual(
            pricing.record_cost(
                {"model": "m", "in": "n/a", "out": [], "cache": None, "reasoning": {}},
                prices,
            ),
            0.0,
        )
        self.assertEqual(
            pricing.record_cost({"model": "m", "in": "n/a", "out": 1_000_000}, {"m": {"out": 15}}),
            15.0,
        )
        self.assertEqual(
            pricing.record_cost({"model": "m", "in": "1000000"}, {"m": {"in": 3}}),
            0.0,
        )


class BudgetTotalsTests(_Harness):
    def test_limits_sanitized(self):
        for value in (0, -1, True, "1000", None):
            with self.subTest(value=value):
                budget, budget_cost, _, _, _ = pricing.budget_totals(
                    {"budget": value, "budget_cost": value}, {}
                )
                self.assertIsNone(budget)
                self.assertIsNone(budget_cost)

    def test_positive_limits_preserved(self):
        budget, budget_cost, _, _, _ = pricing.budget_totals(
            {"budget": 1000.5, "budget_cost": 2.5}, {}
        )
        self.assertEqual((budget, budget_cost), (1000.5, 2.5))

    def test_tokens_total_is_in_plus_out_only(self):
        doc = {"usage": {"s": {"in": 10, "out": 5, "cache": 100, "reasoning": 50}}}
        self.assertEqual(pricing.budget_totals(doc, None)[2], 15)

    def test_non_dict_usage_records_skipped(self):
        doc = {"usage": {"s": "junk", "t": {"in": 4}}}
        self.assertEqual(pricing.budget_totals(doc, None)[2], 4)

    def test_unpriceable_usage_reports_no_cost(self):
        doc = {"usage": {"s": {"in": 10, "out": 5, "model": "m"}}}
        budget, budget_cost, total, cost, has_cost = pricing.budget_totals(doc, None)
        self.assertEqual((budget, budget_cost, total), (None, None, 15))
        self.assertEqual(cost, 0.0)
        self.assertFalse(has_cost)

    def test_mixed_priced_and_unpriced_exact_tuple(self):
        doc = {
            "budget": 2,
            "budget_cost": 1.5,
            "usage": {
                "s": {"in": 1_000_000, "model": "m"},
                "t": {"in": 5, "out": 7, "model": "unknown"},
            },
        }
        self.assertEqual(
            pricing.budget_totals(doc, {"m": {"in": 3}}),
            (2, 1.5, 1_000_012, 3.0, True),
        )

    def test_non_numeric_counters_do_not_raise(self):
        doc = {"usage": {"s": {"in": "n/a", "out": None}, "t": {"in": 4, "out": 6}}}
        self.assertEqual(pricing.budget_totals(doc, None)[2], 10)
        budget, budget_cost, total, cost, has_cost = pricing.budget_totals(
            {"usage": {"s": {"in": "n/a", "out": "junk", "model": "m"}}}, {"m": {"in": 3}}
        )
        self.assertEqual((budget, budget_cost, total), (None, None, 0))
        self.assertEqual(cost, 0.0)
        self.assertTrue(has_cost)


class SumUsageTests(_Harness):
    def test_none_for_missing_or_empty_usage(self):
        for doc in ({}, {"usage": None}, {"usage": []}, {"usage": {}}):
            with self.subTest(doc=doc):
                self.assertIsNone(pricing.sum_usage(doc))

    def test_none_when_all_counters_zero_even_if_priceable(self):
        doc = {"usage": {"s": {"in": 0, "out": 0, "cache": 0, "reasoning": 0, "model": "m"}}}
        self.assertIsNone(pricing.sum_usage(doc, {"m": {"in": 3}}))

    def test_legacy_four_key_shape(self):
        result = pricing.sum_usage({"usage": {"s": {"in": 10, "out": 5}}})
        self.assertEqual(result, {"in": 10, "out": 5, "cache": 0, "reasoning": 0})
        self.assertEqual(set(result), {"in", "out", "cache", "reasoning"})

    def test_cost_only_when_a_record_is_priced(self):
        doc = {"usage": {"s": {"in": 1_000_000, "model": "m"}}}
        self.assertNotIn("cost", pricing.sum_usage(doc, None))
        self.assertEqual(pricing.sum_usage(doc, {"m": {"in": 3}})["cost"], 3.0)

    def test_cost_rounded_to_six_places(self):
        doc = {"usage": {"s": {"in": 1_000_000, "model": "m"}}}
        self.assertEqual(pricing.sum_usage(doc, {"m": {"in": 1.23456789}})["cost"], 1.234568)

    def test_extras_only_when_observed(self):
        doc = {
            "usage": {
                "s": {"in": 5, "peak_ctx": 100, "cache_drops": 2, "cold_in": 3, "steps": 4},
                "t": {"in": 7, "peak_ctx": 50, "cache_drops": 5, "steps": 1},
            }
        }
        self.assertEqual(
            pricing.sum_usage(doc),
            {"in": 12, "out": 0, "cache": 0, "reasoning": 0,
             "peak_ctx": 100, "cache_drops": 7, "cold_in": 3, "steps": 5},
        )
        steps_only = pricing.sum_usage({"usage": {"s": {"in": 1, "steps": 2}}})
        self.assertEqual(set(steps_only), {"in", "out", "cache", "reasoning", "steps"})

    def test_non_numeric_counters_count_as_zero(self):
        rec = {"in": "n/a", "out": 5, "cache": "x", "reasoning": None,
               "peak_ctx": "n/a", "cache_drops": "x", "cold_in": 2, "steps": "n/a"}
        self.assertEqual(
            pricing.sum_usage({"usage": {"s": rec}}),
            {"in": 0, "out": 5, "cache": 0, "reasoning": 0, "cold_in": 2},
        )
        # Malformed extras do not fabricate zero keys ("extras only when observed").
        self.assertNotIn("peak_ctx", pricing.sum_usage({"usage": {"s": rec}}))
        for malformed in ("10", True):
            with self.subTest(in_=malformed):
                self.assertEqual(
                    pricing.sum_usage({"usage": {"s": {"in": malformed, "out": 5}}})["in"], 0
                )


class BurnRateTests(_Harness):
    def test_none_cases(self):
        cases = (
            {},
            {"usage": []},
            {"usage": {}},
            {"usage": {"s": {"samples": [{"at": 0, "in": 1, "out": 1}]}}},
            {"usage": {"s": {"samples": [{"at": 5, "in": 1, "out": 1},
                                          {"at": 5, "in": 9, "out": 9}]}}},
            {"usage": {"s": {"samples": [{"at": "x", "in": 1}, {"at": 1000, "in": 9}]}}},
        )
        for doc in cases:
            with self.subTest(doc=doc):
                self.assertIsNone(pricing.burn_rate(doc))

    def test_single_session_exact_rate(self):
        doc = {"usage": {"s": {"samples": [
            {"at": 0, "in": 0, "out": 0},
            {"at": 1000, "in": 100, "out": 50},
        ]}}}
        self.assertEqual(pricing.burn_rate(doc), 150.0)

    def test_sums_qualifying_sessions(self):
        doc = {"usage": {
            "s1": {"samples": [{"at": 0, "in": 0, "out": 0},
                               {"at": 1000, "in": 100, "out": 50}]},
            "s2": {"samples": [{"at": 0, "in": 10, "out": 0},
                               {"at": 2000, "in": 30, "out": 0}]},
        }}
        self.assertEqual(pricing.burn_rate(doc), 160.0)

    def test_non_numeric_sample_counters_count_as_zero(self):
        doc = {"usage": {"s": {"samples": [
            {"at": 0, "in": "n/a"},
            {"at": 1000, "in": 10},
        ]}}}
        self.assertEqual(pricing.burn_rate(doc), 10.0)

    def test_ignores_non_dict_samples(self):
        doc = {"usage": {"s": {"samples": [
            {"at": 0, "in": 0, "out": 0},
            "junk",
            {"at": 1000, "in": 100, "out": 50},
        ]}}}
        self.assertEqual(pricing.burn_rate(doc), 150.0)

    def test_missing_or_none_counters_count_as_zero(self):
        doc = {"usage": {"s": {"samples": [
            {"at": 0},
            {"at": 1000, "in": None, "out": 50},
        ]}}}
        self.assertEqual(pricing.burn_rate(doc), 50.0)


# ---- 2. Alert evaluation, thresholds, formatting --------------------------


class AlertEvaluateTests(_Harness):
    def test_heartbeat_only(self):
        hb = NOW_MS - 300_000
        doc = self._doc([self._lane(heartbeat_at=hb, at=NOW_MS - 60_000)])
        self._set_docs([("20261208-2143", doc)])
        self.assertEqual(
            alerts.evaluate(NOW_MS),
            [{"batch": "20261208-2143", "lane": "A", "kind": "team",
              "reason": "heartbeat", "since": hb}],
        )

    def test_stuck_only(self):
        at = NOW_MS - 900_000
        self._set_docs([("20261208-2143", self._doc([self._lane(at=at)]))])
        self.assertEqual(alerts.evaluate(NOW_MS)[0]["reason"], "stuck")
        self.assertEqual(alerts.evaluate(NOW_MS)[0]["since"], at)

    def test_heartbeat_wins_over_stuck(self):
        hb = NOW_MS - 400_000
        doc = self._doc([self._lane(heartbeat_at=hb, at=NOW_MS - 1_000_000)])
        self._set_docs([("20261208-2143", doc)])
        records = alerts.evaluate(NOW_MS)
        self.assertEqual((records[0]["reason"], records[0]["since"]), ("heartbeat", hb))

    def test_terminal_states_skipped(self):
        lanes = [
            self._lane("d", state="d", at=NOW_MS - 1_000_000),
            self._lane("e", state="e", heartbeat_at=NOW_MS - 400_000, session="s"),
            self._lane("x", state="x", at=NOW_MS - 1_000_000),
        ]
        self._set_docs([("20261208-2143", self._doc(lanes))])
        self.assertEqual(alerts.evaluate(NOW_MS), [])

    def test_done_batch_skipped(self):
        doc = self._doc([self._lane(at=NOW_MS - 1_000_000)], done=True)
        self._set_docs([("20261208-2143", doc)])
        self.assertEqual(alerts.evaluate(NOW_MS), [])

    def test_non_live_batch_skipped(self):
        doc = self._doc([self._lane(at=NOW_MS - 1_000_000)],
                        ts=NOW_MS - state.STALE_MS - 1)
        self._set_docs([("20261208-2143", doc)])
        self.assertEqual(alerts.evaluate(NOW_MS), [])

    def test_stale_at_without_heartbeat_is_stuck(self):
        at = NOW_MS - 900_000
        self._set_docs([("20261208-2143", self._doc([self._lane(at=at)]))])
        records = alerts.evaluate(NOW_MS)
        self.assertEqual((records[0]["reason"], records[0]["since"]), ("stuck", at))

    def test_dead_watcher_evidence_escalates(self):
        hb = NOW_MS - 300_000
        doc = self._doc([self._lane(session="ses_1", heartbeat_at=hb)])
        self._set_docs([("20261208-2143", doc)])
        with mock.patch.object(alerts, "_dead_watcher_evidence", return_value=True):
            records = alerts.evaluate(NOW_MS)
        self.assertEqual((records[0]["reason"], records[0]["since"]), ("dead-session", hb))
        with mock.patch.object(alerts, "_dead_watcher_evidence", return_value=False):
            records = alerts.evaluate(NOW_MS)
        self.assertEqual(records[0]["reason"], "heartbeat")

    def test_dead_watcher_evidence_called_once_per_evaluate(self):
        doc = self._doc([
            self._lane("A", session="ses_1", heartbeat_at=NOW_MS - 300_000),
            self._lane("B", session="ses_2", heartbeat_at=NOW_MS - 400_000),
        ])
        self._set_docs([("20261208-2143", doc)])
        with mock.patch.object(alerts, "_dead_watcher_evidence", return_value=True) as evidence:
            records = alerts.evaluate(NOW_MS)
        self.assertEqual([r["reason"] for r in records], ["dead-session", "dead-session"])
        evidence.assert_called_once_with()


class BudgetRecordTests(_Harness):
    def _records(self, doc):
        self._set_docs([("20261208-2143", doc)])
        return alerts._budget_records(NOW_MS)

    def test_below_warn_threshold_no_record(self):
        doc = self._doc([], budget=1000, usage={"s": {"in": 799, "at": 100}})
        self.assertEqual(self._records(doc), [])

    def test_warn_at_exactly_eighty_percent(self):
        doc = self._doc([], budget=1000, usage={"s": {"in": 800, "at": 100}})
        self.assertEqual(
            self._records(doc),
            [{"batch": "20261208-2143", "lane": "ALL", "kind": "team",
              "reason": "budget-warn", "since": 100}],
        )

    def test_hard_at_exactly_limit(self):
        doc = self._doc([], budget=1000, usage={"s": {"in": 1000, "at": 100}})
        self.assertEqual(self._records(doc)[0]["reason"], "budget-hard")

    def test_cost_record_omitted_when_usage_unpriceable(self):
        doc = self._doc([], budget=10000, budget_cost=1,
                        usage={"s": {"in": 100, "model": "unpriced", "at": 5}})
        self.assertEqual(self._records(doc), [])

    def test_cost_hard_and_lane_all_with_max_since(self):
        self._write_prices({"m": {"in": 3}})
        doc = self._doc([], budget_cost=1, usage={
            "s": {"in": 1_000_000, "model": "m", "at": 100},
            "t": {"in": 1, "model": "m", "at": 5000},
        })
        self.assertEqual(
            self._records(doc),
            [{"batch": "20261208-2143", "lane": "ALL", "kind": "team",
              "reason": "budget-hard", "since": 5000}],
        )

    def test_non_positive_or_non_numeric_limits_ignored(self):
        for value in (0, -5, True, "1000", None):
            with self.subTest(value=value):
                doc = self._doc([], budget=value, budget_cost=value,
                                usage={"s": {"in": 1_000_000, "model": "m", "at": 1}})
                self._write_prices({"m": {"in": 3}})
                self.assertEqual(self._records(doc), [])


class CooldownMsTests(_Harness):
    def test_default_fallbacks(self):
        for value in (None, "", "  ", "abc", "0", "-5", "1.5"):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop(alerts.COOLDOWN_ENV, None)
                else:
                    os.environ[alerts.COOLDOWN_ENV] = value
                self.assertEqual(alerts._cooldown_ms(), alerts.DEFAULT_COOLDOWN_MS)

    def test_positive_override_is_stripped(self):
        os.environ[alerts.COOLDOWN_ENV] = " 2500 "
        self.assertEqual(alerts._cooldown_ms(), 2500)


class FmtAgeTests(_Harness):
    def test_table(self):
        cases = {
            0: "0m", 59999: "0m", 60000: "1m", 3_599_999: "59m",
            3_600_000: "1h00m", 86_399_999: "23h59m", 86_400_000: "1d00h",
            90_000_000: "1d01h", -5: "0m",
        }
        for age, expected in cases.items():
            with self.subTest(age=age):
                self.assertEqual(alerts._fmt_age(age), expected)


class NotifiersConfiguredTests(_Harness):
    def test_configuration_pairs(self):
        cases = (
            ({}, False),
            ({alerts.WEBHOOK_ENV: "", alerts.DESKTOP_ENV: "   "}, False),
            ({alerts.WEBHOOK_ENV: "http://127.0.0.1:9/hook"}, True),
            ({alerts.DESKTOP_ENV: "1"}, True),
        )
        for env, expected in cases:
            with self.subTest(env=env):
                os.environ.pop(alerts.WEBHOOK_ENV, None)
                os.environ.pop(alerts.DESKTOP_ENV, None)
                os.environ.update(env)
                self.assertEqual(alerts._notifiers_configured(), expected)


# ---- 3. Webhook notifier --------------------------------------------------


class WebhookNotifierTests(_Harness):
    URL = "http://127.0.0.1:9/hook"

    def test_payload_allowlist_and_request_shape(self):
        rec = self._rec(batch="20261208-2143", lane="A", since=NOW_MS - 60_000)
        rec.update({key: "SECRET-" + key for key in SECRET_KEYS})
        with mock.patch.dict(os.environ, {alerts.WEBHOOK_ENV: self.URL}), \
                mock.patch.object(alerts.urllib.request, "urlopen") as urlopen:
            alerts._notify_webhook(rec, NOW_MS)
        req = urlopen.call_args.args[0]
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(
            set(payload), {"text", "batch", "lane", "kind", "reason", "since", "age_ms"},
        )
        self.assertEqual(payload["text"], "board alert: stuck 20261208-2143/A (1m)")
        self.assertEqual(payload["age_ms"], 60_000)
        self.assertNotIn("SECRET-", json.dumps(payload))
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, self.URL)
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], alerts.NOTIFY_TIMEOUT_S)

    def test_best_effort_failures(self):
        http_error = urllib.error.HTTPError(self.URL, 500, "boom", {}, None)
        self.addCleanup(http_error.close)  # 3.14 _TemporaryFileWrapper would warn on GC
        failures = (
            urllib.error.URLError("down"),
            OSError("err"),
            TimeoutError("slow"),
            http_error,
            ValueError("bad"),
        )
        for exc in failures:
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch.dict(os.environ, {alerts.WEBHOOK_ENV: self.URL}), \
                    mock.patch.object(alerts.urllib.request, "urlopen", side_effect=exc) as urlopen:
                alerts._notify_webhook(self._rec(), NOW_MS)  # must not raise
                self.assertEqual(urlopen.call_count, 1)

    def test_unset_or_blank_url_skips_network(self):
        for value in (None, "", "   "):
            with self.subTest(value=value), \
                    mock.patch.object(alerts.urllib.request, "urlopen") as urlopen:
                os.environ.pop(alerts.WEBHOOK_ENV, None)
                if value is not None:
                    os.environ[alerts.WEBHOOK_ENV] = value
                alerts._notify_webhook(self._rec(), NOW_MS)
                urlopen.assert_not_called()

    def test_malformed_url_never_attempts_network(self):
        with mock.patch.dict(os.environ, {alerts.WEBHOOK_ENV: "not-a-url"}), \
                mock.patch.object(alerts.urllib.request, "urlopen") as urlopen:
            # Request(...) raises ValueError inside the guarded block.
            alerts._notify_webhook(self._rec(), NOW_MS)
            urlopen.assert_not_called()

    def test_non_http_scheme_does_not_raise(self):
        # Scheme hardening is out of scope; only pin "best-effort, never raises".
        for url in ("file:///tmp/x", "ftp://example.invalid/x"):
            with self.subTest(url=url), \
                    mock.patch.dict(os.environ, {alerts.WEBHOOK_ENV: url}), \
                    mock.patch.object(alerts.urllib.request, "urlopen") as urlopen:
                alerts._notify_webhook(self._rec(), NOW_MS)
                self.assertEqual(urlopen.call_count, 1)


# ---- 4. Desktop notifier --------------------------------------------------


class DesktopNotifierTests(_Harness):
    def test_guard_skips_when_unset_or_blank(self):
        for value in (None, "   "):
            with self.subTest(value=value), \
                    mock.patch.object(alerts.subprocess, "run") as run, \
                    mock.patch.object(alerts.sys, "platform", "darwin"):
                os.environ.pop(alerts.DESKTOP_ENV, None)
                if value is not None:
                    os.environ[alerts.DESKTOP_ENV] = value
                alerts._notify_desktop(self._rec(), NOW_MS)
                run.assert_not_called()

    def test_notify_send_receives_raw_body_and_stops(self):
        body = "stuck " + HOSTILE + "/A (1m)"
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run",
                                  return_value=mock.Mock(returncode=0)) as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"):
            alerts._notify_desktop(self._rec(batch=HOSTILE), NOW_MS)
        run.assert_called_once_with(
            ["notify-send", "board alert", body],
            capture_output=True, timeout=alerts.NOTIFY_TIMEOUT_S,
        )

    def test_darwin_fallback_uses_osascript(self):
        body = "stuck 20261208-2143/A (1m)"
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"):
            run.side_effect = [FileNotFoundError("no notify-send"), mock.DEFAULT]
            alerts._notify_desktop(self._rec(), NOW_MS)
        self.assertEqual(run.call_count, 2)
        first, second = run.call_args_list
        self.assertEqual(first.args[0], ["notify-send", "board alert", body])
        self.assertEqual(second.args[0][0], "osascript")
        self.assertEqual(second.args[0][1], "-e")
        script = second.args[0][2]
        self.assertEqual(second.kwargs, {"capture_output": True, "timeout": alerts.NOTIFY_TIMEOUT_S})
        self.assertTrue(script.startswith('display notification "'))
        self.assertTrue(script.endswith(' with title "board alert"'))

    def test_timeout_from_notify_send_swallowed_on_linux(self):
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "linux"):
            run.side_effect = [alerts.subprocess.TimeoutExpired("notify-send", 2)]
            alerts._notify_desktop(self._rec(), NOW_MS)  # must not raise
        self.assertEqual(run.call_count, 1)

    def test_osascript_failure_swallowed(self):
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"):
            run.side_effect = [FileNotFoundError("no notify-send"), OSError("boom")]
            alerts._notify_desktop(self._rec(), NOW_MS)  # must not raise
        self.assertEqual(run.call_count, 2)

    def test_desktop_applescript_escapes_hostile_body_safely(self):
        """AppleScript literals are escaped, so hostile batch ids stay valid.

        A batch/lane id may contain `"`, `\\`, CR or LF (`board init --batch`
        has no charset check). The generated script must therefore carry no raw
        newline/CR and the decoded literal must reproduce the body exactly.
        """
        rec = self._rec(batch=HOSTILE)
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"):
            run.side_effect = [FileNotFoundError("no notify-send"), mock.DEFAULT]
            alerts._notify_desktop(rec, NOW_MS)
        self.assertEqual(run.call_count, 2)
        script = run.call_args_list[1].args[0][2]
        self.assertNotIn("\n", script)
        self.assertNotIn("\r", script)
        prefix, suffix = 'display notification "', ' with title "board alert"'
        self.assertTrue(script.startswith(prefix))
        self.assertTrue(script.endswith(suffix))
        # The suffix starts at the body literal's closing quote, so drop that
        # quote too when extracting the escaped body.
        inner = script[len(prefix):-len(suffix) - 1]
        self.assertEqual(_applescript_unescape(inner), "stuck " + HOSTILE + "/A (1m)")

    def test_applescript_literal_round_trips(self):
        cases = ("plain text", '"quoted"', "back\\slash", "cr\rhere", "lf\nhere", "tab\there")
        for text in cases:
            with self.subTest(text=text):
                encoded = alerts._applescript_literal(text)
                self.assertEqual(_applescript_unescape(encoded), text)
                self.assertNotIn("\r", encoded)
                self.assertNotIn("\n", encoded)

    def test_osascript_nonzero_returncode_reports_best_effort(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"), \
                contextlib.redirect_stderr(stderr):
            run.side_effect = [FileNotFoundError("no notify-send"), mock.Mock(returncode=3)]
            alerts._notify_desktop(self._rec(), NOW_MS)  # must not raise
        self.assertEqual(run.call_count, 2)
        line = stderr.getvalue()
        self.assertIn("osascript", line)
        self.assertIn("3", line)

    def test_osascript_zero_returncode_is_silent(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {alerts.DESKTOP_ENV: "1"}), \
                mock.patch.object(alerts.subprocess, "run") as run, \
                mock.patch.object(alerts.sys, "platform", "darwin"), \
                contextlib.redirect_stderr(stderr):
            run.side_effect = [FileNotFoundError("no notify-send"), mock.Mock(returncode=0)]
            alerts._notify_desktop(self._rec(), NOW_MS)
        self.assertEqual(stderr.getvalue(), "")


# ---- 5. Cooldown carry-over ----------------------------------------------


class EvaluateAndNotifyTests(_Harness):
    def setUp(self):
        super().setUp()
        self._set_docs([("20261208-2143", self._doc([self._lane(at=NOW_MS - 900_000)]))])

    def _notify(self, webhook_url=None, cooldown=None):
        env = {}
        if webhook_url is not None:
            env[alerts.WEBHOOK_ENV] = webhook_url
        if cooldown is not None:
            env[alerts.COOLDOWN_ENV] = cooldown
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(alerts, "_notify_webhook") as webhook, \
                mock.patch.object(alerts, "_notify_desktop") as desktop:
            records = alerts.evaluate_and_notify(NOW_MS)
        return records, webhook, desktop

    def test_notifiers_unconfigured_adds_no_notified_at(self):
        records, webhook, desktop = self._notify()
        self.assertEqual(len(records), 1)
        self.assertNotIn("notified_at", records[0])
        webhook.assert_not_called()
        desktop.assert_not_called()

    def test_fresh_record_notified_and_stamped(self):
        records, webhook, desktop = self._notify(webhook_url="http://127.0.0.1:9/hook")
        self.assertEqual(records[0]["notified_at"], NOW_MS)
        self.assertEqual(webhook.call_count, 1)
        self.assertEqual(desktop.call_count, 1)

    def test_recent_notification_carried_within_cooldown(self):
        old_at = NOW_MS - 1000
        self._write_index([{"batch": "20261208-2143", "lane": "A",
                            "reason": "stuck", "notified_at": old_at}])
        records, webhook, desktop = self._notify(webhook_url="http://127.0.0.1:9/hook")
        self.assertEqual(records[0]["notified_at"], old_at)
        webhook.assert_not_called()
        desktop.assert_not_called()

    def test_cooldown_boundary_re_notifies(self):
        for old_at in (NOW_MS - 900_000, NOW_MS - 900_001):
            with self.subTest(old_at=old_at):
                self._write_index([{"batch": "20261208-2143", "lane": "A",
                                    "reason": "stuck", "notified_at": old_at}])
                records, webhook, _ = self._notify(webhook_url="http://127.0.0.1:9/hook")
                self.assertEqual(records[0]["notified_at"], NOW_MS)
                self.assertEqual(webhook.call_count, 1)

    def test_cooldown_env_override_re_notifies(self):
        self._write_index([{"batch": "20261208-2143", "lane": "A",
                            "reason": "stuck", "notified_at": NOW_MS - 1000}])
        records, webhook, _ = self._notify(
            webhook_url="http://127.0.0.1:9/hook", cooldown="1000",
        )
        self.assertEqual(records[0]["notified_at"], NOW_MS)
        self.assertEqual(webhook.call_count, 1)

    def test_repeated_evaluation_is_idempotent(self):
        first, _, _ = self._notify()
        second, _, _ = self._notify()
        self.assertEqual(first, second)
        self.assertEqual(len(second), 1)

    def test_seeded_index_is_not_re_notified(self):
        records, webhook, _ = self._notify(webhook_url="http://127.0.0.1:9/hook")
        self.assertEqual(webhook.call_count, 1)
        self._write_index(records)
        carried, webhook_again, desktop_again = self._notify(
            webhook_url="http://127.0.0.1:9/hook",
        )
        self.assertEqual([r["notified_at"] for r in carried], [r["notified_at"] for r in records])
        webhook_again.assert_not_called()
        desktop_again.assert_not_called()


if __name__ == "__main__":
    unittest.main()
