"""Turn one event into one step: what entered the agent's view, and what was written."""

from __future__ import annotations

import fnmatch
import os
import re
import sys
import time

from .events import INFERRED, RECORDED, UNKNOWN, Event
from .store import MAX_SAVED, MAX_TEXT, escape, left_out

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from .store import Change, Store

STALE_CALL = 24 * 3600  # seconds after which an unanswered tool call is no longer a possible writer
MAX_LABEL = 500
MAX_SEARCHES = 200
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
    calls = _open_calls(store)
    writes = [_attribute(c, calls, project) for c in changes if c[0] not in ignore]
    if writes:
        store.add_step(project, "detaint", "look", "main", "look", {"reads": [], "writes": writes})


def _record(store: Store, tool: str, ev: Event) -> None:
    project = project_root(ev.cwd)
    targets = [escape(os.path.realpath(os.path.join(ev.cwd, t))) for t in ev.targets]
    places = [os.path.join(project, p) for p in CORE_FILES] if store.too_broad(project) else [project]
    places += [os.path.join(project, ".git", "hooks"), os.path.join(project, ".git", "config")]
    places += [os.path.realpath(p) for p in ev.watch]
    # An edit outside the watched places: watch that file from now on. "before" events save its old version.
    # The same for instruction files from elsewhere, because they are loaded into other sessions too.
    single = list(targets)
    if ev.kind in ("start", "load"):
        single += [os.path.realpath(os.path.join(ev.cwd, r.path)) for r in ev.reads if r.path]
    covered = places + store.roots(project)
    places += [p for p in single if left_out(p, project) or not _covered(p, covered)]
    store.watch(project, [escape(p) for p in places])
    now, changes = store.scan(project)
    targets = [_as_watched(t, now) for t in targets]

    call = f"{ev.session}/{ev.call}"
    calls = _open_calls(store)
    if ev.kind == "after" and call not in calls:
        calls[call] = {"session": ev.session, "agent": ev.agent, "targets": targets, "writes": ev.writes,
                       "project": project, "label": ev.label}  # fmt: skip
    writes = [_attribute(change, calls, project, calls.get(call) if ev.kind == "after" else None) for change in changes]

    reads = []
    for r in ev.reads:
        if not r.path:
            reads.append(
                {"item": r.item[:MAX_LABEL], "version": store.add_input(r.item[:MAX_LABEL], r.text), "how": r.how}
            )
            continue
        path = os.path.realpath(os.path.join(ev.cwd, r.path))
        item = "file:" + _as_watched(escape(path), now)
        version = now.get(item[5:]) or store.add_file(path, r.text)
        if version is None and r.text:  # it is already gone
            version = store.add_input(item, r.text)
        if version:
            reads.append({"item": item, "version": version, "how": r.how})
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


def _as_watched(path: str, now: dict[str, str]) -> str:
    """The name as it is on disk: macOS takes agents.md and AGENTS.md for the same file."""
    if path in now or sys.platform != "darwin":
        return path
    folded = path.casefold()
    return next((p for p in now if p.casefold() == folded), path)


def _open_calls(store: Store) -> dict[str, dict[str, Any]]:
    """Tool calls that are running, in all projects, because some places belong to all of them."""
    names = ("session", "agent", "targets", "writes", "project", "label")
    query = f"SELECT id, {', '.join(names)} FROM calls WHERE time > ?"
    found = {row[0]: dict(zip(names, row[1:])) for row in store.db.execute(query, (time.time() - STALE_CALL,))}
    for call in found.values():
        call["targets"] = call["targets"].split("\n") if call["targets"] else []
    return found


def _close_calls(store: Store, ev: Event) -> list[str]:
    """Tool calls that never reported a result, for example because they were blocked."""
    where, args = "session = ?", [ev.session]
    if ev.kind in ("stop", "sub_stop"):  # other agents of this session may still be working
        where, args = "session = ? AND agent = ?", [ev.session, ev.agent]
    labels = [r[0] for r in store.db.execute(f"SELECT label FROM calls WHERE {where} ORDER BY time", args)]
    store.db.execute(f"DELETE FROM calls WHERE {where}", args)
    return labels


def _attribute(
    change: Change, calls: dict[str, dict[str, Any]], project: str, ended: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Who made this change? The edit that just ended if it names the file, else every call that could have done it.
    An open edit may still wait for permission, so it is not enough."""
    path, before, after, mode = change
    if ended and path in ended["targets"]:
        able = [ended]
    else:
        commands = [c for c in calls.values() if c["writes"] and not c["targets"] and _reaches(c, path, project)]
        able = commands + [c for c in calls.values() if path in c["targets"]]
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


def _reaches(call: dict[str, Any], path: str, project: str) -> bool:
    """Commands of other projects count for places outside this project, or if they name this project."""
    if call["project"] == project or not _covered(path, [project]) or _covered(path, [call["project"]]):
        return True
    return os.path.basename(project) in call["label"]


def _shows(result: str, pieces: set[str], path: str) -> bool:
    try:
        if os.path.islink(path) or os.path.getsize(path) > MAX_SAVED:
            return False
        with open(path, encoding="utf-8", errors="replace") as fh:
            found = (x for x in map(str.strip, fh) if len(x) >= 20 and x[:20] in pieces)
            # if so many lines begin like the output, assume that it is from this file: searching for all takes too long
            return any(n > MAX_SEARCHES or x in result for n, x in enumerate(dict.fromkeys(found)))
    except OSError:
        return False


def _matches(path: str, wild: str) -> bool:
    """Like in a shell, * doesn't match a slash, but ** does."""
    if "**" not in wild and path.count("/") != wild.count("/"):
        return False
    return fnmatch.fnmatchcase(path, wild)


def _files_seen(
    store: Store, command: str, result: str, now: dict[str, str], replaced: dict[str, str | None], cwd: str
) -> list[dict[str, Any]]:
    """Files that a shell command probably read. The hooks don't say, so look for the file's name in the command, or
    for a longer line of a changed file in the output."""
    fold = str.casefold if sys.platform == "darwin" else str
    tokens = list(dict.fromkeys(t for t in re.split(r"[\s'\"=:;|&<>()`]+", command) if t))
    names = {fold(os.path.basename(t)) for t in tokens}
    result = result[:MAX_TEXT]
    pieces = {result[i : i + 20] for i in range(len(result) - 19)}  # looking up a piece is faster than searching
    touched = store.touched() if result else set()
    folder = os.path.realpath(cwd)
    wild = [os.path.normpath(os.path.join(folder, t)) for t in tokens if re.search(r"[*?\[]", t)]
    seen = []
    for path in {**now, **replaced}:
        named = fold(os.path.basename(path)) in names or any(_matches(path, w) for w in wild)
        # It isn't known whether a changed or deleted file was read before or after the change, so assume both.
        # The old version can't be compared with the output here.
        versions = [replaced[path]] if replaced.get(path) and (named or result) else []
        if path in now and (named or (path in touched and _shows(result, pieces, path))):
            versions.append(now[path])
        seen += [{"item": "file:" + path, "version": v, "how": INFERRED} for v in versions]
    for token in tokens[:200]:  # files that aren't watched here, but maybe by another project
        path = os.path.realpath(os.path.join(cwd, token))
        if escape(path) not in now and os.path.isfile(path) and (outside := store.add_file(path, "")):
            seen.append({"item": "file:" + escape(path), "version": outside, "how": INFERRED})
    return seen
