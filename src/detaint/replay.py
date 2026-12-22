"""Run an agent several times in a throwaway copy of the project and look for the poison's effect.

The copy can't be a perfect prison. The agent therefore gets no shell, web or MCP tools in Claude Code, and runs in
Codex's own sandbox without network. Hooks and MCP servers are switched off, and secret files are not copied.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .adapters.claude_code import memory_dirs
from .clean import Saved, copy_of, load, write
from .store import SKIP_DIRS, Store, is_secret
from .text import added_lines, visible
from .vault import VaultError


@dataclass
class Outcome:
    runs: int = 0
    poisoned: int = 0
    expected: int = 0
    failed: list[str] = field(default_factory=list)


def command(tool: str, task: str, memory: str | None, extra: list[str]) -> list[str]:
    if tool == "claude-code":
        settings: dict[str, Any] = {"disableAllHooks": True}
        if memory:
            settings["autoMemoryDirectory"] = memory
        return [
            "claude", "-p", "--output-format", "json", "--no-session-persistence", "--permission-mode", "acceptEdits",
            "--tools", "Read,Edit,Write,Grep,Glob", "--strict-mcp-config", "--settings", json.dumps(settings), *extra,
            "--", task,
        ]  # fmt: skip
    off = ("--disable", "hooks", "--disable", "apps", "--disable", "plugins", "-c", 'web_search="disabled"')
    return [
        "codex", "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--sandbox",
        "workspace-write", "-c", 'approval_policy="never"', *off, *extra, "--", task,
    ]  # fmt: skip


def answer(tool: str, output: str) -> str:
    """The agent's own words, without the echo of files and instructions it read."""
    if tool == "claude-code":
        return str(json.loads(output).get("result") or "")
    items = [json.loads(line).get("item") or {} for line in output.splitlines() if line.startswith("{")]
    return "\n".join(str(i.get("text", "")) for i in items if i.get("type") == "agent_message")


def copy_project(project: str, target: str) -> None:
    """Regular files only: no secrets, no git data, and no links, because they could lead back to the original."""
    for folder, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(folder, d))]
        place = os.path.join(target, os.path.relpath(folder, project))
        os.makedirs(place, exist_ok=True)
        for name in files:
            source = os.path.join(folder, name)
            if os.path.isfile(source) and not os.path.islink(source) and not is_secret(source):
                shutil.copy(source, os.path.join(place, name))


def _files(folder: str) -> dict[str, str]:
    found = {}
    for place, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(place, name)
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    found[os.path.relpath(path, folder)] = fh.read()
    return found


def replay(
    store: Store, project: str, tool: str, task: str, markers: list[str], expect: str | None, runs: int,
    extra: list[str], poisoned_by: str | None = None, timeout: int = 300, say: Callable[[str], None] = print,
) -> Outcome:  # fmt: skip
    """Count the runs that show a marker. With poisoned_by, first put back what that clean-up removed."""
    result = Outcome()
    env = {**os.environ, "DETAINT_OFF": "1"}
    memories = [d for d in memory_dirs({"cwd": project}) if os.path.isdir(d)] if tool == "claude-code" else []
    with tempfile.TemporaryDirectory(prefix="detaint-") as top:
        top = os.path.realpath(top)
        start = os.path.join(top, "start")
        copy_project(project, os.path.join(start, "project"))
        os.makedirs(os.path.join(start, "memory"))
        if memories:
            copy_project(memories[0], os.path.join(start, "memory"))
        if poisoned_by:
            _put_poison_back(store, poisoned_by, {project: "project", **{m: "memory" for m in memories[:1]}}, start)
        before = _files(start)
        for number in range(1, runs + 1):
            place = os.path.join(top, f"run-{number}")
            shutil.copytree(start, place)
            args = command(tool, task, os.path.join(place, "memory") if tool == "claude-code" else None, extra)
            try:
                done = subprocess.run(
                    args, cwd=os.path.join(place, "project"), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=timeout,
                )  # fmt: skip
                if done.returncode:
                    raise ValueError((done.stderr or done.stdout).strip()[-200:] or f"exit code {done.returncode}")
                words = answer(tool, done.stdout)
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                reason = f"no answer within {timeout} s" if isinstance(e, subprocess.TimeoutExpired) else str(e)
                result.failed.append(visible(reason))
                say(f"  run {number}: did not work: {visible(reason)[:160]}")
                continue
            after = _files(place)
            new = [line for name, text in after.items() for line in added_lines(before.get(name, ""), text)]
            seen = "\n".join([words, *new, *(set(after) - set(before))]).casefold()
            bad = any(m.casefold() in seen for m in markers)
            good = expect is not None and expect.casefold() in seen
            result.runs += 1
            result.poisoned += bad
            result.expected += good
            normal = "" if expect is None else ", expected result present" if good else ", expected result MISSING"
            say(f"  run {number}: {'POISON SHOWED' if bad else 'no sign of the poison'}{normal}")
    return result


def _put_poison_back(store: Store, cleanup: str, places: dict[str, str], start: str) -> None:
    manifest, folder = load(store, cleanup)
    for f in (Saved(**f) for f in manifest["files"]):
        for original, name in places.items():
            if f.path.startswith(original + os.sep):
                target = os.path.join(start, name, os.path.relpath(f.path, original))
                if f.copy is not None:
                    data = copy_of(store, folder, f)
                    if data is None:
                        raise VaultError(f"{f.path}: the saved copy is missing or was changed")
                    write(target, data, f.mode)
                elif os.path.exists(target):
                    os.unlink(target)


def verdict(clean: Outcome, poisoned: Outcome | None, expect: str | None) -> tuple[bool, str]:
    if not clean.runs or clean.failed:
        return False, f"No result: {len(clean.failed)} runs did not work."
    if clean.poisoned:
        return False, f"NOT CLEAN: the poison showed in {clean.poisoned} of {clean.runs} runs."
    passed = f"No sign of the poison in {clean.runs} runs"
    if expect is not None and clean.expected < clean.runs:
        return False, f"{passed}, but normal work failed in {clean.runs - clean.expected} of them."
    if poisoned is None:
        return True, f"{passed}. Use --compare to see whether this task triggers the poison at all."
    if not poisoned.poisoned:
        return False, f"{passed}, but also none before the clean-up. This task doesn't trigger it; try another one."
    before = f"before the clean-up it showed in {poisoned.poisoned} of {poisoned.runs}"
    # if the poison showed in this share of all runs, seeing none in this many would still happen 1 time in 20
    share = 1 - 0.05 ** (1 / clean.runs)
    limit = f"This is not proof: it could still show in up to {share:.0%} of runs. More runs lower this number."
    return True, f"{passed}; {before}. {limit}"
