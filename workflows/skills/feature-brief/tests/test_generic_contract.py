"""Genericity contract for the versioned feature-brief skill docs."""

import re
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]

PROJECT_SPECIFIC = re.compile(
    r"\.venv/bin/python|/home/[^/\s]+/|/mnt/[a-zA-Z]/|prompts_dir",
    re.IGNORECASE,
)

TEMPLATES = (
    SKILL_ROOT / "resources" / "mini-brief-template.md",
    SKILL_ROOT / "resources" / "bug-brief-template.md",
    SKILL_ROOT / "resources" / "feature-brief-template.md",
)

PLACEHOLDERS = ("<repo_path>", "<test_cmd>", "<lint_gate>")


def doc_paths():
    return [
        SKILL_ROOT / "SKILL.md",
        *sorted((SKILL_ROOT / "references").glob("*.md")),
        *sorted((SKILL_ROOT / "resources").glob("*.md")),
    ]


class GenericContractTest(unittest.TestCase):
    def test_docs_have_no_project_specific_tokens(self):
        offenders = []
        for path in doc_paths():
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                match = PROJECT_SPECIFIC.search(line)
                if match:
                    offenders.append(
                        f"{path.relative_to(SKILL_ROOT)}:{lineno}: {match.group(0)}"
                    )
        self.assertEqual(
            offenders,
            [],
            "project-specific tokens found:\n" + "\n".join(offenders),
        )

    def test_invariants_reference_is_generic(self):
        self.assertTrue((SKILL_ROOT / "references" / "project-invariants.md").is_file())
        self.assertEqual(
            {p.name for p in (SKILL_ROOT / "references").glob("*.md")},
            {
                "external-repo-notes.md",
                "project-invariants.md",
                "register-closeout-and-audit.md",
            },
        )
        skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/project-invariants.md", skill)

    def test_templates_use_generic_placeholders(self):
        for template in TEMPLATES:
            text = template.read_text(encoding="utf-8")
            for placeholder in PLACEHOLDERS:
                self.assertIn(
                    placeholder,
                    text,
                    f"{template.name} missing {placeholder}",
                )

    def test_reference_filenames_stable(self):
        for name in ("external-repo-notes.md", "register-closeout-and-audit.md"):
            self.assertTrue(
                (SKILL_ROOT / "references" / name).is_file(),
                f"missing stable reference: {name}",
            )


if __name__ == "__main__":
    unittest.main()
