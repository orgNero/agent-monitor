"""Tests for workflow prompt profile literals (stdlib only, no live services)."""

import pathlib
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
PROMPTS = (
    "workflows/commands/team.md",
    "workflows/commands/ship.md",
    "workflows/agents/shipper.md",
    "workflows/agents/lead.md",
)
FORBIDDEN = (
    "example",
    "/home/<user>/repos/",
    ".team-status/board",
    ".worktrees/",
    "prompts/_archive",
)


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
                self.assertIn(
                    "wf preflight",
                    text,
                    f"{rel} does not bind the profile with wf preflight",
                )


if __name__ == "__main__":
    unittest.main()
