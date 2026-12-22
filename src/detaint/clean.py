"""Clean up after a person approved each change, and undo it if needed.

The order protects the user's work: read the current state, decide, save a copy of everything that will change,
check that nothing moved in the meantime, and only then write.
"""

from __future__ import annotations

import json
import os
import stat
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .events import RECORDED
from .recorder import look
from .store import Store, words
from .text import added_lines, diff, take_out, visible
from .trace import CLEAN_UP, Item, Report, trace
from .vault import VaultError, expand

Ask = Callable[[str], str]
Say = Callable[[str], None]


@dataclass
class Option:
    text: str | None  # the file's new content, None to delete it
    title: str


@dataclass
class Decision:
    item: Item
    path: str
    version: str | None  # the version the person looked at
    option: Option | None  # None: keep the file


@dataclass
class Saved:
    """One file in a clean-up, with what is needed to undo it."""

    path: str
    project: str
    before: str | None  # version before the clean-up
    after: str | None  # version after it
    mode: int | None
    copy: int | None  # place in the sealed copies, None if there was no file


@dataclass
class Result:
    id: str = ""
    changed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def current_report(store: Store, sources: list[str]) -> Report:
    """Trace again after looking at the files as they are now."""
    projects = {i.project for i in trace(store, sources).items if i.project}
    for project in sorted(projects):
        if os.path.isdir(project):
            look(store, project)
    return trace(store, sources)


def read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def options(store: Store, item: Item, current: str | None) -> list[Option]:
    """Possible new states, most thorough first."""
    affected = [c for c in item.changes if c.status in ("affected", "built on affected")]
    if not affected:
        return []
    found: list[Option] = []

    def offer(text: str | None, title: str) -> None:
        if text != current and all(text != o.text for o in found):
            found.append(Option(text, title))

    old = store.content(item.restore) if item.restore else None
    if item.restore is None:
        offer(None, "delete the file (it didn't exist before)")
    elif old is not None:
        offer(old, "restore the version from before")
    if current is None:
        return found

    # keep what was edited later, and take out only the affected changes
    text: str | None = current
    for c in reversed([c for c in affected if c.status == "affected"]):
        after, before = store.content(c.version), store.content(c.before)
        text = take_out(text, after, before) if text is not None and after is not None and before is not None else None
    if text and text.strip():
        offer(text, "take out the affected changes, keep later edits")

    # keep the rest of the affected change, and take out only lines that share words with the source
    suspicious = set()
    for c in affected:
        for line in added_lines(store.content(c.before) or "", store.content(c.version) or ""):
            if words(line) & set(item.shared):
                suspicious.add(line)
    lines = current.splitlines(keepends=True)
    rest = [x for x in lines if x.rstrip("\r\n") not in suspicious]
    if suspicious and any(x.strip() for x in rest):
        count = f"{len(lines) - len(rest)} line" + "s" * (len(lines) - len(rest) != 1)
        offer("".join(rest), f"remove only the {count} sharing words with the source; check the rest yourself")
    return found


def decide(store: Store, report: Report, ask: Ask, say: Say, name: Callable[[Item], str]) -> list[Decision] | None:
    """Go through the items with a person. None means: stop, change nothing."""
    first = [i for i in report.by_action(*CLEAN_UP, "ask") if i.item.startswith("file:")]
    review = [i for i in report.by_action("review") if i.item.startswith("file:")]
    decisions: list[Decision] = []
    for batch in (first, review):
        if batch is review and review:
            question = f"\n{len(review)} more items were kept for review. Go through them now? [y/n] "
            if _choice(ask, question, ("y", "n")) == "n":
                break
        for number, item in enumerate(batch, 1):
            path = item.item[len("file:") :]
            data = read(path)
            version = store.version(data) if data is not None else None
            current = data.decode("utf-8", errors="surrogateescape") if data is not None else None
            say(f"\n[{number}/{len(batch)}] {name(item)}\n  why: {visible(item.reason)}")
            choices = options(store, item, current)
            if data is not None and b"\0" in data[:8000]:
                choices = [o for o in choices if o.text is None]
                say("  This is not a text file, so it can only be deleted or kept.")
            if not choices:
                say("  No earlier version is available. Check this file by hand.")
            for n, o in enumerate(choices, 1):
                say(f"  [{n}] {o.title}")
                say(_indent(diff(current or "", o.text or "")))
            say("  [k] keep it as it is\n  [q] stop, change nothing")
            answer = _choice(ask, "  > ", (*map(str, range(1, len(choices) + 1)), "k", "q"))
            if answer == "q":
                return None
            decisions.append(Decision(item, path, version, None if answer == "k" else choices[int(answer) - 1]))
    return decisions


def _choice(ask: Ask, question: str, allowed: tuple[str, ...]) -> str:
    while True:
        answer = ask(question).strip().lower()
        if answer in allowed:
            return answer


def _indent(text: str) -> str:
    return "\n".join("      " + line for line in text.splitlines())


def apply(store: Store, sources: list[str], decisions: list[Decision]) -> Result:
    """Save copies, then change the files. A file that moved since the decision is left alone."""
    result = Result(id=time.strftime("%Y%m%d-%H%M%S"))
    folder = os.path.join(store.home, "cleanups", result.id)
    while os.path.exists(folder):
        result.id += "x"
        folder = os.path.join(store.home, "cleanups", result.id)
    with store.locked():
        saved: list[Saved] = []
        copies: list[bytes] = []
        todo: list[tuple[Saved, bytes | None]] = []
        kept = []
        for d in decisions:
            data = read(d.path)
            if (store.version(data) if data is not None else None) != d.version:
                result.failed.append(f"{d.path}: changed while you were deciding")
            elif d.option is None:
                # the version as the log knows it: large files are tracked by size and time, not by content
                kept.append({"item": d.item.item, "version": d.item.changes[-1].version})
                result.kept.append(d.path)
            elif problem := _unsafe(d.path):
                result.failed.append(f"{d.path}: {problem}")
            else:
                new = None if d.option.text is None else d.option.text.encode("utf-8", errors="surrogateescape")
                after = store.version(new) if new is not None else None
                mode = stat.S_IMODE(os.lstat(d.path).st_mode) if data is not None else d.item.mode
                copy = len(copies) if data is not None else None
                if data is not None:
                    copies.append(data)
                saved.append(Saved(d.path, d.item.project, d.version, after, mode, copy))
                todo.append((saved[-1], new))
        if saved:
            os.makedirs(folder, mode=0o700)
            store.vault.seal(copies, os.path.join(folder, "copies"))
            if [expand(c) for c in store.vault.open(os.path.join(folder, "copies"))] != copies:
                raise VaultError("the saved copies can't be read back, so nothing was changed")
            manifest = {"id": result.id, "time": time.time(), "sources": sources, "files": [asdict(s) for s in saved]}
            _write_private(os.path.join(folder, "manifest.json"), json.dumps(manifest, indent=2).encode())
        done = []
        for s, new in todo:
            try:
                write(s.path, new, s.mode)
                done.append(s)
                result.changed.append(s.path)
            except OSError as e:
                result.failed.append(f"{s.path}: {e.strerror}")
        _log(store, "clean", result.id, done, kept)
    return result


def cleanups(store: Store) -> list[str]:
    folder = os.path.join(store.home, "cleanups")
    found = os.listdir(folder) if os.path.isdir(folder) else []
    return sorted(i for i in found if os.path.exists(os.path.join(folder, i, "manifest.json")))


def load(store: Store, cleanup: str) -> tuple[dict[str, Any], str]:
    if cleanup not in cleanups(store):
        raise KeyError(cleanup)
    folder = os.path.join(store.home, "cleanups", cleanup)
    with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as fh:
        return json.load(fh), folder


def copy_of(store: Store, folder: str, saved: Saved) -> bytes | None:
    """The file as it was before the clean-up, or None if the copy is missing or was changed."""
    try:
        data = expand(store.vault.open(os.path.join(folder, "copies"))[saved.copy or 0])
    except (OSError, IndexError):
        return None
    return data if store.version(data) == saved.before else None


def undo(store: Store, cleanup: str) -> Result:
    """Put back what a clean-up changed. Files that were edited since are left alone."""
    manifest, folder = load(store, cleanup)
    result = Result(id=cleanup)
    with store.locked():
        done = []
        for s in (Saved(**f) for f in manifest["files"]):
            data = read(s.path)
            now = store.version(data) if data is not None else None
            old = copy_of(store, folder, s) if s.copy is not None else None
            if now == s.before:
                continue
            if now != s.after:
                result.failed.append(f"{s.path}: edited after the clean-up, so it was left alone")
            elif problem := _unsafe(s.path):
                result.failed.append(f"{s.path}: {problem}")
            elif s.copy is not None and old is None:
                result.failed.append(f"{s.path}: the saved copy is missing or was changed")
            else:
                try:
                    write(s.path, old, s.mode)
                    done.append(Saved(s.path, s.project, s.after, s.before, s.mode, None))
                    result.changed.append(s.path)
                except OSError as e:
                    result.failed.append(f"{s.path}: {e.strerror}")
        _log(store, "undo", cleanup, done, [])
    return result


def _unsafe(path: str) -> str | None:
    """Never write through a link: it could point anywhere by now."""
    folder = os.path.dirname(path)
    if os.path.islink(path) or os.path.realpath(folder) != folder:
        return "it is reached through a link now, so it was left alone"
    if os.path.lexists(path) and not os.path.isfile(path):
        return "it is not a regular file"
    return None


def write(path: str, data: bytes | None, mode: int | None) -> None:
    """Replace the file in one step, so that a crash never leaves half a file."""
    if data is None:
        os.unlink(path)
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.detaint-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644 if mode is None else mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _write_private(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _log(store: Store, kind: str, cleanup: str, done: list[Saved], kept: list[dict[str, Any]]) -> None:
    """Add our own changes to the log, so that the next trace knows them."""
    ours = {s.path for s in done}
    for project in sorted({s.project for s in done}):
        look(store, project, ignore=ours)
    if done or kept:
        writes: list[dict[str, Any]] = [
            {"item": "file:" + s.path, "version": s.after, "before": s.before, "how": RECORDED, "by": []} for s in done
        ]
        project = done[0].project if done else ""
        store.add_step(project, "detaint", f"{kind}-{cleanup}", "main", kind, {"writes": writes, "kept": kept})
