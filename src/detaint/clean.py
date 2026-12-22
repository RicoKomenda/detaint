"""Clean up after a person approved each change, and undo it if needed.

The order protects the user's work: read the current state, decide, save a copy of everything that will change,
check that nothing moved in the meantime, and only then write.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .events import RECORDED, UNKNOWN
from .recorder import look
from .store import MAX_SAVED, Store, escape, real_path, words
from .text import added_lines, diff, take_out, visible
from .trace import CLEAN_UP, SOURCE, Item, Report, trace
from .vault import VaultError, expand

Ask = Callable[[str], str]
Say = Callable[[str], None]


@dataclass
class Option:
    data: bytes | None  # the file's new content, None to delete it
    title: str
    mode: int | None = None  # the file's new permissions, None to keep them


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
    mode: int | None  # permissions before the clean-up
    copy: int | None  # place in the sealed copies, None if there was no file


@dataclass
class Result:
    id: str = ""
    changed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def current_report(store: Store, sources: list[str]) -> Report:
    """Trace again after looking at the files as they are now."""
    report = trace(store, sources)
    for project in store.projects() if report.matched else []:
        if os.path.isdir(project):
            look(store, project)
    return trace(store, sources) if report.matched else report


def undecided(report: Report) -> list[Item]:
    items = report.by_action(*CLEAN_UP, "ask", "review", "unknown") + [i for i in report.by_action("keep") if i.shared]
    return [i for i in items if i.item.startswith("file:")]


def read(path: str) -> bytes | None:
    """The file's content, or None if there is no file. Other problems raise an error."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _version(store: Store, path: str) -> tuple[bytes | None, str | None]:
    """Content and version of a file. A link counts as the place that it leads to, and has no content."""
    if os.path.islink(path):
        return None, store.version("link to " + os.readlink(path))
    data = read(path)
    return data, None if data is None else store.version(data)


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="surrogateescape")  # keeps every byte, whatever the encoding is


def _binary(data: bytes | None) -> bool:
    return data is not None and b"\0" in data[:8000]


def options(store: Store, item: Item, current: bytes | None) -> list[Option]:
    """Possible new states, most thorough first."""
    found: list[Option] = []

    def offer(data: bytes | None, title: str, mode: int | None = None) -> None:
        if data != current and all(data != o.data for o in found):
            found.append(Option(data, title, mode))

    old = store.data(item.restore) if item.restore else None
    if item.created:
        offer(None, "delete the file (it didn't exist before)")
    elif old is not None:
        offer(old, "restore the version from before", item.mode)
    elif item.reason == SOURCE:
        offer(None, "delete the file (there is no saved version from before)")
    if current is None or _binary(current):
        return found

    # keep what was edited later, and take out only the affected changes
    statuses = ("affected", "built on affected", "source", "unknown origin")
    affected = [c for c in item.changes if c.status in statuses or item.action == "keep"]
    text: str | None = _text(current)
    for c in reversed([c for c in affected if c.status in ("affected", "source")]):
        after, before = (store.data(v) if v else b"" for v in (c.version, c.before))
        usable = text is not None and after is not None and before is not None
        text = take_out(text, _text(after), _text(before)) if usable else None  # type: ignore[arg-type]
    if text and text.strip():
        offer(text.encode("utf-8", errors="surrogateescape"), "take out the affected changes, keep later edits")

    # keep the rest of the affected change, and take out only lines that share words with the source
    suspicious = set()
    for c in affected:
        for line in added_lines(*(_text((store.data(v) if v else None) or b"") for v in (c.before, c.version))):
            if words(line) & set(item.shared):
                suspicious.add(line)
    lines = _text(current).splitlines(keepends=True)
    rest = [x for x in lines if x.splitlines()[0] not in suspicious]
    if len(rest) < len(lines) and any(x.strip() for x in rest):
        count = f"{len(lines) - len(rest)} line" + "s" * (len(lines) - len(rest) != 1)
        title = f"remove only the {count} sharing words with the source; check the rest yourself"
        offer("".join(rest).encode("utf-8", errors="surrogateescape"), title)
    return found


def decide(store: Store, report: Report, ask: Ask, say: Say, name: Callable[[Item], str]) -> list[Decision] | None:
    """Go through the items with a person. None means: stop, change nothing."""
    decisions: list[Decision] = []
    by = report.by_action
    for items, question in (
        (by(*CLEAN_UP, "ask"), ""),
        (by("review"), "more items were kept for review"),
        (by("unknown"), "more items were changed outside a recorded tool call, by you or something else"),
        ([i for i in by("keep") if i.shared], "more items share words with the source, but no link was recorded"),
    ):
        batch = [i for i in items if i.item.startswith("file:")]
        if batch and question:
            same = [i for i in batch if i.action == "unknown" and not i.shared]  # often a git pull by hand
            choice = f"y/n, a keeps all {len(same)} that share no words with the source" if len(same) > 1 else "y/n"
            allowed = ("y", "n", "a") if len(same) > 1 else ("y", "n")
            answer = _choice(ask, f"\n{len(batch)} {question}. Go through them now? [{choice}] ", allowed)
            if answer == "n":
                continue
            if answer == "a":
                for item in same:
                    path = real_path(item.item[len("file:") :])
                    with contextlib.suppress(OSError):
                        decisions.append(Decision(item, path, _version(store, path)[1], None))
                batch = [i for i in batch if i not in same]
        for number, item in enumerate(batch, 1):
            say(f"\n[{number}/{len(batch)}] {name(item)}\n  why: {visible(item.reason)}")
            path = real_path(item.item[len("file:") :])
            try:
                current, version = _version(store, path)
            except OSError as e:
                say(f"  This can't be read ({e.strerror}), so it is left out. Check it by hand.")
                continue
            choices = [] if os.path.islink(path) else options(store, item, current)
            if os.path.islink(path):
                say(f"  This is a link to {visible(os.readlink(path))} now. Check it by hand.")
            elif not choices:
                say("  No earlier version is available. Check this file by hand.")
            shown = [_changes(current, item, o, 60) for o in choices]
            for n, (o, text) in enumerate(zip(choices, shown), 1):
                say(f"  [{n}] {o.title}\n{text}")
            full = [_changes(current, item, o, None) for o in choices]
            say("  [k] keep it as it is\n  [q] stop, change nothing" + "\n  [d] show every line" * (full != shown))
            answers = (*map(str, range(1, len(choices) + 1)), "k", "q", *("d" for _ in range(full != shown)))
            while (answer := _choice(ask, "  > ", answers)) == "d":
                say("\n".join(f"  [{n}]\n{text}" for n, text in enumerate(full, 1)))
            if answer == "q":
                return None
            decisions.append(Decision(item, path, version, None if answer == "k" else choices[int(answer) - 1]))
    return decisions


def _changes(current: bytes | None, item: Item, option: Option, limit: int | None) -> str:
    if _binary(current) or _binary(option.data):
        sizes = ["no file" if d is None else f"{len(d):,} bytes" for d in (current, option.data)]
        text = f"(not a text file: {sizes[0]} now, {sizes[1]} after this)"
    else:
        text = diff(_text(current or b""), _text(option.data or b""), limit)
    now = None if current is None else stat.S_IMODE(os.lstat(real_path(item.item[len("file:") :])).st_mode)
    if None not in (now, option.mode) and now != option.mode:
        text += f"\n(permissions change from {now:o} to {option.mode:o})"
    return "\n".join("      " + line for line in text.splitlines())


def _choice(ask: Ask, question: str, allowed: tuple[str, ...]) -> str:
    while True:
        answer = ask(question).strip().lower()
        if answer in allowed:
            return answer


def apply(store: Store, report: Report, decisions: list[Decision]) -> Result:
    """Save copies, then change the files. A file that moved since the decision is left alone."""
    result = Result(id=time.strftime("%Y%m%d-%H%M%S"))
    folder = os.path.join(store.home, "cleanups", result.id)
    while os.path.exists(folder):
        result.id += "x"
        folder = os.path.join(store.home, "cleanups", result.id)
    with store.locked():
        saved: list[Saved] = []
        copies: list[bytes] = []
        todo: list[tuple[Saved, bytes | None, int | None]] = []
        kept = []
        for d in decisions:
            try:
                data, now = _version(store, d.path)
            except OSError as e:
                result.failed.append(f"{d.path}: {e.strerror}")
                continue
            problem = _unsafe(d.path) if d.option else None
            if problem:
                result.failed.append(f"{d.path}: {problem}")
            elif now != d.version:
                result.failed.append(f"{d.path}: changed while you were deciding")
            elif d.option is None:
                # the version as the log knows it: large files are tracked by size and time, not by content
                version = d.item.changes[-1].version if d.item.changes else d.version
                kept.append({"item": d.item.item, "version": version})
                result.kept.append(d.path)
            else:
                new = d.option.data
                after = store.version(new) if new is not None else None
                mode = stat.S_IMODE(os.lstat(d.path).st_mode) if data is not None else None
                copy = len(copies) if data is not None else None
                if data is not None:
                    copies.append(data)
                saved.append(Saved(d.path, d.item.project, d.version, after, mode, copy))
                todo.append((saved[-1], new, mode if d.option.mode is None else d.option.mode))
        if saved:
            os.makedirs(folder, mode=0o700)
            store.vault.seal(copies, os.path.join(folder, "copies"))
            if [expand(c) for c in store.vault.open(os.path.join(folder, "copies"))] != copies:
                raise VaultError("the saved copies can't be read back, so nothing was changed")
            manifest = {"id": result.id, "time": time.time(), "sources": report.sources, "inputs": report.inputs,
                        "files": [asdict(s) for s in saved]}  # fmt: skip
            _write_private(os.path.join(folder, "manifest.json"), json.dumps(manifest, indent=2).encode())
        done = []
        for s, new, mode in todo:
            try:
                write(s.path, new, mode)
                done.append(s)
                result.changed.append(s.path)
            except OSError as e:
                result.failed.append(f"{s.path}: {e.strerror}")
        _log(store, "clean", result.id, report.inputs, done, kept)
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
            try:
                data = read(s.path)
            except OSError as e:
                result.failed.append(f"{s.path}: {e.strerror}")
                continue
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
        _log(store, "undo", cleanup, manifest.get("inputs", []), done, [])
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


def _log(
    store: Store, kind: str, cleanup: str, inputs: list[Any], done: list[Saved], kept: list[dict[str, Any]]
) -> None:
    """Add our own changes to the log, so that the next trace knows them."""
    ours = {escape(s.path): store.known(s.path) for s in done}
    for project in sorted({s.project for s in done if os.path.isdir(s.project)}):
        look(store, project, ignore=ours)
    if not done and not kept:
        return
    writes: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []
    for s in done:
        # large files are tracked by size and time, so take the version that the next scan will know
        now = store.known(s.path)
        after = now if s.after and os.path.isfile(s.path) and os.path.getsize(s.path) > MAX_SAVED else s.after
        item = {"item": "file:" + escape(s.path), "how": RECORDED, "by": []}
        writes.append({**item, "version": after, "before": ours[escape(s.path)] or s.before})
        if now != after and (now or os.path.isdir(s.project)):  # someone else was faster than our look at the file
            later.append({**item, "version": now, "before": after, "how": UNKNOWN})
    project = done[0].project if done else ""
    body = {"writes": writes, "kept": kept, "sources": inputs}
    store.add_step(project, "detaint", f"{kind}-{cleanup}", "main", kind, body)
    if later:
        store.add_step(project, "detaint", "look", "main", "look", {"reads": [], "writes": later})
