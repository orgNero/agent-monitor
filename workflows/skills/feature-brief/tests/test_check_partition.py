"""Tests for register_locate.check_partition, incl. repo-sliced cross-repo lanes."""

import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from register_locate import check_partition


class Captured:
    def __init__(self, out: str, err: str) -> None:
        self.out = out
        self.err = err


class CheckPartitionTest(unittest.TestCase):
    def run_partition(self, requested, lanes, deferred=""):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = check_partition(requested, lanes, deferred)
        return rc, Captured(out.getvalue(), err.getvalue())

    def test_plain_partition_ok(self):
        rc, cap = self.run_partition("BUG-1..BUG-3", "A=BUG-1; B=BUG-2", "BUG-3")
        self.assertEqual(rc, 0)
        self.assertIn("PARTITION OK", cap.out)

    def test_plain_duplicate_still_fails(self):
        rc, cap = self.run_partition("BUG-1", "A=BUG-1; B=BUG-1")
        self.assertEqual(rc, 1)
        self.assertIn("DUPLICATE_ITEMS: BUG-1 (A+B)", cap.out)

    def test_repo_slices_cover_one_item(self):
        rc, cap = self.run_partition(
            "BUG-195, EX-IDEA-025",
            "A=BUG-195; F1=EX-IDEA-025@repo-engine; F2=EX-IDEA-025@repo-utils",
        )
        self.assertEqual(rc, 0, cap.out)
        self.assertIn("2 requested = 2 assigned", cap.out)
        self.assertIn(
            "REPO_SLICED: EX-IDEA-025 (F1@repo-engine + F2@repo-utils)",
            cap.out,
        )

    def test_same_slice_twice_is_duplicate(self):
        rc, cap = self.run_partition(
            "EX-IDEA-025", "F1=EX-IDEA-025@repo-a; F2=EX-IDEA-025@repo-a"
        )
        self.assertEqual(rc, 1)
        self.assertIn("DUPLICATE_ITEMS: EX-IDEA-025 (F1+F2)", cap.out)

    def test_sliced_plus_unsliced_is_duplicate(self):
        rc, cap = self.run_partition("EX-IDEA-025", "F=EX-IDEA-025; F2=EX-IDEA-025@repo-b")
        self.assertEqual(rc, 1)
        self.assertIn("DUPLICATE_ITEMS", cap.out)

    def test_single_slice_tag_is_ok(self):
        rc, _ = self.run_partition("BUG-7", "A=BUG-7@repo-models")
        self.assertEqual(rc, 0)

    def test_slice_assigned_and_deferred_overlaps(self):
        rc, cap = self.run_partition(
            "EX-IDEA-025", "F1=EX-IDEA-025@repo-a", "EX-IDEA-025@repo-b"
        )
        self.assertEqual(rc, 1)
        self.assertIn("ASSIGNED_AND_DEFERRED: EX-IDEA-025", cap.out)

    def test_slice_on_range_rejected(self):
        rc, cap = self.run_partition("BUG-1..BUG-3", "A=BUG-1..BUG-3@repo-a")
        self.assertEqual(rc, 2)
        self.assertIn("repo slice on a range", cap.err)

    def test_requested_item_missing(self):
        for missing_lanes in ("A=EX-IDEA-025@repo-a",):
            with self.subTest(missing_lanes=missing_lanes):
                rc, cap = self.run_partition("EX-IDEA-025, BUG-9", missing_lanes)
                self.assertEqual(rc, 1)
                self.assertIn("MISSING: BUG-9", cap.out)


if __name__ == "__main__":
    unittest.main()
