"""Showing and comparing text that may be hostile."""

from __future__ import annotations

import difflib
import unicodedata


def visible(text: str) -> str:
    """Show control and invisible characters as codes, so that text can't hide or take over the terminal."""
    hidden = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp")
    return "".join(c if c == "\t" or unicodedata.category(c) not in hidden else f"\\u{{{ord(c):x}}}" for c in text)


def diff(old: str, new: str, limit: int = 60) -> str:
    """Changed lines with a little context. Says so if it was cut."""
    found = [
        line
        for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=2)
        if not line.startswith(("---", "+++"))
    ]
    more = [f"… {len(found) - limit} more lines"] if len(found) > limit else []
    return "\n".join(visible(line) for line in found[:limit] + more)


def added_lines(old: str, new: str) -> list[str]:
    a, b = old.splitlines(), new.splitlines()
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    return [line for tag, _, _, j1, j2 in ops if tag in ("insert", "replace") for line in b[j1:j2]]


def take_out(current: str, after: str, before: str) -> str | None:
    """Undo the change before -> after in a text that was edited since. None if the edits overlap."""
    base = after.splitlines(keepends=True)
    if len(base) > 20_000:
        return None
    edits = []
    for other in (current, before):
        lines = other.splitlines(keepends=True)
        ops = difflib.SequenceMatcher(None, base, lines, autojunk=False).get_opcodes()
        edits.append([(i1, i2, lines[j1:j2]) for tag, i1, i2, j1, j2 in ops if tag != "equal"])
    for i1, i2, new in edits[0]:
        for k1, k2, old in edits[1]:
            same_spot = i1 == i2 == k1 == k2
            if ((i1 < k2 and k1 < i2) or same_spot) and (i1, i2, new) != (k1, k2, old):
                return None
    todo = edits[0] + [e for e in edits[1] if e not in edits[0]]
    for start, end, new in sorted(todo, key=lambda e: (e[0], e[1]), reverse=True):
        base[start:end] = new
    return "".join(base)
