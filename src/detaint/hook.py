"""Entry point for hooks: python -I hook.py <tool> <log folder> <tool's folder>, with the event as JSON on stdin.

Started by path or with -m detaint.hook. Always with -I, so that a file such as json.py in the project is never
imported. The folders are part of the command, because the settings of a project can set environment variables.
It never prints and always exits with 0: a problem here must not reach or stop the agent.
"""

from __future__ import annotations

import os
import sys
import time

MAX_ERRORS = 1_000_000  # bytes


def main() -> None:
    home = os.environ.get("DETAINT_HOME") or os.path.expanduser("~/.detaint")  # hooks from detaint 0.1.0
    home = sys.argv[2] if len(sys.argv) > 2 else home
    # A hook that is killed, for example because it took too long, can't report that. So leave a file while working.
    marker = os.path.join(home, "running", f"{os.getpid()}-{time.time_ns()}")
    try:
        os.makedirs(home, mode=0o700, exist_ok=True)
        os.makedirs(os.path.dirname(marker), mode=0o700, exist_ok=True)
        open(marker, "x").close()
        import json

        if not __package__:  # started by path, not with -m
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from detaint.adapters import ADAPTERS
        from detaint.recorder import record
        from detaint.store import Store

        data = sys.stdin.buffer.read()
        raw = json.loads(data.decode("utf-8", errors="replace"))
        if b"\\ud" in data or b"\\uD" in data:
            raw = _valid(raw)
        adapter = ADAPTERS[sys.argv[1]]
        if len(sys.argv) > 3:
            os.environ[adapter.folder_variable] = sys.argv[3]
        event = adapter.translate(raw)
        if event:
            store = Store(home)
            record(store, adapter.name, event)
            store.tidy()
    except (Exception, KeyboardInterrupt):
        import traceback

        report(home, traceback.format_exc())
    try:
        os.unlink(marker)
    except OSError:
        pass


def report(home: str, problem: str, when: float | None = None) -> None:
    """Note an event that could not be recorded."""
    try:
        with open(os.path.join(home, "errors.log"), "a", encoding="utf-8", errors="replace") as fh:
            if fh.tell() < MAX_ERRORS:
                fh.write(time.strftime("--- %Y-%m-%dT%H:%M:%S%z\n", time.localtime(when)) + problem.rstrip() + "\n")
    except OSError:
        pass


def _valid(value: object) -> object:
    """Half characters, which JSON allows, can't be stored. Replace them."""
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, list):
        return [_valid(v) for v in value]
    return {_valid(k): _valid(v) for k, v in value.items()} if isinstance(value, dict) else value


if __name__ == "__main__":
    main()
