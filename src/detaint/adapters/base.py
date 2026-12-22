"""What Claude Code and Codex hooks have in common."""

from __future__ import annotations

import json
import re

from ..events import INFERRED, Event, Read

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from typing import Any

KINDS = {
    "SessionStart": "start", "UserPromptSubmit": "prompt", "InstructionsLoaded": "load", "PreToolUse": "before",
    "PostToolUse": "after", "PostToolUseFailure": "after", "SubagentStart": "sub_start", "SubagentStop": "sub_stop",
    "PostCompact": "compact", "Stop": "stop", "SessionEnd": "end",
}  # fmt: skip
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\1")
REACHES_OUT = re.compile(
    r"\b(git\s+push|curl|wget|ssh|scp|rsync|nc|gh|glab|aws|az|gcloud|kubectl|terraform|docker\s+push|npm\s+publish|"
    r"twine|mail|sendmail)\b"
)


def text_of(value: Any) -> str:
    """All strings in a tool result, whatever its shape."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return "\n".join(t for t in map(text_of, value) if t)
    return ""


def without_texts(command: str) -> str:
    """Leave out text that a command writes into files (cat > file << EOF), because commands are stored unencrypted."""
    lines: list[str] = []
    ends: list[str] = []
    for line in command.split("\n"):
        if not ends:
            lines.append(line)
            ends = [tag for _, tag in HEREDOC.findall(line)]
            lines += ["[text not stored]"] * bool(ends)
        elif line.strip() == ends[0]:
            lines.append(ends.pop(0))
    return "\n".join(lines)


class HookAdapter:
    name = ""
    title = ""
    program = ""
    events: tuple[str, ...] = ()
    timeouts: dict[str, int] = {}  # seconds, for events that need another limit than the usual 60
    hooks_off = ""  # finds the setting that switches off all hooks
    after_adding = ""  # what the user still has to do
    blind_spots: tuple[str, ...] = ()
    edit_tools: tuple[str, ...] = ()
    read_only: tuple[str, ...] = ()

    def translate(self, raw: dict[str, Any]) -> Event | None:
        kind = KINDS.get(raw.get("hook_event_name", ""))
        if kind is None:
            return None
        ev = Event(kind, str(raw.get("session_id", "")), raw.get("cwd") or ".", raw.get("agent_id") or "main")
        ev.watch = self.places(raw)
        if kind == "start":
            ev.continues = raw.get("source") in ("fork", "resume")
            ev.reads = [Read(path=p, how=INFERRED) for p in self.loaded_at_start(raw)]
        elif kind == "load":
            ev.reads = [Read(path=raw["file_path"])]
        elif kind == "prompt":
            ev.reads = [Read(item=f"prompt:{ev.session}", text=raw.get("prompt") or "")]
        elif kind == "compact":
            ev.summary = raw.get("compact_summary") or ""
        elif kind in ("before", "after"):
            self._tool_call(ev, raw)
        return ev

    def _tool_call(self, ev: Event, raw: dict[str, Any]) -> None:
        tool, given = raw.get("tool_name", ""), raw.get("tool_input")
        args: dict[str, Any] = given if isinstance(given, dict) else {}
        result = text_of(raw.get("tool_response"))
        ev.call = str(raw.get("tool_use_id", ""))
        ev.writes = tool not in self.read_only
        command = str(args.get("command", ""))
        if tool in self.edit_tools:
            ev.targets = self.edited_files(args)
            ev.label = f"{tool} {', '.join(ev.targets)}"  # not the text: labels are stored unencrypted
            return
        shown = without_texts(command)
        ev.label = f"{tool}: {shown}" if command else f"{tool} {json.dumps(given, ensure_ascii=False)}"
        if tool.startswith("mcp__"):
            ev.external = True
            ev.reads = [Read(item=ev.label.replace("mcp__", "mcp:", 1), text=result)]
        elif command:
            ev.external = bool(REACHES_OUT.search(command))
            ev.reads = [Read(item=f"shell:{shown}", text=result)]
            ev.command, ev.result = command, result
        else:
            ev.reads = self.other_reads(tool, args, result) or [Read(item=f"tool:{ev.label}", text=result)]
        if ev.kind == "before":  # nothing has entered the agent's view yet
            ev.reads, ev.command = [], None

    # what differs per tool

    def settings(self) -> str:
        """The user's own file with hooks."""
        raise NotImplementedError

    def main_settings(self) -> str:
        return self.settings()

    def places(self, raw: dict[str, Any]) -> list[str]:
        """Files and folders to watch besides the project."""
        raise NotImplementedError

    def loaded_at_start(self, raw: dict[str, Any]) -> list[str]:
        """Files the tool puts into every new session without reporting it."""
        raise NotImplementedError

    def edited_files(self, args: dict[str, Any]) -> list[str]:
        raise NotImplementedError

    def other_reads(self, tool: str, args: dict[str, Any], result: str) -> list[Read]:
        return []
