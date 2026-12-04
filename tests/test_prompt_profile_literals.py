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
PREFLIGHT_PROMPTS = (
    "workflows/commands/team.md",
    "workflows/commands/ship.md",
    "workflows/agents/shipper.md",
    "workflows/agents/lead.md",
    "workflows/agents/register-sync.md",
)
# Pin each binding paragraph, not just any `wf preflight` mention: a bare
# substring passes on stray prose (removing a prompt's binding paragraph would
# not fail), so anchor the full invocation and the SKILL_DIR binding where the
# prompt owns one.
PREFLIGHT_BINDINGS = {
    "workflows/commands/team.md": (
        "run `python3 ~/.config/opencode/wf preflight`",
    ),
    "workflows/commands/ship.md": (
        '`python3 ~/.config/opencode/wf preflight --items "<ID>" --repo "<repo>"`',
    ),
    "workflows/agents/shipper.md": (
        "`python3 ~/.config/opencode/wf preflight --items <ID> --repo <repo>`",
    ),
    "workflows/agents/lead.md": (
        "Run `python3 ~/.config/opencode/wf preflight` once and parse its stable",
        'SKILL_DIR="$(dirname "$(realpath "$WF")")/skills/feature-brief"',
    ),
    "workflows/agents/register-sync.md": (
        "`python3 ~/.config/opencode/wf preflight` once (the same",
        'SKILL_DIR="$(dirname "$(realpath "$WF")")/skills/feature-brief"',
    ),
}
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
                for snippet in PREFLIGHT_BINDINGS[rel]:
                    self.assertIn(
                        snippet,
                        text,
                        f"{rel} does not bind the profile: missing {snippet!r}",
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


ALL_PROMPTS = PROMPTS + (
    "workflows/agents/brief-writer.md",
    "workflows/agents/implementer.md",
    "workflows/agents/reviewer.md",
    "workflows/agents/register-sync.md",
)


class PromptToolchainNeutralityTest(unittest.TestCase):
    """Guards BUG-011: prompts resolve scripts and gates from the profile.

    The register-sync `wf preflight` literal asserted here is the seam BUG-008
    left open when it rewrote that prompt's close-out dispatch.
    """

    def test_no_absolute_home_or_harness_skill_paths(self):
        for rel in ALL_PROMPTS:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                match = ABSOLUTE_HOME.search(text)
                self.assertIsNone(
                    match,
                    f"{rel} contains absolute home path {match.group(0) if match else ''}",
                )
                self.assertNotIn(
                    "/skills/feature-brief/scripts/",
                    text,
                    f"{rel} inlines a feature-brief script path",
                )

    def test_skill_scripts_use_resolved_skill_dir(self):
        for rel in (
            "workflows/agents/lead.md",
            "workflows/agents/brief-writer.md",
            "workflows/agents/register-sync.md",
        ):
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                self.assertIn(
                    "$SKILL_DIR/scripts/",
                    text,
                    f"{rel} does not resolve feature-brief scripts via $SKILL_DIR",
                )

    def test_gate_commands_are_profile_or_repo_declared(self):
        for rel in ("workflows/agents/lead.md", "workflows/agents/implementer.md"):
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            lowered = text.lower()
            with self.subTest(rel=rel):
                self.assertNotIn("pytest", lowered)
                self.assertNotIn("pythonpath", lowered)
                self.assertNotIn(".venv", lowered)
                self.assertIn("wf gate", text)
                self.assertIn("lint_gate", text)

    def test_reviewer_uses_generic_pii_and_profile_roots(self):
        text = (REPO_DIR / "workflows/agents/reviewer.md").read_text(encoding="utf-8")
        lowered = text.lower()
        for literal in ("national-id", "record", "/mnt/c/", "/home/"):
            with self.subTest(literal=literal):
                self.assertNotIn(literal, lowered)
        self.assertIn("issues.adapter", text)
        self.assertIn("briefs.dir", text)


if __name__ == "__main__":
    unittest.main()
