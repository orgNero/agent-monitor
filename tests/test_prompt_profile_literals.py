"""Tests for canonical workflow prompt profile literals and adapters (stdlib only)."""

import pathlib
import re
import sys
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_DIR / "workflows"

if str(WORKFLOWS) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS))

from adapters import get_adapter, parse_command, parse_frontmatter, parse_role  # noqa: E402

PROMPTS = (
    "workflows/canonical/commands/team.md",
    "workflows/canonical/commands/ship.md",
    "workflows/canonical/roles/shipper.md",
    "workflows/canonical/roles/lead.md",
    "workflows/canonical/roles/register-sync.md",
)
PREFLIGHT_PROMPTS = PROMPTS
# Pin each binding paragraph, not just any `wf preflight` mention: a bare
# substring passes on stray prose (removing a prompt's binding paragraph would
# not fail), so anchor the full invocation and the SKILL_DIR binding where the
# prompt owns one.
PREFLIGHT_BINDINGS = {
    "workflows/canonical/commands/team.md": (
        "run `{{WF_CMD}} preflight`",
    ),
    "workflows/canonical/commands/ship.md": (
        '`{{WF_CMD}} preflight --items "<ID>" --repo "<repo>"`',
    ),
    "workflows/canonical/roles/shipper.md": (
        "`{{WF_CMD}} preflight --items <ID> --repo <repo>`",
    ),
    "workflows/canonical/roles/lead.md": (
        "Run `{{WF_CMD}} preflight` once and parse its stable",
        'SKILL_DIR="$(dirname "$(realpath "$WF")")/skills/feature-brief"',
    ),
    "workflows/canonical/roles/register-sync.md": (
        "`{{WF_CMD}} preflight` once (the same",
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
LEFTOVER_TOKEN = re.compile(r"\{\{[^}]+\}\}")
VENDOR_MODEL_RE = re.compile(r"\b(?:claude-|gpt-|gemini-|openai/|anthropic/)", re.IGNORECASE)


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
        "workflows/canonical/roles/brief-writer.md": "**Range reads:**",
        "workflows/canonical/roles/implementer.md": "beyond the cited anchors",
        "workflows/canonical/roles/reviewer.md": "## Read budget (soft)",
        "workflows/canonical/roles/lead.md": "direct:<lane>",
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
    "workflows/canonical/roles/brief-writer.md",
    "workflows/canonical/roles/implementer.md",
    "workflows/canonical/roles/reviewer.md",
    "workflows/canonical/roles/explorer.md",
)


class PromptToolchainNeutralityTest(unittest.TestCase):
    """Guards BUG-011 and EX-IDEA-027 canonical purity & adapter rendering."""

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
            "workflows/canonical/roles/lead.md",
            "workflows/canonical/roles/brief-writer.md",
            "workflows/canonical/roles/register-sync.md",
        ):
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                self.assertIn(
                    "$SKILL_DIR/scripts/",
                    text,
                    f"{rel} does not resolve feature-brief scripts via $SKILL_DIR",
                )

    def test_gate_commands_are_profile_or_repo_declared(self):
        for rel in (
            "workflows/canonical/roles/lead.md",
            "workflows/canonical/roles/implementer.md",
        ):
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            lowered = text.lower()
            with self.subTest(rel=rel):
                self.assertNotIn("pytest", lowered)
                self.assertNotIn("pythonpath", lowered)
                self.assertNotIn(".venv", lowered)
                self.assertIn("{{WF_CMD}} gate", text)
                self.assertIn("lint_gate", text)

    def test_reviewer_uses_generic_pii_and_profile_roots(self):
        text = (REPO_DIR / "workflows/canonical/roles/reviewer.md").read_text(encoding="utf-8")
        lowered = text.lower()
        for literal in ("national-id", "record", "/mnt/c/", "/home/"):
            with self.subTest(literal=literal):
                self.assertNotIn(literal, lowered)
        self.assertIn("issues.adapter", text)
        self.assertIn("briefs.dir", text)

    def test_canonical_purity_and_schema(self):
        for src in sorted((WORKFLOWS / "canonical" / "commands").glob("*.md")):
            with self.subTest(src=src.name):
                parse_command(src)
        for src in sorted((WORKFLOWS / "canonical" / "roles").glob("*.md")):
            with self.subTest(src=src.name):
                parse_role(src)
        for rel in ALL_PROMPTS:
            path = REPO_DIR / rel
            text = path.read_text(encoding="utf-8")
            meta, _body = parse_frontmatter(path)
            with self.subTest(rel=rel):
                for forbidden_key in ("mode", "steps", "permissions", "agent"):
                    self.assertNotIn(forbidden_key, meta)
                self.assertNotIn("~/.config/opencode", text)
                self.assertNotIn("$ARGUMENTS", text)
                self.assertIsNone(VENDOR_MODEL_RE.search(text))

    def test_adapters_render_cleanly_with_default_targets(self):
        expected_wf = {
            "opencode": "python3 ~/.config/opencode/wf preflight",
            "antigravity": "python3 ~/.gemini/config/plugins/agent-board-workflows/wf preflight",
        }
        for harness, wf_prefix in expected_wf.items():
            adapter = get_adapter(harness)
            rendered, _symlinks = adapter.render(
                WORKFLOWS, pathlib.Path(adapter.DEFAULT_TARGET), {}
            )
            by_rel = {item.rel.as_posix(): item.content for item in rendered}
            for rel, content in by_rel.items():
                with self.subTest(harness=harness, rel=rel):
                    self.assertIsNone(LEFTOVER_TOKEN.search(content))
                    self.assertIsNone(ABSOLUTE_HOME.search(content))
            if harness == "opencode":
                self.assertIn(wf_prefix, by_rel["commands/team.md"])
            else:
                self.assertIn(wf_prefix, by_rel["skills/team/SKILL.md"])
            self.assertIn(wf_prefix, by_rel["agents/lead.md"])


if __name__ == "__main__":
    unittest.main()
