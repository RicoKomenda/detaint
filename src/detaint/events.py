"""The shared event format. Each adapter translates its tool's events into this.

Plain classes on purpose: this runs on every tool call, and importing dataclasses alone takes about 15 ms.
"""

from __future__ import annotations

RECORDED = "recorded"  # the tool reported it
INFERRED = "inferred"  # the recorder worked it out, so it may be wrong
UNKNOWN = "unknown"  # nobody saw it happen


class Read:
    """Something that entered the agent's view: a file (path) or any other input (item and text)."""

    def __init__(self, item: str = "", text: str = "", path: str = "", how: str = RECORDED) -> None:
        self.item, self.text, self.path, self.how = item, text, path, how


class Event:
    def __init__(self, kind: str, session: str, cwd: str, agent: str = "main") -> None:
        self.kind = kind  # start, prompt, load, before, after, sub_start, sub_stop, compact, stop, end
        self.session = session
        self.cwd = cwd
        self.agent = agent
        self.call = ""  # id of the tool call
        self.label = ""  # the tool call in a few words
        self.reads: list[Read] = []
        self.command: str | None = None  # shell command or search: the files it read must be inferred
        self.result = ""  # its output
        self.writes = True  # could this call change files?
        self.targets: list[str] = []  # files the call names as edited
        self.external = False  # the call may have had an effect outside the watched files
        self.summary: str | None = None  # text of a compaction summary, "" if the tool doesn't provide it
        self.continues = False  # a session that starts with an older conversation in its context
        self.watch: list[str] = []  # places to watch besides the project
