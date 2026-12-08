"""Tests for canonical workflow prompt profile literals and adapters (stdlib only)."""

import pathlib
import re
import sys
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_DIR / "workflows"

if str(WORKFLOWS) not in sys.path:
    sys.path.insert(0, str(WORKFLOWS))

from adapters import (  # noqa: E402
    RUNTIME_TOKEN_KEYS,
    RuntimePrimitives,
    fallback_primitives,
    get_adapter,
    parse_command,
    parse_frontmatter,
    parse_role,
    render_body,
)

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
    ".team-status/board",
    ".worktrees/",
    "prompts/_archive",
)
ABSOLUTE_HOME = re.compile(r"/home/[^/\s]+/")
MNT_DRIVE = re.compile(r"/mnt/[a-zA-Z]/")
LEFTOVER_TOKEN = re.compile(r"\{\{[^}]+\}\}")
VENDOR_MODEL_RE = re.compile(r"\b(?:claude-|gpt-|gemini-|openai/|anthropic/)", re.IGNORECASE)
FORBIDDEN_RUNTIME_LITERALS = (
    "browser.tabs.open",
    "sessionID",
    "workdir",
    "multiple: true",
    "multiple: false",
    "`question`",
    "the question tool",
    "Load the `feature-brief` skill",
    "Base directory for this skill:",
    "`steps: 30`",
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


class PromptEconomyAndDirectMarkersTest(unittest.TestCase):
    """Stable markers for EX-IDEA-038 auto-direct triage and EX-IDEA-043 budget."""

    MARKERS = {
        "workflows/skills/feature-brief/SKILL.md": (
            "Stage 1 (intake, read-only)",
            "Stage 2 (post-forensics)",
            "STATUS: DIRECT",
        ),
        "workflows/canonical/roles/brief-writer.md": (
            "STATUS: DIRECT",
            "stop-and-escalate",
            "grep -n",
        ),
        "workflows/canonical/roles/lead.md": ("auto-direct:", "(suggest direct:"),
        "workflows/canonical/roles/shipper.md": ("auto-direct:",),
    }

    def test_markers(self):
        for rel, markers in self.MARKERS.items():
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                for marker in markers:
                    self.assertIn(
                        marker,
                        text,
                        f"{rel} is missing triage marker {marker!r}",
                    )

    def test_brief_writer_step_budget(self):
        meta, _body = parse_frontmatter(
            REPO_DIR / "workflows/canonical/roles/brief-writer.md"
        )
        self.assertLessEqual(int(meta["max_steps"]), 40)


ALL_PROMPTS = PROMPTS + (
    "workflows/canonical/roles/brief-writer.md",
    "workflows/canonical/roles/implementer.md",
    "workflows/canonical/roles/reviewer.md",
    "workflows/canonical/roles/explorer.md",
)


class SkillTemplateLiteralGuardTest(unittest.TestCase):
    """EX-IDEA-030: zero personal-path literals across prompts AND skill assets.

    Scans canonical prompts plus the feature-brief skill's SKILL.md, resource
    templates, and scripts. ``tests/`` is excluded on purpose: synthetic
    fixtures there legitimately contain ``/mnt/c/Users/x/``-style literals.
    """

    def scan_targets(self):
        yield from sorted((WORKFLOWS / "canonical" / "roles").glob("*.md"))
        yield from sorted((WORKFLOWS / "canonical" / "commands").glob("*.md"))
        yield WORKFLOWS / "skills" / "feature-brief" / "SKILL.md"
        yield from sorted((WORKFLOWS / "skills" / "feature-brief" / "resources").glob("*.md"))
        yield from sorted((WORKFLOWS / "skills" / "feature-brief" / "scripts").glob("*.py"))

    def test_no_absolute_home_or_mnt_drive_literals(self):
        for path in self.scan_targets():
            rel = path.relative_to(REPO_DIR)
            text = path.read_text(encoding="utf-8")
            with self.subTest(rel=str(rel)):
                for pattern in (ABSOLUTE_HOME, MNT_DRIVE):
                    match = pattern.search(text)
                    self.assertIsNone(
                        match,
                        f"{rel} contains personal path literal {match.group(0) if match else ''}",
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

    def test_helper_clis_are_named_and_skill_dir_fallback_is_scoped(self):
        for rel in (
            "workflows/canonical/roles/lead.md",
            "workflows/canonical/roles/register-sync.md",
            "workflows/canonical/roles/shipper.md",
            "workflows/canonical/commands/team.md",
        ):
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                self.assertIn(
                    "register-locate",
                    text,
                    f"{rel} does not name the register-locate PATH CLI",
                )
        brief_writer = (
            REPO_DIR / "workflows" / "canonical" / "roles" / "brief-writer.md"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "brief-check",
            brief_writer,
            "brief-writer.md does not name the brief-check PATH CLI",
        )

        # `$SKILL_DIR` survives only as the documented fallback in these two.
        fallback_owners = {
            "workflows/canonical/roles/lead.md",
            "workflows/canonical/roles/brief-writer.md",
        }
        for rel in ALL_PROMPTS:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                if rel in fallback_owners:
                    self.assertIn(
                        "$SKILL_DIR/scripts/",
                        text,
                        f"{rel} lost the documented $SKILL_DIR fallback",
                    )
                else:
                    self.assertNotIn(
                        "$SKILL_DIR/scripts/",
                        text,
                        f"{rel} still reaches helper scripts via $SKILL_DIR",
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
        for literal in ("/mnt/c/", "/home/"):
            with self.subTest(literal=literal):
                self.assertNotIn(literal, lowered)
        self.assertIn("national ids", lowered)
        self.assertIn("issues.adapter", text)
        self.assertIn("briefs.dir", text)


class AuditDiffPromptLiteralsTest(unittest.TestCase):
    """EX-IDEA-035: fail-only ``audit-diff`` is wired before review."""

    def test_lead_runs_audit_diff_before_reviewer(self):
        text = (REPO_DIR / "workflows/canonical/roles/lead.md").read_text(encoding="utf-8")
        self.assertIn("{{WF_CMD}} audit-diff --at", text)
        self.assertIn("--range <pinned-sha>..HEAD", text)
        self.assertTrue(
            "forward nothing" in text or "never paste" in text,
            "lead.md does not forbid forwarding a clean audit report",
        )

    def test_reviewer_drops_mechanical_hygiene_and_never_mentions_the_gate(self):
        text = (REPO_DIR / "workflows/canonical/roles/reviewer.md").read_text(encoding="utf-8")
        self.assertNotIn("status -s", text)
        self.assertNotIn("audit-diff", text)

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
                for literal in FORBIDDEN_RUNTIME_LITERALS:
                    self.assertNotIn(
                        literal,
                        text,
                        f"{rel} contains OpenCode runtime primitive literal {literal!r}",
                    )

    def test_adapters_render_cleanly_with_default_targets(self):
        expected_wf = {
            "opencode": "python3 ~/.config/opencode/wf preflight",
            "antigravity": "python3 ~/.gemini/config/plugins/agent-monitor-workflows/wf preflight",
        }
        rendered_by_harness: dict[str, dict[str, str]] = {}
        for harness, wf_prefix in expected_wf.items():
            adapter = get_adapter(harness)
            rendered, _symlinks = adapter.render(
                WORKFLOWS, pathlib.Path(adapter.DEFAULT_TARGET), {}
            )
            by_rel = {item.rel.as_posix(): item.content for item in rendered}
            rendered_by_harness[harness] = by_rel
            for rel, content in by_rel.items():
                with self.subTest(harness=harness, rel=rel):
                    self.assertIsNone(LEFTOVER_TOKEN.search(content))
                    self.assertIsNone(ABSOLUTE_HOME.search(content))
            if harness == "opencode":
                self.assertIn(wf_prefix, by_rel["commands/team.md"])
            else:
                self.assertIn(wf_prefix, by_rel["skills/team/SKILL.md"])
            self.assertIn(wf_prefix, by_rel["agents/lead.md"])

        oc = rendered_by_harness["opencode"]
        self.assertIn("browser.tabs.open({url})", oc["commands/team.md"])
        self.assertIn("browser.tabs.open({url})", oc["agents/lead.md"])
        self.assertIn("browser.tabs.open({path})", oc["agents/lead.md"])
        self.assertIn("one `question` call (`multiple: true`)", oc["agents/lead.md"])
        self.assertIn("one `question` call (`multiple: false`)", oc["agents/lead.md"])
        self.assertIn("`sessionID`", oc["agents/lead.md"])
        self.assertIn("the shell `workdir` parameter", oc["agents/implementer.md"])
        self.assertIn("Load the `feature-brief` skill", oc["agents/shipper.md"])
        self.assertIn("Load the `feature-brief` skill", oc["agents/brief-writer.md"])
        self.assertIn("Base directory for this skill:", oc["agents/brief-writer.md"])

        ag = rendered_by_harness["antigravity"]
        self.assertIn("one `ask_question` call (`is_multi_select: true`)", ag["agents/lead.md"])
        self.assertIn("one `ask_question` call (`is_multi_select: false`)", ag["agents/lead.md"])
        self.assertIn("`send_message`", ag["agents/lead.md"])
        self.assertIn("`conversationId`", ag["agents/lead.md"])
        self.assertIn("`run_command`", ag["agents/implementer.md"])
        self.assertIn(
            "Read `~/.gemini/config/plugins/agent-monitor-workflows/skills/feature-brief/SKILL.md` via `read_file`",
            ag["agents/shipper.md"],
        )
        self.assertIn(
            "`$SKILL_DIR` = `~/.gemini/config/plugins/agent-monitor-workflows/skills/feature-brief`",
            ag["agents/brief-writer.md"],
        )
        for rel, content in ag.items():
            with self.subTest(antigravity_no_opencode=rel):
                for forbidden in (
                    "browser.tabs.open",
                    "sessionID",
                    "workdir",
                    "Base directory for this skill:",
                ):
                    self.assertNotIn(forbidden, content)

    def test_fallback_primitives_render_all_canonical_specs(self):
        target = pathlib.Path("~/.config/minimal-harness")
        primitives = fallback_primitives(target)
        tokens = {
            "WF_CMD": "python3 ~/.config/minimal-harness/wf",
            "ARGUMENTS": "the request",
            **primitives.to_tokens(),
        }
        self.assertEqual(set(primitives.to_tokens().keys()), RUNTIME_TOKEN_KEYS)

        rendered: dict[str, str] = {}
        for rel in ALL_PROMPTS:
            _meta, body = parse_frontmatter(REPO_DIR / rel)
            content = render_body(body, tokens)
            rendered[rel] = content
            with self.subTest(fallback_rel=rel):
                self.assertIsNone(LEFTOVER_TOKEN.search(content))
                self.assertIsNone(ABSOLUTE_HOME.search(content))
                for forbidden in (
                    "browser.tabs.open",
                    "sessionID",
                    "workdir",
                    "ask_question",
                    "send_message",
                    "Base directory for this skill:",
                ):
                    self.assertNotIn(forbidden, content)

        lead = rendered["workflows/canonical/roles/lead.md"]
        self.assertIn("launch a fresh child for each paused item", lead)
        self.assertIn("one concise chat message with numbered, labelled options (multi-select)", lead)
        self.assertIn("one concise chat message with numbered, labelled options (single choice)", lead)
        self.assertIn("Immediately print that URL once in chat as soon as the board is created", lead)

        implementer = rendered["workflows/canonical/roles/implementer.md"]
        self.assertIn("`cd <worktree> && ...` or `git -C <worktree>`", implementer)

        brief_writer = rendered["workflows/canonical/roles/brief-writer.md"]
        self.assertIn("Read `~/.config/minimal-harness/skills/feature-brief/SKILL.md`", brief_writer)
        self.assertIn("`$SKILL_DIR` = `~/.config/minimal-harness/skills/feature-brief`", brief_writer)

    def test_runtime_primitives_reject_empty_bindings(self):
        base = fallback_primitives(pathlib.Path("~/.config/minimal-harness"))
        broken = RuntimePrimitives(**{**base.__dict__, "ask_single": "   "})
        with self.assertRaises(ValueError):
            broken.to_tokens()


class HandoffPromptLiteralsTest(unittest.TestCase):
    """EX-IDEA-036: lanes assemble child prompts from ``wf handoff`` coordinates."""

    FILES = (
        "workflows/canonical/roles/lead.md",
        "workflows/canonical/roles/shipper.md",
    )

    def test_prompts_bind_handoff_coordinates(self):
        for rel in self.FILES:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            with self.subTest(rel=rel):
                self.assertIn("{{WF_CMD}} handoff --batch", text)
                self.assertIn("--lane", text)
                window = self._bullet(text)
                self.assertIn(
                    "AGENTS.md",
                    window,
                    f"{rel} does not tell children to inspect AGENTS.md near handoff",
                )

    @staticmethod
    def _bullet(text):
        start = text.index("{{WF_CMD}} handoff --batch")
        return text[max(0, start - 300) : start + 700]


class HandoffPromptAcceptanceTest(unittest.TestCase):
    """The block is coordinates only, never the brief."""

    def test_bullets_say_coordinates_not_brief(self):
        for rel in HandoffPromptLiteralsTest.FILES:
            text = (REPO_DIR / rel).read_text(encoding="utf-8")
            window = HandoffPromptLiteralsTest._bullet(text)
            with self.subTest(rel=rel):
                self.assertIn("coordinates", window)
                self.assertNotIn("pytest", window.lower())
                self.assertNotIn(".venv", window.lower())


if __name__ == "__main__":
    unittest.main()
