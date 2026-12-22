"""Turn one event into one step: what entered the agent's view, and what was written."""

from __future__ import annotations

import os
import re
import time

from .events import INFERRED, RECORDED, UNKNOWN, Event
from .store import MAX_SAVED

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from .store import Change, Store

STALE_CALL = 24 * 3600  # seconds after which an unanswered tool call is no longer a possible writer
MAX_LABEL = 500
# watched in a folder that is too broad to be watched as a whole
CORE_FILES = (
    "AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json", ".claude/settings.json",
    ".claude/settings.local.json", ".claude/rules", ".claude/skills", ".claude/agents", ".claude/commands",
    ".codex/config.toml", ".codex/hooks.json", ".codex/skills", ".codex/rules",
)  # fmt: skip


def project_root(cwd: str) -> str:
    """The closest parent with a .git entry, or the folder itself."""
    start = path = os.path.realpath(cwd or ".")
    while not os.path.exists(os.path.join(path, ".git")):
        parent = os.path.dirname(path)
        if parent == path:
            return start
        path = parent
    return path


def record(store: Store, tool: str, ev: Event) -> None:
    with store.locked():
        _record(store, tool, ev)


def look(store: Store, project: str, ignore: Iterable[str] = ()) -> None:
    """Record changes that no hook has reported yet, for example edits made after the last session."""
    if not store.db.in_transaction:
        with store.locked():
            return look(store, project, ignore)
    _, changes = store.scan(project)
    calls = _open_calls(store, project)
    writes = [_attribute(c, calls) for c in changes if c[0] not in ignore]
    if writes:
        store.add_step(project, "detaint", "look", "main", "look", {"reads": [], "writes": writes})


def _record(store: Store, tool: str, ev: Event) -> None:
    project = project_root(ev.cwd)
    targets = [os.path.realpath(os.path.join(ev.cwd, t)) for t in ev.targets]
    places = [os.path.join(project, p) for p in CORE_FILES] if store.too_broad(project) else [project]
    places += [os.path.join(project, ".git", "hooks"), os.path.join(project, ".git", "config")]
    places += [os.path.realpath(p) for p in ev.watch]
    # An edit outside the watched places: watch that file from now on. "before" events save its old version.
    places += [t for t in targets if not _covered(t, places + store.roots(project))]
    store.watch(project, places)
    now, changes = store.scan(project)

    call = f"{ev.session}/{ev.call}"
    calls = _open_calls(store, project)
    if ev.kind == "after" and call not in calls:
        calls[call] = {"session": ev.session, "agent": ev.agent, "targets": targets, "writes": ev.writes}
    writes = [_attribute(change, calls) for change in changes]

    reads = []
    for r in ev.reads:
        if not r.path:
            reads.append(
                {"item": r.item[:MAX_LABEL], "version": store.add_input(r.item[:MAX_LABEL], r.text), "how": r.how}
            )
            continue
        path = os.path.realpath(os.path.join(ev.cwd, r.path))
        if path in now:
            reads.append({"item": "file:" + path, "version": now[path], "how": r.how})
        elif r.text:
            reads.append({"item": "file:" + path, "version": store.add_input("file:" + path, r.text), "how": r.how})
    if ev.command is not None:
        named = {r["item"] for r in reads}
        seen = _files_seen(store, ev.command, ev.result, now, {c[0]: c[1] for c in changes}, ev.cwd)
        reads += [r for r in seen if r["item"] not in named]

    if ev.summary is not None:
        version = store.save(ev.summary.encode(errors="replace")) if ev.summary else None
        writes.append({"item": f"summary:{ev.session}", "version": version or "not provided", "before": None,
                       "how": RECORDED, "by": [[ev.session, ev.agent]]})  # fmt: skip

    body: dict[str, Any] = {"reads": reads, "writes": writes}
    if ev.continues:
        body["continues"] = True
    if ev.kind == "after" and ev.external:
        body["external"] = ev.label[:MAX_LABEL]
    if ev.kind == "before":
        store.db.execute(
            "INSERT OR REPLACE INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                call,
                project,
                ev.session,
                ev.agent,
                ev.label[:MAX_LABEL],
                "\n".join(targets),
                int(ev.writes),
                time.time(),
            ),
        )
    elif ev.kind == "after":
        store.db.execute("DELETE FROM calls WHERE id = ?", (call,))
    elif ev.kind in ("start", "stop", "end", "sub_stop"):
        body["no_result"] = _close_calls(store, ev)

    if (
        reads
        or writes
        or ev.kind in ("start", "sub_start", "sub_stop", "end")
        or body.get("external")
        or body.get("no_result")
    ):
        store.add_step(project, tool, ev.session, ev.agent, ev.kind, body)


def _covered(path: str, places: Iterable[str]) -> bool:
    return any(path == p or path.startswith(p + os.sep) for p in places)


def _open_calls(store: Store, project: str) -> dict[str, dict[str, Any]]:
    query = "SELECT id, session, agent, targets, writes FROM calls WHERE project = ? AND time > ?"
    return {
        i: {"session": s, "agent": a, "targets": t.split("\n") if t else [], "writes": bool(w)}
        for i, s, a, t, w in store.db.execute(query, (project, time.time() - STALE_CALL))
    }


def _close_calls(store: Store, ev: Event) -> list[str]:
    """Tool calls that never reported a result, for example because they were blocked."""
    where, args = "session = ?", [ev.session]
    if ev.kind in ("stop", "sub_stop"):  # other agents of this session may still be working
        where, args = "session = ? AND agent = ?", [ev.session, ev.agent]
    labels = [r[0] for r in store.db.execute(f"SELECT label FROM calls WHERE {where} ORDER BY time", args)]
    store.db.execute(f"DELETE FROM calls WHERE {where}", args)
    return labels


def _attribute(change: Change, calls: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Who made this change? A call that names the file, else every call that was running and could write."""
    path, before, after, mode = change
    named = [c for c in calls.values() if path in c["targets"]]
    able = named or [c for c in calls.values() if c["writes"] and not c["targets"]]
    by = sorted({(c["session"], c["agent"]) for c in able})
    how = UNKNOWN if not by else RECORDED if len(by) == 1 else INFERRED
    return {
        "item": "file:" + path,
        "version": after,
        "before": before,
        "how": how,
        "by": [list(b) for b in by],
        "mode": mode,
    }


def _shows(result: str, path: str) -> bool:
    try:
        if os.path.islink(path) or os.path.getsize(path) > MAX_SAVED:
            return False
        with open(path, encoding="utf-8", errors="replace") as fh:
            return any(len(x.strip()) >= 20 and x.strip() in result for x in fh)
    except OSError:
        return False


def _files_seen(
    store: Store, command: str, result: str, now: dict[str, str], replaced: dict[str, str | None], cwd: str
) -> list[dict[str, Any]]:
    """Watched files that a shell command probably read. The hooks don't say, so look for the file's name
    in the command, or for a longer line of the file in the output."""
    names = {os.path.basename(t) for t in re.split(r"[\s'\"=:;|&<>()`]+", command) if t}
    touched = store.touched()
    seen = []
    for path, version in now.items():
        read = replaced.get(path) or version  # the command ran before its own change was seen
        if os.path.basename(path) not in names:
            if not result or path not in touched:
                continue
            # The old version can't be read back here. If this command replaced it, assume that it was read too.
            if not replaced.get(path) and not _shows(result, path):
                continue
        seen.append({"item": "file:" + path, "version": read, "how": INFERRED})
    return seen
