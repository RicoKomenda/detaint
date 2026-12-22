"""Follow a bad input to everything written after it was in view, and suggest one action per item.

An item counts as affected if its writer had the source, or something derived from it, in view. That marks
too much on purpose. Clean-up is therefore suggested only for items that share new words with the source;
all other affected items are kept and listed for review, never called clean.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .events import INFERRED, RECORDED, UNKNOWN
from .store import Store, words

Context = tuple[str, str]  # session, agent
Version = tuple[str, Any]  # item, version

# actions that change something, and actions that only list the item
CLEAN_UP = ("restore", "delete", "rebuild")


@dataclass
class Change:
    n: int
    item: str
    before: str | None
    version: str | None
    status: str  # affected, built on affected, unknown origin, not affected
    how: str  # confidence of the weakest link between the source and this change
    because: str
    writers: list[list[str]]
    tool: str
    project: str
    mode: int | None = None  # permissions before the change


@dataclass
class Item:
    item: str
    action: str
    reason: str
    how: str
    project: str
    restore: str | None = None
    shared: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    mode: int | None = None  # permissions of the version from before


@dataclass
class Report:
    sources: list[str]
    matched: list[tuple[int, str, str]] = field(default_factory=list)  # step, item, session
    items: list[Item] = field(default_factory=list)
    outside: list[dict[str, Any]] = field(default_factory=list)  # effects that files don't show
    sessions: dict[str, str] = field(default_factory=dict)  # session with the source in its context -> tool
    open_sessions: list[str] = field(default_factory=list)  # affected sessions that have not ended
    no_result: list[tuple[str, str]] = field(default_factory=list)  # calls whose result nobody saw

    def by_action(self, *actions: str) -> list[Item]:
        return [i for i in self.items if i.action in actions]


def trace(store: Store, sources: list[str]) -> Report:
    report = Report(sources)
    bad: dict[Version, str] = {}  # affected versions and the confidence of their link to the source
    view: dict[Context, tuple[str, str]] = {}  # contexts with something bad in view: why, confidence
    source_versions: set[Version] = set()
    clean: set[Version] = set()  # content known to be unaffected, so a return to it is harmless
    unsure: set[Version] = set()  # content of unknown origin
    changes: list[Change] = []
    kept: set[Version] = set()  # versions a person looked at and kept
    ended: dict[str, bool] = {}

    def enter(ctx: Context, why: str, how: str) -> None:
        if ctx not in view or (view[ctx][1] == INFERRED and how == RECORDED):
            view[ctx] = (why, how)

    known_sessions: set[str] = set()
    tainted_places: set[tuple[str, str]] = set()  # tool and project of every affected session

    for s in store.steps():
        ctx, main = (s["session"], s["agent"]), (s["session"], "main")
        if s.get("continues") and s["session"] not in known_sessions and (s["tool"], s["project"]) in tainted_places:
            # The hooks don't name the older session, so assume the worst.
            enter(ctx, "it continues an older session, possibly an affected one", INFERRED)
        known_sessions.add(s["session"])
        ended[s["session"]] = s["kind"] == "end"
        for k in s.get("kept", []):  # a person's decision counts from now on, not for sessions that already read it
            kept.add((k["item"], k["version"]))
            bad.pop((k["item"], k["version"]), None)
        if s["kind"] == "sub_start" and main in view:
            enter(ctx, "task from the main agent", view[main][1])
        for r in s.get("reads", []):
            key = (r["item"], r["version"])
            if any(_matches(src, r) for src in sources):
                enter(ctx, r["item"], r["how"])
                source_versions.add(key)
                report.matched.append((s["n"], r["item"], s["session"]))
            elif key in bad:
                enter(ctx, r["item"], weakest(bad[key], r["how"]))
        for w in s.get("writes", []):
            writers = [tuple(b) for b in w["by"]]
            hit = next((c for c in writers if c in view), None)
            old, new = (w["item"], w["before"]), (w["item"], w["version"])
            if old not in bad and old not in unsure:
                clean.add(old)
            suspect = hit or old in bad or (not writers and report.matched)
            if s["kind"] in ("clean", "undo"):
                again = new in bad
                status, how = "affected" if again else "cleaned", RECORDED
                because = "the clean-up was undone" if again else "cleaned up"
            elif suspect and new in clean and w["version"] is not None:
                status, because, how = "back", "already back to an unaffected version", w["how"]
            elif hit:
                status, because, how = "affected", view[hit][0], weakest(view[hit][1], w["how"])
            elif old in bad:
                status, because = "built on affected", "an affected version was edited"
                how = bad[old]
            elif not writers and report.matched:
                status, because, how = "unknown origin", "changed outside a recorded tool call", UNKNOWN
            else:
                status, because, how = "not affected", "source was not in view", w["how"]
            if status in ("affected", "built on affected") and w["version"] is not None:
                bad[new] = how
            if status == "unknown origin":
                unsure.add(new)
            place = (w["by"], s["tool"], s["project"], w.get("mode"))
            changes.append(Change(s["n"], w["item"], w["before"], w["version"], status, how, because, *place))
        if s.get("external") and ctx in view:
            report.outside.append({"n": s["n"], "call": s["external"], "tool": s["tool"], "session": s["session"]})
        if s["kind"] == "sub_stop" and ctx in view:
            enter(main, "report from a subagent", view[ctx][1])
        report.no_result += [(s["session"], label) for label in s.get("no_result", [])]
        if ctx in view:
            report.sessions[s["session"]] = s["tool"]
            tainted_places.add((s["tool"], s["project"]))

    if report.matched:
        report.items = _plan(store, changes, source_versions, report.matched[0][0], kept)
        report.open_sessions = [i for i in report.sessions if not ended[i]]
        report.no_result = [c for c in report.no_result if c[0] in report.sessions]
    return report


def _matches(source: str, read: dict[str, Any]) -> bool:
    """A source is part of an input's name, or one exact version written as item@version."""
    item, _, version = source.rpartition("@")
    if item and version == read["version"]:
        return str(read["item"]).endswith(item)
    return source in read["item"]


def weakest(*how: str) -> str:
    return next((h for h in (UNKNOWN, INFERRED) if h in how), RECORDED)


def _plan(
    store: Store, changes: list[Change], source_versions: Iterable[Version], first_seen: int, kept: set[Version]
) -> list[Item]:
    store.load([v for _, v in source_versions] + [v for c in changes for v in (c.before, c.version)])
    poison: set[bytes] = set()
    for item, version in source_versions:
        poison |= store.input_words(item, version) or _prints(store, words(store.content(version) or ""))

    history: dict[str, list[Change]] = {}
    known: set[str] = set()  # words in use before the source was first seen: they say nothing about it
    for c in changes:
        if c.item not in history:
            known |= words(store.content(c.before) or "")
        if c.n < first_seen:
            known |= words(store.content(c.version) or "")
        history.setdefault(c.item, []).append(c)

    items = []
    source_files = {item for item, _ in source_versions if item.startswith("file:")}
    for item in sorted(source_files):
        seen = history.pop(item, [])
        project = seen[0].project if seen else ""
        items.append(Item(item, "ask", "this is the source itself", RECORDED, project, changes=seen))
    for item, all_changes in history.items():
        project, last = all_changes[0].project, all_changes[-1]
        cleaned = max((n for n, c in enumerate(all_changes, 1) if c.status in ("cleaned", "back")), default=0)
        recent = all_changes[cleaned:]  # a clean-up or a return to unaffected content settles everything before it
        if not recent or (item, last.version) in kept:
            reason = "you looked at this version and kept it" if recent else last.because
            items.append(Item(item, "done", reason, RECORDED, project, changes=all_changes))
            continue
        shared: set[str] = set()
        readable = True
        for c in recent:
            if c.status != "not affected" or c.n > first_seen:
                new, old = store.content(c.version), store.content(c.before)
                readable = readable and new is not None
                fresh = words(new or "") - words(old or "") - known
                shared |= {w for w in fresh if store.fingerprint(w) in poison}
        found = sorted(shared)
        first = next((c for c in recent if c.status == "affected"), None)
        if first:
            entry = Item(item, "review", first.because, first.how, project, first.before, found, recent, first.mode)
            _choose(store, entry, first, last, readable)
        elif any(c.status == "unknown origin" for c in recent):
            why = "changed outside a recorded tool call"
            entry = Item(item, "unknown", why, UNKNOWN, project, shared=found, changes=recent)
        else:
            entry = Item(item, "keep", "source was not in view", last.how, project, shared=found, changes=recent)
        items.append(entry)
    rank = {"restore": 0, "delete": 0, "rebuild": 0, "ask": 1, "review": 2, "unknown": 3, "done": 4, "keep": 5}
    return sorted(items, key=lambda i: (rank[i.action], -len(i.shared), i.changes[0].n if i.changes else 0))


def _choose(store: Store, entry: Item, first: Change, last: Change, readable: bool) -> None:
    unsure = any(c.status == "unknown origin" for c in entry.changes)
    if entry.item.startswith("summary:"):
        if entry.shared:
            entry.action = "rebuild"
        elif not readable:
            entry.reason = "the text of this summary is not available"
    elif last.version == first.before and not (unsure and last.version):
        gone = "it no longer exists" if last.version is None else "already back to the version from before"
        entry.action, entry.reason = "done", gone
    elif last.version is None:
        who = "an affected session deleted it" if last.status == "affected" else "it was deleted later"
        entry.action, entry.reason = "ask", who
    elif not readable:
        entry.reason = "there is no copy of its content, so it could not be compared"
    elif unsure:
        entry.action, entry.reason = "ask", "nobody recorded where some of its content came from"
    elif any(c.status == "built on affected" for c in entry.changes):
        entry.action, entry.reason = "ask", "it was edited again after the affected change"
    elif entry.shared:
        entry.action = "delete" if first.before is None else "restore"
        if first.before is not None and store.content(first.before) is None:
            entry.action, entry.reason = "ask", "there is no copy of the version from before"


def _prints(store: Store, found: set[str]) -> set[bytes]:
    return {store.fingerprint(w) for w in found}
