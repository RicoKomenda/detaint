"""Entry point for hooks: python -I hook.py <tool>, with the event as JSON on standard input.

Started by path or with -m detaint.hook. Always with -I, so that a file such as json.py in the project is never
imported.
It never prints and always exits with 0: a problem here must not reach or stop the agent.
"""

import os
import sys


def main() -> None:
    if os.environ.get("DETAINT_OFF"):  # set for the tool's own test runs
        return
    home = os.environ.get("DETAINT_HOME") or os.path.expanduser("~/.detaint")
    try:
        import json

        if not __package__:  # started by path, not with -m
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from detaint.adapters import ADAPTERS
        from detaint.recorder import record
        from detaint.store import Store

        adapter = ADAPTERS[sys.argv[1]]
        event = adapter.translate(json.load(sys.stdin))
        if event:
            store = Store(home)
            record(store, adapter.name, event)
            store.tidy()
    except Exception:
        import time
        import traceback

        try:
            os.makedirs(home, mode=0o700, exist_ok=True)
            with open(os.path.join(home, "errors.log"), "a", encoding="utf-8") as fh:
                fh.write(time.strftime("--- %Y-%m-%dT%H:%M:%S%z\n") + traceback.format_exc())
        except OSError:
            pass


if __name__ == "__main__":
    main()
