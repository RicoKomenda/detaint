"""Codex. Written against https://learn.chatgpt.com/docs/hooks.md (December 2026)."""

from __future__ import annotations

import os
import re

from ..recorder import project_root
from .base import HookAdapter

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from typing import Any

INSTRUCTIONS = ("AGENTS.override.md", "AGENTS.md")


def codex_home() -> str:
    return os.path.realpath(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


class Codex(HookAdapter):
    name = "codex"
    title = "Codex"
    program = "codex"
    folder_variable = "CODEX_HOME"
    timeouts = {"SessionEnd": 3}  # the most that Codex allows
    hooks_off = r"^\[features\][^\[]*?^\s*((?:codex_)?hooks\s*=\s*false)"
    project_settings = (".codex/config.toml",)
    after_adding = "One more step: start Codex, type /hooks and approve them. Codex doesn't run new hooks before that."
    events = (
        "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "SubagentStart", "SubagentStop", "PostCompact",
        "Stop", "SessionEnd",
    )  # fmt: skip
    edit_tools = ("apply_patch",)
    blind_spots = (
        "Built-in web search: it reaches no hook.",
        "Text of compaction summaries: the hook only reports that one was made.",
        "Files that a shell command opens without naming or printing them.",
        "Instruction files with a custom name (project_doc_fallback_filenames).",
        "Automatic memories: not tested.",
        "Changes inside .git (except hooks and config), node_modules and Python environments.",
    )

    def settings(self) -> str:
        return os.path.join(codex_home(), "hooks.json")

    def main_settings(self) -> str:
        return os.path.join(codex_home(), "config.toml")

    def places(self, raw: dict[str, Any]) -> list[str]:
        names = (*INSTRUCTIONS, "config.toml", "hooks.json", "skills", "prompts", "rules")
        return [os.path.join(codex_home(), n) for n in names]

    def loaded_at_start(self, raw: dict[str, Any]) -> list[str]:
        """No event reports these, so assume every instruction file from the repository root down to the folder."""
        cwd = os.path.realpath(raw.get("cwd") or ".")
        folder = root = project_root(cwd)
        folders = [codex_home(), root]
        for part in os.path.relpath(cwd, root).split(os.sep):
            if part not in (".", ""):
                folder = os.path.join(folder, part)
                folders.append(folder)
        return [os.path.join(f, n) for f in folders for n in INSTRUCTIONS]

    def edited_files(self, args: dict[str, Any]) -> list[str]:
        patch = str(args.get("command", ""))
        return [m.strip() for m in re.findall(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", patch, re.M)]
