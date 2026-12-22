"""Add the recorder to the settings of a coding tool, and take it out again without touching anything else."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import shutil
import sys
from typing import Any

from .adapters import ADAPTERS
from .clean import write

OURS = re.compile(r"(-m detaint\.hook|[/\\]detaint[/\\]hook\.py'?) (" + "|".join(ADAPTERS) + r")\b")


class SettingsError(Exception):
    pass


@dataclasses.dataclass
class Change:
    path: str
    old: bytes | None  # None: there is no such file yet
    new: bytes
    removes: bool = False


def command(tool: str) -> str:
    """What the tool runs on every event, with full paths, so that nothing in a project can replace it."""
    here = os.path.dirname(os.path.abspath(__file__))
    start = shlex.quote(os.path.join(here, "hook.py"))
    if sys.prefix != sys.base_prefix and os.path.basename(os.path.dirname(here)) == "site-packages":
        start = "-m detaint.hook"  # the path contains the Python version, so it could change with an upgrade
    home = os.path.abspath(os.environ.get("DETAINT_HOME") or os.path.expanduser("~/.detaint"))
    folder = os.path.dirname(ADAPTERS[tool].settings())
    # The recorder itself always ends with 0. If it was moved or removed, Python may end with 2, and agents read that
    # as "block this step". With 1 they show an error and go on.
    return f"{shlex.quote(sys.executable)} -I {start} {tool} {shlex.quote(home)} {shlex.quote(folder)} || exit 1"


def hooks(tool: str) -> dict[str, Any]:
    """Settings that send every event of a tool to the recorder."""
    adapter = ADAPTERS[tool]
    return {
        event: [{"hooks": [{"type": "command", "command": command(tool), "timeout": adapter.timeouts.get(event, 60)}]}]
        for event in adapter.events
    }


def found() -> list[str]:
    """Tools that are used on this computer."""
    return [n for n, a in ADAPTERS.items() if os.path.isdir(os.path.dirname(a.settings())) or shutil.which(a.program)]


def temporary() -> bool:
    """Started with uvx or pipx run: this copy will be deleted at some point."""
    return any(part in (".cache", "Caches") for part in sys.prefix.split(os.sep))


def state(tool: str) -> str:
    """'added', 'missing', 'different' (from another or an older copy of detaint) or 'unreadable'."""
    try:
        settings = _parse(_read(ADAPTERS[tool].settings()))
    except SettingsError:
        return "unreadable"
    return _state(settings, tool)


def switched_off(tool: str, path: str = "") -> str:
    """The setting that keeps all hooks of this tool from running, if it is in this file or the user's own settings."""
    try:
        with open(path or ADAPTERS[tool].main_settings(), encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return ""
    match = re.search(ADAPTERS[tool].hooks_off, text, re.MULTILINE)
    return " ".join(match[1].split()) if match else ""


def plan(tool: str, add: bool) -> Change | None:
    """The new content of the settings file, or None if there is nothing to change."""
    path = os.path.realpath(ADAPTERS[tool].settings())  # a link stays a link, its target is changed
    old = _read(path)
    settings = _parse(old)
    if _state(settings, tool) == ("added" if add else "missing"):
        return None
    wanted = _with(_without(settings), tool) if add else _without(settings)
    text = (old or b"").decode()
    indent = re.search(r'^([ \t]+)"', text, re.MULTILINE)
    new = json.dumps(wanted, indent=indent[1] if indent else 2, ensure_ascii=False)
    return Change(path, old, (new + "\n" * (text.endswith("\n") or not text)).encode(), not add)


def apply(change: Change) -> None:
    if _read(change.path) != change.old:
        raise SettingsError(f"{change.path} was changed in the meantime. Run this again.")
    try:
        mode = os.stat(change.path).st_mode & 0o7777 if change.old is not None else 0o600
        write(change.path, change.new, mode)
    except OSError as e:
        raise SettingsError(f"{change.path} can't be changed: {e.strerror}") from None


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SettingsError(f"{path} can't be read: {e.strerror}") from None


def _parse(data: bytes | None) -> dict[str, Any]:
    """Refuse everything that can't be written back exactly as it was meant."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a name appears twice")
        return dict(pairs)

    try:
        settings = json.loads((data or b"").decode().strip() or "{}", object_pairs_hook=once)
    except ValueError as e:
        raise SettingsError(f"The settings are not valid JSON ({e}).") from None
    groups = settings.get("hooks", {}) if isinstance(settings, dict) else None
    if not isinstance(groups, dict) or not all(isinstance(g, list) for g in groups.values()):
        raise SettingsError("The settings have an unexpected structure.")
    return settings  # type: ignore[no-any-return]


def _ours(hook: Any) -> bool:
    return isinstance(hook, dict) and bool(OURS.search(str(hook.get("command", ""))))


def _state(settings: dict[str, Any], tool: str) -> str:
    ours = {}
    for event, groups in settings.get("hooks", {}).items():
        inner = [g.get("hooks") for g in groups if isinstance(g, dict)]
        if mine := [h for hs in inner if isinstance(hs, list) for h in hs if _ours(h)]:
            ours[event] = mine
    if not ours:
        return "missing"
    return "added" if ours == {event: groups[0]["hooks"] for event, groups in hooks(tool).items()} else "different"


def _without(settings: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for event, groups in settings.get("hooks", {}).items():
        left = []
        for group in groups:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(inner, list) and any(map(_ours, inner)):
                group = {**group, "hooks": [h for h in inner if not _ours(h)]}
                if not group["hooks"]:
                    continue
            left.append(group)
        if left or not groups:
            kept[event] = left
    if kept or not settings.get("hooks"):
        return {**settings, "hooks": kept} if "hooks" in settings else settings
    return {k: v for k, v in settings.items() if k != "hooks"}


def _with(settings: dict[str, Any], tool: str) -> dict[str, Any]:
    new = dict(settings.get("hooks", {}))
    for event, groups in hooks(tool).items():
        new[event] = [*new.get(event, []), *groups]
    return {**settings, "hooks": new}
