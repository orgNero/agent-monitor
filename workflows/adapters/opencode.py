"""OpenCode harness adapter for canonical workflow specs."""

from __future__ import annotations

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

NAME = "opencode"
DEFAULT_TARGET = "~/.config/opencode"
SKILL_REL = Path("skills") / "feature-brief"


def _permission_block(action: str, resource: str, effect: str) -> list[str]:
    return [
        f"  - action: {action}",
        f'    resource: "{resource}"' if resource == "*" else f"    resource: {resource}",
        f"    effect: {effect}",
    ]


def _render_permissions(meta: dict[str, str]) -> list[str]:
    cap = meta["capabilities"]
    can_ask = meta["can_ask_user"] == "true"
    lines = ["permissions:"]
    if cap == "orchestrator":
        lines.extend(_permission_block("subagent", "*", "deny"))
        subs = [s.strip() for s in meta.get("allowed_subagents", "").split(",") if s.strip()]
        for sub in subs:
            lines.extend(_permission_block("subagent", sub, "allow"))
        lines.extend(_permission_block("question", "*", "allow" if can_ask else "deny"))
    elif cap == "write":
        lines.extend(_permission_block("question", "*", "allow" if can_ask else "deny"))
        lines.extend(_permission_block("subagent", "*", "deny"))
        lines.extend(_permission_block("edit", "*", "allow"))
        lines.extend(_permission_block("shell", "*", "allow"))
    elif cap == "read-only":
        lines.extend(_permission_block("edit", "*", "deny"))
        lines.extend(_permission_block("subagent", "*", "deny"))
        if not can_ask:
            lines.extend(_permission_block("question", "*", "deny"))
    return lines


def runtime_primitives(_target: Path) -> RuntimePrimitives:
    """Return OpenCode-native bindings for workflow runtime primitives."""
    return RuntimePrimitives(
        board_open_short=(
            "print the board URL once in chat immediately, open it once with "
            "`browser.tabs.open({url})` when available"
        ),
        board_open_lifecycle=(
            "Immediately print that URL once in chat as soon as the board is created, "
            "and also open it once with `browser.tabs.open({url})` when available. "
            "Never re-open it, never reload it, never call `browser.tabs.open({path})` "
            "for status."
        ),
        ask_multi="one `question` call (`multiple: true`)",
        ask_single="one `question` call (`multiple: false`)",
        ask_forks="one `question` call",
        child_qa_continuation="resume each paused child with `sessionID` and its answer",
        worktree_scoping="the shell `workdir` parameter or `git -C <worktree>`",
        load_feature_brief_skill="Load the `feature-brief` skill",
        skill_dir_binding=(
            "`$SKILL_DIR` = the `Base directory for this skill:` path reported when "
            "`feature-brief` loads"
        ),
    )


def render(
    workflows_dir: Path,
    target: Path,
    tier_models: dict[str, str],
) -> tuple[list[RenderedFile], list[SymlinkEntry]]:
    """Render OpenCode commands, agents, and symlinks from canonical specs."""
    tokens = {
        "WF_CMD": f"python3 {display_target(target)}/wf",
        "ARGUMENTS": "$ARGUMENTS",
        **runtime_primitives(target).to_tokens(),
    }
    rendered: list[RenderedFile] = []

    for src in sorted((workflows_dir / "canonical" / "commands").glob("*.md")):
        meta, body = parse_command(src)
        fm = [
            f"description: {meta['description']}",
            f"agent: {meta['entrypoint_role']}",
        ]
        stamp = generated_stamp(NAME, f"workflows/canonical/commands/{src.name}")
        content = format_markdown(fm, stamp, render_body(body, tokens))
        rendered.append(
            RenderedFile(rel=Path("commands") / src.name, content=content, source=src)
        )

    for src in sorted((workflows_dir / "canonical" / "roles").glob("*.md")):
        meta, body = parse_role(src)
        fm = [
            f"description: {meta['description']}",
            f"mode: {meta['role']}",
        ]
        model = tier_models.get(meta["tier"])
        if model:
            fm.append(f"model: {model}")
        if "max_steps" in meta:
            fm.append(f"steps: {meta['max_steps']}")
        fm.extend(_render_permissions(meta))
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
