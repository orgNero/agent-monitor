"""Tests for brief_check.py one-shot brief linter."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from brief_check import check, main

VALID_FULL = """\
---
created: 2026-12-03 11:00
updated: 2026-12-03 11:00
---
You are fixing BUG-200 in `repo-engine`.

## Relevant Files & Paths

### Target Files to Modify
- `src/foo.py` — `bar():L10-L25`

### Read-Only Reference (DO NOT EDIT)
- `src/baz.py` — `qux():L1-L20`

### Test Files to Run & Extend
- `tests/test_foo.py`
"""

VALID_SLICED = """\
---
created: 2026-12-03 11:00
updated: 2026-12-03 11:00
---
# EX-IDEA-099 — cross-repo test

## Slice 1 — `repo-engine` @ `main` (`abc1234`)

### Target Files to Modify
- `src/engine.py` — `fn():L1-L20`

### Test Files to Run & Extend
- `tests/test_engine.py`

## Slice 2 — `repo-utils` @ `main` (`def5678`)

### Target Files to Modify
- `tools/apply.py` — `run():L40-L60`

### Test Files to Run & Extend
- `tools/tests/test_apply.py`
"""


class BriefCheckTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def write_brief(self, text: str, name: str = "BUG-200.md") -> Path:
        p = self.tmp_path / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_valid_full_passes(self):
        p = self.write_brief(VALID_FULL)
        rep, summary = check(p)
        self.assertEqual(rep.errors, [])
        self.assertEqual(rep.warns, [])
        self.assertIn("BRIEF_CHECK PASS", summary)
        self.assertIn("budget=12.0KB", summary)

    def test_sliced_gets_extra_budget(self):
        # 13 KB: over single-repo 12 KB, well inside 2-slice 16 KB budget
        body = VALID_SLICED + "\n" + ("x" * 12500) + "\n"
        p = self.write_brief(body, "EX-IDEA-099.md")
        rep, summary = check(p)
        self.assertEqual(rep.errors, [])
        self.assertEqual(rep.warns, [])
        self.assertIn("slices=2", summary)
        self.assertIn("budget=16.0KB", summary)

    def test_over_budget_warns_not_errors_until_hard_cap(self):
        # 13 KB single-repo -> WARN (12 < 13 <= 15)
        p1 = self.write_brief(VALID_FULL + "\n" + ("a" * 13000) + "\n", "warn.md")
        rep1, _ = check(p1)
        self.assertEqual(rep1.errors, [])
        self.assertTrue(any("WARN  size:" in w for w in rep1.warns))

        # 16 KB single-repo -> ERROR (> 15 KB hard cap)
        p2 = self.write_brief(VALID_FULL + "\n" + ("a" * 16000) + "\n", "err.md")
        rep2, _ = check(p2)
        self.assertTrue(any("ERROR size:" in e for e in rep2.errors))

    def test_mini_growth_warns_instead_of_forcing_trim_loop(self):
        mini = """\
---
created: 2026-12-03 11:00
updated: 2026-12-03 11:00
---
## Delta & Decisions
Fix a thing.

## Files
- `src/a.py` — `f():L1-L5`

## Acceptance & Verification
Run pytest.
""" + ("x" * 3000)
        p = self.write_brief(mini)
        rep, summary = check(p)
        self.assertEqual(rep.errors, [])
        self.assertTrue(any("WARN  size:" in w for w in rep.warns))
        self.assertIn("kind=mini", summary)

    def test_wikilink_and_placeholder_rules_ignore_code(self):
        ok = (
            VALID_FULL
            + "\nKeep zero `[[...]]` wikilinks and bump `updated: YYYY-MM-DD HH:mm`.\n"
            + "```python\nx = [[1, 2]]  # TODO inside code\n```\n"
        )
        rep_ok, _ = check(self.write_brief(ok, "ok.md"))
        self.assertEqual(rep_ok.errors, [])

        bad = VALID_FULL + "\nSee [[Other Note]] and TODO fill this in.\n"
        rep_bad, _ = check(self.write_brief(bad, "bad.md"))
        self.assertTrue(any("ERROR wikilink:" in e for e in rep_bad.errors))
        self.assertTrue(any("ERROR placeholder:" in e for e in rep_bad.errors))

    def test_missing_frontmatter_and_sections_error(self):
        p = self.write_brief("No frontmatter or sections.\n")
        rep, _ = check(p)
        self.assertTrue(any("ERROR frontmatter:" in e for e in rep.errors))
        self.assertTrue(any("ERROR sections:" in e for e in rep.errors))

    def test_warns_on_missing_coordinates_must_read_and_long_code_paste(self):
        files = "\n".join(f"- `src/m{i}.py` — `f():L1-L5`" for i in range(7))
        code = "```python\n" + "\n".join(f"x = {i}" for i in range(15)) + "\n```"
        text = f"""\
---
created: 2026-12-03 11:00
updated: 2026-12-03 11:00
---
### Target Files to Modify
- `src/no_lines.py`
{files}

### Test Files to Run & Extend
- `tests/test_no_lines.py`

{code}
"""
        rep, _ = check(self.write_brief(text))
        self.assertEqual(rep.errors, [])
        self.assertTrue(
            any("WARN  coordinates:" in w and "src/no_lines.py" in w for w in rep.warns)
        )
        self.assertFalse(any("test_no_lines.py" in w for w in rep.warns))
        self.assertTrue(any("WARN  must-read:" in w for w in rep.warns))
        self.assertTrue(any("WARN  code-paste:" in w for w in rep.warns))

    def test_path_re_accepts_non_python_extensions(self):
        no_ref = VALID_FULL.replace(
            "- `src/foo.py` — `bar():L10-L25`", "- `src/main.go`"
        )
        rep, _ = check(self.write_brief(no_ref, "go_noref.md"))
        self.assertTrue(
            any("WARN  coordinates:" in w and "src/main.go" in w for w in rep.warns),
            rep.warns,
        )

        with_ref = VALID_FULL.replace(
            "- `src/foo.py` — `bar():L10-L25`",
            "- `src/main.go` — `handler():L10-L25`",
        )
        rep, _ = check(self.write_brief(with_ref, "go_ref.md"))
        self.assertFalse(any("src/main.go" in w for w in rep.warns), rep.warns)

        extensions = (
            "go", "rs", "java", "rb", "cs", "cpp", "c", "kt", "php",
            "swift", "scala", "sh",
        )
        for ext in extensions:
            with self.subTest(ext=ext):
                text = VALID_FULL.replace(
                    "- `src/foo.py` — `bar():L10-L25`",
                    f"- `src/main.{ext}`",
                )
                rep, _ = check(self.write_brief(text, f"main_{ext}.md"))
                self.assertTrue(
                    any(
                        "WARN  coordinates:" in w and f"src/main.{ext}" in w
                        for w in rep.warns
                    ),
                    f"{ext}: {rep.warns}",
                )

    def test_wikilink_check_can_be_warned_or_disabled(self):
        p = self.write_brief(VALID_FULL + "\nSee [[Other Note]].\n", "wikilinks.md")

        rep, _ = check(p)
        self.assertTrue(any("ERROR wikilink:" in e for e in rep.errors))

        rep, _ = check(p, wikilinks="warn")
        self.assertTrue(any("WARN  wikilink:" in w for w in rep.warns))
        self.assertEqual(rep.errors, [])

        rep, _ = check(p, wikilinks="off")
        self.assertFalse(any("wikilink" in e for e in rep.errors))
        self.assertFalse(any("wikilink" in w for w in rep.warns))

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main([str(p), "--wikilinks", "off"]), 0)

    def test_cli_exit_codes(self):
        p = self.write_brief(VALID_FULL)
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main([str(p)]), 0)
            self.assertIn("BRIEF_CHECK PASS", out.getvalue())
            self.assertEqual(main([str(self.tmp_path / "missing.md")]), 2)


if __name__ == "__main__":
    unittest.main()
