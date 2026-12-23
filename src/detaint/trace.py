"""Follow a bad input to everything written after it was in view, and suggest one action per item.

An item counts as affected if its writer had the source, or something derived from it, in view. That marks
too much on purpose. Clean-up is therefore suggested only for items that share new words with the source;
all other affected items are kept and listed for review, never called clean.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .events import INFERRED, RECORDED, UNKNOWN
from .store import Store, words

Context = tuple[str, str]  # session, agent
Version = tuple[str, Any]  # item, version

# actions that change something, and actions that only list the item
CLEAN_UP = ("restore", "delete", "rebuild")

SOURCE = "this is the source itself"
KEPT = "you looked at this version and kept it"


@dataclass
class Change:
    n: int
    item: str
    before: str | None
    version: str | None
    status: str  # affected, built on affected, source, unknown origin, not affected, back, cleaned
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
    restore: str | None = None  # the version from before
    created: bool = False  # there was no file before, so going back means deleting it
    shared: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    mode: int | None = None  # permissions of the version from before


@dataclass
class Report:
    sources: list[str]
    inputs: list[Version] = field(default_factory=list)  # what the sources stand for
    newer: dict[str, str] = field(default_factory=dict)  # source files, and a version from after their clean-up
    unmatched: list[str] = field(default_factory=list)  # sources that are not in the log
    matched: list[tuple[int, str, str]] = field(default_factory=list)  # step, item, session
    items: list[Item] = field(default_factory=list)
    outside: list[dict[str, Any]] = field(default_factory=list)  # effects that files don't show
    sessions: dict[str, str] = field(default_factory=dict)  # session with the source in its context -> tool
    open_sessions: list[str] = field(default_factory=list)  # affected sessions that have not ended
    no_result: list[tuple[str, str]] = field(default_factory=list)  # calls whose result nobody saw

    def by_action(self, *actions: str) -> list[Item]:
        return [i for i in self.items if i.action in actions]


def trace(store: Store, sources: list[str]) -> Report:
    report, cleaned = _follow(store, sources, set())
    if cleaned:  # a person removed content of unknown origin, so follow it like the source
        report, _ = _follow(store, sources, cleaned)
    return report


def _follow(store: Store, sources: list[str], removed: set[Version]) -> tuple[Report, set[Version]]:
    report = Report(sources)
    empty = store.version(b"")
    contents: dict[str, str] = {}  # affected content, wherever it is, and the confidence of its link to the source
    cleaned: set[Version] = set()  # content of unknown origin that a clean-up removed
    names: set[str] = set()  # sources that were found
    found: dict[Version, int] = {}  # versions of the source, and the step that read them first
    bad: dict[Version, str] = {}  # affected versions and the confidence of their link to the source
    view: dict[Context, tuple[str, str]] = {}  # contexts with something bad in view: why, confidence
    clean: set[Version] = set()  # content known to be unaffected, so a return to it is harmless
    unsure: set[Version] = set()  # content of unknown origin
    approved: set[Version] = set()  # content that a person kept, or chose in a clean-up
    settled: dict[str, int] = {}  # items a person decided about, and the step
    changes: list[Change] = []
    since: dict[str, int] = {}  # project -> its first step
    ended: dict[str, bool] = {}
    agents: dict[str, set[str]] = {}  # session -> agents that are working
    everyone: dict[str, set[str]] = {}  # session -> agents that ever worked

    def enter(ctx: Context, why: str, how: str) -> None:
        if ctx not in view or (view[ctx][1] == INFERRED and how == RECORDED):
            view[ctx] = (why, how)

    def mark(key: Version, how: str) -> None:
        bad[key] = how
        if key[1] != empty:
            contents[str(key[1])] = how

    def is_source(key: Version, read: dict[str, Any], n: int) -> bool:
        """Is this the input that the person named? A file no longer is after it was cleaned up or kept."""
        exact = [src for src in sources if _is(src, read)]
        named = [src for src in sources if src in read["item"]]
        names.update(exact, named)
        if key in approved or not (exact or (named and (key[0] not in settled or key in found))):
            return False
        found.setdefault(key, n)
        if key not in bad:
            mark(key, read["how"])
        clean.discard(key)
        return True

    def approve(key: Version, n: int) -> None:
        bad.pop(key, None)
        contents.pop(str(key[1]), None)
        unsure.discard(key)
        clean.add(key)
        approved.add(key)
        settled[key[0]] = n

    tainted_tools: set[str] = set()  # tools with an affected session

    for s in store.steps():
        ctx, main = (s["session"], s["agent"]), (s["session"], "main")
        since.setdefault(s["project"], s["n"])
        if s.get("continues") and s["session"] not in ended and s["tool"] in tainted_tools:
            # The hooks don't name the older session, so assume the worst.
            enter(ctx, "it continues an older session, possibly an affected one", INFERRED)
        ended[s["session"]] = s["kind"] == "end"
        working = agents.setdefault(s["session"], {"main"})
        everyone.setdefault(s["session"], {"main"}).add(s["agent"])
        # A person's decision only counts for the inputs they decided about.
        decided = bool(found) and set(found) <= {(i, v) for i, v in s.get("sources", [])}
        for k in s.get("kept", []) if decided else []:  # counts from now on, not for sessions that already read it
            approve((k["item"], k["version"]), s["n"])
        if s["kind"] == "sub_start":
            if main in view:
                enter(ctx, "task from the main agent", view[main][1])
            elif other := next((view[c] for c in view if c[0] == s["session"]), None):
                enter(ctx, "possibly a task from another subagent", weakest(other[1], INFERRED))
            working.add(s["agent"])
        for w in s.get("writes", []):  # another session can already have changed what is read here
            new = (w["item"], w["version"])
            by_affected = next((view[tuple(b)] for b in w["by"] if tuple(b) in view), None)
            if by_affected and w["version"] is not None and new not in clean and new not in bad:
                mark(new, weakest(by_affected[1], w["how"]))
        for r in s.get("reads", []):
            key = (r["item"], r["version"])
            if is_source(key, r, s["n"]):
                enter(ctx, r["item"], r["how"])
                report.matched.append((s["n"], r["item"], s["session"]))
            elif key in bad:
                enter(ctx, r["item"], weakest(bad[key], r["how"]))
            elif key in approved:
                continue
            elif r["version"] in contents:
                enter(ctx, r["item"], weakest(contents[r["version"]], r["how"]))
            elif any(src in r["item"] for src in sources):
                report.newer[r["item"]] = r["version"]
        for w in s.get("writes", []):
            writers = [tuple(b) for b in w["by"]]
            hit = next((c for c in writers if c in view), None)
            old, new = (w["item"], w["before"]), (w["item"], w["version"])
            if old not in bad and old not in unsure:
                clean.add(old)
            suspect = hit or old in bad or (not writers and found)
            if decided and s["kind"] == "clean":
                status, because, how = "cleaned", "cleaned up", RECORDED
                if old in unsure and w["before"] not in (None, empty):
                    cleaned.add(old)
                before = settled.setdefault(w["item"], 0)
                if new not in unsure and new not in removed:  # else nobody had decided about this version
                    approve(new, before)
            elif decided and new not in clean:
                status, because, how = "affected", "the clean-up was undone", RECORDED
                settled.pop(w["item"], None)
            elif suspect and new in clean and w["version"] is not None:
                status, because, how = "back", "already back to an unaffected version", w["how"]
            elif hit:
                status, because, how = "affected", view[hit][0], weakest(view[hit][1], w["how"])
            elif new in bad:
                status, because, how = "affected", "an affected version came back", bad[new]
            elif new in removed:
                status, because, how = "affected", "you removed this version in a clean-up", INFERRED
            elif new not in clean and w["version"] in contents:
                status, because, how = "affected", "it has the same content as an affected file", contents[w["version"]]
            elif old in bad:
                status, because = "built on affected", "an affected version was edited"
                how = bad[old]
            elif not writers and found:
                status, because, how = "unknown origin", "changed outside a recorded tool call", UNKNOWN
            else:
                status, because, how = "not affected", "source was not in view", w["how"]
            if status in ("affected", "built on affected") and w["version"] is not None:
                mark(new, how)
            if status == "unknown origin":
                unsure.add(new)
            if w["version"] is not None and s["tool"] != "detaint" or status == "unknown origin":
                if w["version"] is not None and is_source(new, w, s["n"]):
                    report.matched.append((s["n"], w["item"], s["session"]))
            place = (w["by"], s["tool"], s["project"], w.get("mode"))
            changes.append(Change(s["n"], w["item"], w["before"], w["version"], status, how, because, *place))
        if s.get("external") and ctx in view:
            report.outside.append({"n": s["n"], "call": s["external"], "tool": s["tool"], "session": s["session"]})
        if ctx in view and any(r["item"].startswith("tool:SendMessage") for r in s.get("reads", [])):
            for agent in everyone[s["session"]]:  # it can also wake up an agent that was done
                enter((s["session"], agent), "possibly a message from another agent", INFERRED)
        if s["kind"] == "sub_stop":
            working.discard(s["agent"])
            for agent in working if ctx in view else ():  # the hooks don't say which agent gets the report
                sure = agent == "main" and len(working) == 1
                enter((s["session"], agent), "report from a subagent", view[ctx][1] if sure else INFERRED)
        report.no_result += [(s["session"], label) for label in s.get("no_result", [])]
        if ctx in view:
            report.sessions[s["session"]] = s["tool"]
            tainted_tools.add(s["tool"])

    report.unmatched = [src for src in sources if src not in names]
    if report.matched:
        report.inputs = list(found)
        report.items = _plan(store, changes, found, settled, since)
        report.open_sessions = [i for i in report.sessions if not ended[i]]
        report.no_result = [c for c in report.no_result if c[0] in report.sessions]
    return report, cleaned


def _is(source: str, read: dict[str, Any]) -> bool:
    """A source can be one exact version, written as item@version. Otherwise it is part of an input's name."""
    item, _, version = source.rpartition("@")
    return bool(item) and version == read["version"] and str(read["item"]).endswith(item)


def weakest(*how: str) -> str:
    return next((h for h in (UNKNOWN, INFERRED) if h in how), RECORDED)


def _plan(
    store: Store, changes: list[Change], found: dict[Version, int], settled: dict[str, int], since: dict[str, int]
) -> list[Item]:
    store.load([v for _, v in found] + [v for c in changes for v in (c.before, c.version)])
    first_seen = min(found.values())
    poison: set[bytes] = set()
    for item, version in found:
        poison |= store.input_words(item, version) or _prints(store, words(store.content(version) or ""))

    history: dict[str, list[Change]] = {}
    known: set[str] = set()  # words in use before the source was first seen: they say nothing about it
    for c in changes:
        early = since[c.project] <= first_seen  # else the first version we know can already contain the poison
        if early and c.item not in history and (c.item, c.before) not in found:
            known |= words(store.content(c.before) or "")
        if c.n < first_seen and (c.item, c.version) not in found:
            known |= words(store.content(c.version) or "")
        history.setdefault(c.item, []).append(c)

    items = [_source(i, history.pop(i, []), found, settled) for i in sorted({i for i, _ in found if i[:5] == "file:"})]
    for item, all_changes in history.items():
        project, last, recent = all_changes[0].project, all_changes[-1], _open(all_changes, settled.get(item, 0))
        if not recent:
            reason = KEPT if settled.get(item, 0) > last.n else last.because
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
        entry = Item(item, "keep", "source was not in view", last.how, project, shared=sorted(shared), changes=recent)
        if first := next((c for c in recent if c.status in ("affected", "built on affected")), None):
            entry.action, entry.reason, entry.how = "review", first.because, first.how
            _go_back_to(entry, first)
            _choose(store, entry, first, last, readable)
        elif first := next((c for c in recent if c.status == "unknown origin"), None):
            entry.action, entry.reason, entry.how = "unknown", first.because, UNKNOWN
            _go_back_to(entry, first)
            if last.version == first.before:
                entry.action, entry.reason = "done", "already back to the version from before"
        items.append(entry)
    rank = {"restore": 0, "delete": 0, "rebuild": 0, "ask": 1, "review": 2, "unknown": 3, "done": 4, "keep": 5}
    return sorted(items, key=lambda i: (rank[i.action], -len(i.shared), i.changes[0].n if i.changes else 0))


def _open(changes: list[Change], decided: int) -> list[Change]:
    """Changes that still matter: a decision settles all before it, a return to old content what came after that."""
    left: list[Change] = []
    led_to: dict[str | None, list[Change]] = {}  # version -> the changes that were still open when it was made
    for c in changes:
        if c.status == "back":
            left = led_to.get(c.version, [])
        elif c.status == "cleaned":  # it took out the affected changes, but not an earlier one of unknown origin
            first = next((n for n, x in enumerate(left) if x.status in ("affected", "built on affected", "source")), 0)
            left = [x for x in left[:first] if x.status == "unknown origin" and c.version is not None]
        else:
            left = [*left, c]
        led_to[c.version] = left
    return [c for c in left if c.n > decided]


def _go_back_to(entry: Item, first: Change) -> None:
    if first.status != "built on affected":  # else the version before it is affected too
        entry.restore, entry.created, entry.mode = first.before, first.before is None, first.mode


def _source(item: str, changes: list[Change], found: dict[Version, int], settled: dict[str, int]) -> Item:
    """A file that is the source itself: only a person can say what to do with it."""
    for c in changes:
        if (item, c.version) in found and c.status in ("not affected", "unknown origin"):
            c.status, c.because = "source", SOURCE
    decided = settled.get(item, 0)
    recent = _open(changes, decided)
    entry = Item(item, "ask", SOURCE, RECORDED, changes[0].project if changes else "", changes=recent or changes)
    if changes and changes[-1].version is None:
        entry.action, entry.reason = "done", "it no longer exists"
    elif changes and not recent:
        entry.action, entry.reason = "done", KEPT if decided > changes[-1].n else changes[-1].because
    elif not changes and decided > max(n for (i, _), n in found.items() if i == item):
        entry.action, entry.reason = "done", KEPT
    elif first := next((c for c in recent if c.status in ("affected", "source")), None):
        _go_back_to(entry, first)
    return entry


def _choose(store: Store, entry: Item, first: Change, last: Change, readable: bool) -> None:
    unsure = any(c.status == "unknown origin" for c in entry.changes)
    if entry.item.startswith("summary:"):
        if entry.shared:
            entry.action = "rebuild"
        elif not readable:
            entry.reason = "the text of this summary is not available"
    elif last.version == first.before and first.status == "affected" and not (unsure and last.version):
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
        entry.action = "delete" if entry.created else "restore"
        if entry.restore is not None and store.data(entry.restore) is None:
            entry.action, entry.reason = "ask", "there is no copy of the version from before"


def _prints(store: Store, found: set[str]) -> set[bytes]:
    return {store.fingerprint(w) for w in found}
