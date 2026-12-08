"""Antigravity plugin harness adapter for canonical workflow specs."""

from __future__ import annotations

import json
from pathlib import Path

from . import (
    RenderedFile,
    RuntimePrimitives,
    SymlinkEntry,
    display_target,
    format_markdown,
    generated_stamp,
    parse_command,
    parse_role,
    render_body,
)

NAME = "antigravity"
DEFAULT_TARGET = "~/.gemini/config/plugins/agent-monitor-workflows"
SKILL_REL = Path("skills") / "feature-brief"

PLUGIN_MANIFEST = {
    "name": "agent-monitor-workflows",
    "displayName": "Agent Monitor Workflows",
    "version": "1.0.0",
    "description": "Multi-lane team and single-item ship workflows powered by agent-monitor.",
}


def _tools_for_role(meta: dict[str, str]) -> list[str]:
    cap = meta["capabilities"]
    can_ask = meta["can_ask_user"] == "true"
    if cap == "read-only":
        return ["read_file", "run_command"]
    if cap == "write":
        return ["read_file", "edit_file", "write_file", "run_command", "manage_task"]
    tools = [
        "read_file",
        "run_command",
        "manage_task",
        "invoke_subagent",
        "send_message",
        "manage_subagents",
    ]
    if can_ask:
        tools.append("ask_question")
    return tools


def runtime_primitives(target: Path) -> RuntimePrimitives:
    """Return Antigravity-native bindings for workflow runtime primitives."""
    skill_root = f"{display_target(target)}/skills/feature-brief"
    return RuntimePrimitives(
        board_open_short="print the board URL once in chat immediately",
        board_open_lifecycle=(
            "Immediately print that URL once in chat as soon as the board is created "
            "so the operator can open it; never invoke a browser tool to open or "
            "reload status pages."
        ),
        ask_multi="one `ask_question` call (`is_multi_select: true`)",
        ask_single="one `ask_question` call (`is_multi_select: false`)",
        ask_forks="one `ask_question` call",
        child_qa_continuation=(
            "continue each paused child via `send_message` using its `conversationId` "
            "and the operator's answer"
        ),
        worktree_scoping="`cd <worktree> && ...` in `run_command` or `git -C <worktree>`",
        load_feature_brief_skill=f"Read `{skill_root}/SKILL.md` via `read_file`",
        skill_dir_binding=f"`$SKILL_DIR` = `{skill_root}`",
    )


def render(
    workflows_dir: Path,
    target: Path,
    tier_models: dict[str, str],
) -> tuple[list[RenderedFile], list[SymlinkEntry]]:
    """Render Antigravity plugin manifest, skills, agents, and symlinks."""
    tokens = {
        "WF_CMD": f"python3 {display_target(target)}/wf",
        "ARGUMENTS": "the user's request",
        **runtime_primitives(target).to_tokens(),
    }
    rendered: list[RenderedFile] = [
        RenderedFile(
            rel=Path("plugin.json"),
            content=json.dumps(PLUGIN_MANIFEST, indent=2) + "\n",
            source=workflows_dir / "adapters" / "antigravity.py",
            is_markdown=False,
        )
    ]

    for src in sorted((workflows_dir / "canonical" / "commands").glob("*.md")):
        meta, body = parse_command(src)
        fm = [
            f"name: {meta['name']}",
            f"description: {meta['description']}",
        ]
        stamp = generated_stamp(NAME, f"workflows/canonical/commands/{src.name}")
        rendered_body = render_body(body, tokens).rstrip("\n")
        pointer = f"\n\nEntrypoint agent: `agents/{meta['entrypoint_role']}.md`.\n"
        content = format_markdown(fm, stamp, rendered_body + pointer)
        rendered.append(
            RenderedFile(
                rel=Path("skills") / meta["name"] / "SKILL.md",
                content=content,
                source=src,
            )
        )

    for src in sorted((workflows_dir / "canonical" / "roles").glob("*.md")):
        meta, body = parse_role(src)
        is_primary = meta["role"] == "primary"
        fm = [
            f"name: {meta['name']}",
            f"description: {meta['description']}",
            f"subagent: {'false' if is_primary else 'true'}",
            f"mainAgent: {'true' if is_primary else 'false'}",
        ]
        model = tier_models.get(meta["tier"])
        if model:
            fm.append(f"model: {model}")
        tools = ", ".join(_tools_for_role(meta))
        fm.append(f"tools: [{tools}]")
        stamp = generated_stamp(NAME, f"workflows/canonical/roles/{src.name}")
        content = format_markdown(fm, stamp, render_body(body, tokens))
        rendered.append(
            RenderedFile(rel=Path("agents") / src.name, content=content, source=src)
        )

    symlinks: list[SymlinkEntry] = []
    skill = workflows_dir / SKILL_REL
    if skill.is_dir():
        symlinks.append(SymlinkEntry(rel=SKILL_REL, source=skill))
    wf = workflows_dir / "wf.py"
    if wf.is_file():
        symlinks.append(SymlinkEntry(rel=Path("wf"), source=wf))

    return rendered, symlinks
