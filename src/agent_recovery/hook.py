"""Entry point for hooks: python -I hook.py <tool>, with the event as JSON on standard input.

Started by path and with -I, so that a file such as json.py in the project is never imported.
It never prints and always exits with 0: a problem here must not reach or stop the agent.
"""

import os
import sys


def main() -> None:
    if os.environ.get("AGENT_RECOVERY_OFF"):  # set for the tool's own test runs
        return
    home = os.environ.get("AGENT_RECOVERY_HOME") or os.path.expanduser("~/.agent-recovery")
    try:
        import json

        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from agent_recovery.adapters import ADAPTERS
        from agent_recovery.recorder import record
        from agent_recovery.store import Store

        adapter = ADAPTERS[sys.argv[1]]
        event = adapter.translate(json.load(sys.stdin))
        if event:
            record(Store(home), adapter.name, event)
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
