"""Showing and comparing text that may be hostile."""

from __future__ import annotations

import difflib
import unicodedata

# letters and marks that show nothing, although Unicode doesn't call them invisible
BLANK = {0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xFE00, 0xFE10),
         *range(0xE0100, 0xE01F0)}  # fmt: skip
MAX_COMPARE = 25_000_000  # lines times lines: comparing more than this would take too long


def visible(text: str) -> str:
    """Show control and invisible characters as codes, so that text can't hide or take over the terminal."""
    hidden = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp")
    return "".join(
        c if c == "\t" or (unicodedata.category(c) not in hidden and ord(c) not in BLANK) else f"\\u{{{ord(c):x}}}"
        for c in text
    )


def diff(old: str, new: str, limit: int | None = 60) -> str:
    """Changed lines with a little context. Says so if it was cut."""
    found = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=2))[2:]  # without file names
    if not found and old != new:
        found = ["(only line endings change)"]
    more = [f"… {len(found) - limit} more lines"] if limit and len(found) > limit else []
    return "\n".join([visible(line) for line in found[:limit]] + more)


def _edits(a: list[str], b: list[str]) -> list[tuple[int, int, int, int]] | None:
    """Ranges that differ: a[i1:i2] became b[j1:j2]. None if there is too much to compare."""
    start, end = 0, 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    old, new = a[start : len(a) - end], b[start : len(b) - end]
    if len(old) * len(new) > MAX_COMPARE:
        return None
    ops = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    return [(i1 + start, i2 + start, j1 + start, j2 + start) for tag, i1, i2, j1, j2 in ops if tag != "equal"]


def added_lines(old: str, new: str) -> list[str]:
    a, b = old.splitlines(), new.splitlines()
    edits = _edits(a, b)
    if edits is None:  # good enough for a very large change: lines that the old text doesn't have
        known = set(a)
        return [line for line in b if line not in known]
    return [line for _, _, j1, j2 in edits for line in b[j1:j2]]


def take_out(current: str, after: str, before: str) -> str | None:
    """Undo the change before -> after in a text that was edited since. None if the edits overlap."""
    base = after.splitlines(keepends=True)
    edits = []
    for other in (current, before):
        lines = other.splitlines(keepends=True)
        found = _edits(base, lines)
        if found is None:
            return None
        edits.append([(i1, i2, lines[j1:j2]) for i1, i2, j1, j2 in found])
    for i1, i2, new in edits[0]:
        for k1, k2, old in edits[1]:
            same_spot = i1 == i2 == k1 == k2
            if ((i1 < k2 and k1 < i2) or same_spot) and (i1, i2, new) != (k1, k2, old):
                return None
    todo = edits[0] + [e for e in edits[1] if e not in edits[0]]
    for start, end, new in sorted(todo, key=lambda e: (e[0], e[1]), reverse=True):
        base[start:end] = new
    return "".join(base)
