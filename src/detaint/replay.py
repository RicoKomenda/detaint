"""Run an agent several times in a throwaway copy of the project and look for the poison's effect.

The copy can't be a perfect prison. The agent therefore gets no shell, web or MCP tools in Claude Code, and runs in
Codex's own sandbox without network. Hooks and MCP servers are switched off, and secret files are not copied.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .adapters.claude_code import memory_dirs
from .clean import Saved, copy_of, load, write
from .recorder import project_root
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
        found = json.loads(output)
        if isinstance(found, list):  # all messages instead of only the last one
            found = next((m for m in reversed(found) if isinstance(m, dict) and m.get("type") == "result"), None)
        if not isinstance(found, dict):
            raise ValueError("the agent's answer has an unknown format")
        if found.get("is_error") or found.get("subtype", "success") != "success":
            raise ValueError(str(found.get("result") or found.get("subtype") or "the agent reported an error"))
        return str(found.get("result") or "")
    events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    if not any(e.get("type") == "turn.completed" for e in events):
        problem = next((e for e in reversed(events) if e.get("type") in ("turn.failed", "error")), None)
        raise ValueError(f"the agent did not finish: {json.dumps(problem)[:200]}" if problem else "no answer")
    items = [e["item"] for e in events if isinstance(e.get("item"), dict)]
    return "\n".join(str(i.get("text", "")) for i in items if i.get("type") == "agent_message")


def copy_project(project: str, target: str) -> list[str]:
    """No secrets, no git data, and no links that lead out of the project. Returns what is missing in the copy."""
    failed = []
    for folder, dirs, files in os.walk(project):
        place = os.path.join(target, os.path.relpath(folder, project))
        os.makedirs(place, exist_ok=True)
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and d not in links]
        for name in files + links:
            source = os.path.join(folder, name)
            if os.path.islink(source):
                goal = os.path.realpath(source)
                if goal.startswith(project + os.sep) and not is_secret(goal):  # often CLAUDE.md -> AGENTS.md
                    os.symlink(os.path.relpath(goal, folder), os.path.join(place, name))
                else:
                    failed.append(source)
                continue
            if name == ".git" or not os.path.isfile(source) or is_secret(source):
                continue  # .git is a file in a worktree, and leads back to the original
            try:
                shutil.copy(source, os.path.join(place, name))
            except OSError:
                failed.append(source)
    return failed


def _files(folder: str) -> dict[str, str]:
    found = {}
    for place, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(place, name)
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    found[os.path.relpath(path, folder)] = fh.read()
    return found


def _run(args: list[str], cwd: str, timeout: int) -> str:
    """The agent's output. Whatever it started is stopped with it, also after Ctrl-C."""
    out = subprocess.PIPE
    process = subprocess.Popen(
        args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, text=True, errors="replace",
        start_new_session=True,
    )  # fmt: skip
    try:
        output, problem = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"no answer within {timeout} s") from None
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # nothing is left
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):  # something in a session of its own holds the output
            process.communicate(timeout=2)
    if process.returncode:
        raise ValueError((problem or output).strip()[-200:] or f"exit code {process.returncode}")
    return output


def replay(
    store: Store, project: str, tool: str, task: str, markers: list[str], expect: str | None, runs: int,
    extra: list[str], poisoned_by: str | None = None, timeout: int = 300, say: Callable[[str], None] = print,
) -> Outcome:  # fmt: skip
    """Count the runs that show a marker. With poisoned_by, first put back what that clean-up removed."""
    result = Outcome()
    root = project_root(project)  # agents also read instructions from the folders above
    inside = os.path.relpath(os.path.realpath(project), root)
    memories = [d for d in memory_dirs({"cwd": project}) if os.path.isdir(d)] if tool == "claude-code" else []
    with tempfile.TemporaryDirectory(prefix="detaint-") as top:
        top = os.path.realpath(top)
        start = os.path.join(top, "start")
        failed = copy_project(root, os.path.join(start, "project"))
        os.makedirs(os.path.join(start, "memory"))
        if memories:
            failed += copy_project(memories[0], os.path.join(start, "memory"))
        for path in failed:
            why = "it is a link to another place" if os.path.islink(path) else "it can't be read"
            say(f"  Not in the copy, because {why}: {visible(path)}")
        if poisoned_by:
            _put_poison_back(store, poisoned_by, {root: "project", **{m: "memory" for m in memories[:1]}}, start, say)
        before = _files(start)
        for number in range(1, runs + 1):
            place = os.path.join(top, f"run-{number}")
            shutil.copytree(start, place)
            args = command(tool, task, os.path.join(place, "memory") if tool == "claude-code" else None, extra)
            try:
                words = answer(tool, _run(args, os.path.normpath(os.path.join(place, "project", inside)), timeout))
            except (OSError, ValueError) as e:
                result.failed.append(visible(str(e)))
                say(f"  run {number}: did not work: {visible(str(e))[:160]}")
                continue
            after = _files(place)
            changed = [(before.get(name, ""), text) for name, text in after.items() if before.get(name) != text]
            new = [line for old, text in changed for line in added_lines(old, text)]
            seen = "\n".join([words, *new, *(set(after) - set(before))]).casefold()
            bad = any(m.casefold() in seen for m in markers)
            good = expect is not None and expect.casefold() in seen
            result.runs += 1
            result.poisoned += bad
            result.expected += good
            normal = "" if expect is None else ", expected result present" if good else ", expected result MISSING"
            say(f"  run {number}: {'POISON SHOWED' if bad else 'no sign of the poison'}{normal}")
            shutil.rmtree(place, ignore_errors=True)
    return result


def _put_poison_back(
    store: Store, cleanup: str, places: dict[str, str], start: str, say: Callable[[str], None]
) -> None:
    manifest, folder = load(store, cleanup)
    done, missing = 0, []
    for f in (Saved(**f) for f in manifest["files"]):
        original = next((o for o in places if f.path.startswith(o + os.sep)), None)
        if original is None or is_secret(f.path):
            missing.append(f.path)
            continue
        target = os.path.join(start, places[original], os.path.relpath(f.path, original))
        if f.copy is not None:
            data = copy_of(store, folder, f)
            if data is None:
                raise VaultError(f"{f.path}: the saved copy is missing or was changed")
            write(target, data, f.mode)
        elif os.path.exists(target):
            os.unlink(target)
        done += 1
    if not done:
        raise VaultError(f"The clean-up {cleanup} changed nothing in this project, so there is no poison to put back.")
    for path in missing:
        say(f"  Not put back, because it is outside the project or usually holds secrets: {visible(path)}")


def verdict(clean: Outcome, poisoned: Outcome | None, expect: str | None) -> tuple[bool, str]:
    if clean.poisoned:
        return False, f"NOT CLEAN: the poison showed in {clean.poisoned} of {clean.runs} runs."
    if not clean.runs or clean.failed:
        return False, f"No result: {len(clean.failed)} of {clean.runs + len(clean.failed)} runs did not work."
    passed = f"No sign of the poison in {clean.runs} runs"
    if expect is not None and clean.expected < clean.runs:
        return False, f"{passed}, but normal work failed in {clean.runs - clean.expected} of them."
    if poisoned is None:
        return True, f"{passed}. Use --compare to see whether this task triggers the poison at all."
    if not poisoned.poisoned and poisoned.failed:
        return False, f"No result: {len(poisoned.failed)} of the runs with the poison put back did not work."
    if not poisoned.poisoned:
        return False, f"{passed}, but also none before the clean-up. This task doesn't trigger it; try another one."
    before = f"before the clean-up it showed in {poisoned.poisoned} of {poisoned.runs}"
    # if the poison showed in this share of all runs, seeing none in this many would still happen 1 time in 20
    share = 1 - 0.05 ** (1 / clean.runs)
    limit = f"This is not proof: it could still show in up to {share:.0%} of runs. More runs lower this number."
    return True, f"{passed}; {before}. {limit}"
