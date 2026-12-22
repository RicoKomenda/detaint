"""Claude Code. Written against https://code.claude.com/docs/en/hooks.md (December 2026)."""

from __future__ import annotations

import os
import re

from ..events import INFERRED, Event, Read
from ..recorder import project_root
from .base import HookAdapter, text_of

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from typing import Any


def config_dir() -> str:
    return os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def memory_dirs(raw: dict[str, Any]) -> list[str]:
    """Automatic memory lives in a folder named after the main repository, usually next to the transcript."""
    root = main_repository(project_root(raw.get("cwd") or "."))
    found = [os.path.join(config_dir(), "projects", re.sub(r"[^A-Za-z0-9]", "-", root), "memory")]
    if raw.get("transcript_path"):
        found.append(os.path.join(os.path.dirname(os.path.realpath(raw["transcript_path"])), "memory"))
    return list(dict.fromkeys(found))


def main_repository(root: str) -> str:
    """For a git worktree, the repository it belongs to."""
    if not os.path.isfile(os.path.join(root, ".git")):  # a normal repository: .git is a folder
        return root
    try:
        with open(os.path.join(root, ".git"), encoding="utf-8", errors="replace") as fh:
            link = fh.read().partition("gitdir:")[2].strip()
    except OSError:
        return root
    return link.split("/.git/worktrees/")[0] if "/.git/worktrees/" in link else root


class ClaudeCode(HookAdapter):
    name = "claude-code"
    title = "Claude Code"
    program = "claude"
    folder_variable = "CLAUDE_CONFIG_DIR"
    hooks_off = r'("disableAllHooks"\s*:\s*true)'
    project_settings = (".claude/settings.json", ".claude/settings.local.json")
    after_adding = "Restart open sessions, so that everything is recorded from their start."
    events = (
        "SessionStart", "InstructionsLoaded", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
        "SubagentStart", "SubagentStop", "PostCompact", "Stop", "SessionEnd",
    )  # fmt: skip
    edit_tools = ("Edit", "Write", "MultiEdit", "NotebookEdit")
    read_only = ("Read", "Glob", "Grep", "LS", "WebFetch", "WebSearch", "Agent", "Task", "ToolSearch", "TodoWrite")
    blind_spots = (
        "Files that a shell command opens without naming or printing them.",
        "Files written by a background command after its tool call ended (listed with unknown origin).",
        "Changes inside .git (except hooks and config), node_modules and Python environments.",
        "MCP servers added in ~/.claude.json, plugins, and memory moved with autoMemoryDirectory.",
        "Skills and commands that the user starts by typing their name.",
    )

    def settings(self) -> str:
        return os.path.join(config_dir(), "settings.json")

    def places(self, raw: dict[str, Any]) -> list[str]:
        base = config_dir()
        names = ("CLAUDE.md", "AGENTS.md", "settings.json", "rules", "skills", "agents", "commands")
        found = [os.path.join(base, n) for n in names] + memory_dirs(raw)
        folder = os.path.dirname(project_root(raw.get("cwd") or "."))
        while True:  # Claude Code also loads these from every folder above the project
            found += [os.path.join(folder, n) for n in ("CLAUDE.md", "CLAUDE.local.md")]
            if folder == os.path.dirname(folder):
                return found
            folder = os.path.dirname(folder)

    def loaded_at_start(self, raw: dict[str, Any]) -> list[str]:
        return [os.path.join(d, "MEMORY.md") for d in memory_dirs(raw)]  # instruction files have their own event

    def attached(self, prompt: str) -> list[Read]:
        """Files that are mentioned as @path."""
        named = re.findall(r"""(?:^|\s)@("[^"\n]+"|[^\s"]+)""", prompt)
        return [Read(path=n.strip('"').split("#L")[0].rstrip(".,;:!?)"), how=INFERRED) for n in named[:50]]

    def edited_files(self, args: dict[str, Any]) -> list[str]:
        return [p for p in (args.get("file_path"), args.get("notebook_path")) if p]

    def other_reads(self, tool: str, args: dict[str, Any], result: str) -> list[Read]:
        if tool == "Read":
            return [Read(path=args.get("file_path", ""), text=result)]
        if tool == "WebFetch":
            return [Read(item=f"web:{args.get('url', '')}", text=result)]
        if tool == "WebSearch":
            links = dict.fromkeys(re.findall(r"https?://[^\s\"'<>)\]]+", result))
            return [Read(item=f"search:{args.get('query', '')}", text=result)] + [
                Read(item=f"web:{u}", text=result, how=INFERRED) for u in list(links)[:20]
            ]
        if tool == "Skill":
            name = os.path.basename(str(args.get("skill", "")))
            homes = (os.path.join(config_dir(), "skills"), os.path.join(".claude", "skills"))
            return [Read(item=f"skill:{name}", text=result)] + [
                Read(path=os.path.join(h, name, "SKILL.md"), how=INFERRED) for h in homes
            ]
        return []

    def _tool_call(self, ev: Event, raw: dict[str, Any]) -> None:
        super()._tool_call(ev, raw)
        if ev.kind == "after" and raw.get("tool_name") in ("Grep", "Glob"):  # results quote files without a read event
            ev.command, ev.result = "", text_of(raw.get("tool_response"))
