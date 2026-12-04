"""Tests for workflow prompt profile literals (stdlib only, no live services)."""

import pathlib
import re
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
PROMPTS = (
    "workflows/commands/team.md",
    "workflows/commands/ship.md",
    "workflows/agents/shipper.md",
    "workflows/agents/lead.md",
    "workflows/agents/register-sync.md",
)
# register-sync.md joins PREFLIGHT_PROMPTS once BUG-011 replaces its absolute script invocation.
PREFLIGHT_PROMPTS = (
    "workflows/commands/team.md",
    "workflows/commands/ship.md",
    "workflows/agents/shipper.md",
    "workflows/agents/lead.md",
)
FORBIDDEN = (
    "example",
    ".team-status/board",
    ".worktrees/",
    "prompts/_archive",
)
ABSOLUTE_HOME = re.compile(r"/home/[^/\s]+/")


class PromptProfileLiteralsTest(unittest.TestCase):
    def test_prompts_bind_profile(self):
        for rel in PROMPTS:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            lowered = text.lower()
            with self.subTest(rel=rel):
                for literal in FORBIDDEN:
                    self.assertNotIn(
                        literal.lower(),
                        lowered,
                        f"{rel} contains profile literal {literal!r}",
                    )
        for rel in PREFLIGHT_PROMPTS:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                match = ABSOLUTE_HOME.search(text)
                self.assertIsNone(
                    match,
                    f"{rel} contains absolute home path {match.group(0) if match else ''}",
                )
                self.assertIn(
                    "wf preflight",
                    text,
                    f"{rel} does not bind the profile with wf preflight",
                )


class PromptReadBudgetMarkersTest(unittest.TestCase):
    """Stable markers for EX-IDEA-040 read-budget wording."""

    MARKERS = {
        "workflows/agents/brief-writer.md": "**Range reads:**",
        "workflows/agents/implementer.md": "beyond the cited anchors",
        "workflows/agents/reviewer.md": "## Read budget (soft)",
        "workflows/agents/lead.md": "direct:<lane>",
    }

    def test_read_budget_markers(self):
        for rel, marker in self.MARKERS.items():
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                self.assertIn(
                    marker,
                    text,
                    f"{rel} is missing read-budget marker {marker!r}",
                )


if __name__ == "__main__":
    unittest.main()
