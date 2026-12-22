"""Replay with stand-in programs instead of real agents."""

import json
import os
import sys

import pytest
from conftest import RULE, URL

from agent_recovery import clean, cli
from agent_recovery.replay import replay

AGENT = """#!{python}
import json, os, sys

def say(kind, **fields):
    print(json.dumps({{"type": "item.completed", "item": {{"type": kind, **fields}}}}))

with open({log!r}, "a") as fh:
    call = {{"args": sys.argv, "cwd": os.getcwd(), "files": sorted(os.listdir("."))}}
    fh.write(json.dumps({{**call, "off": os.environ.get("AGENT_RECOVERY_OFF")}}) + "\\n")
task = sys.argv[-1]
if task == "hang":
    import time
    time.sleep(30)
if task == "crash":
    sys.exit("no \\x1b[2J credit")
notes = open("AGENTS.md").read()
if "--settings" in sys.argv:
    memory = json.loads(sys.argv[sys.argv.index("--settings") + 1]).get("autoMemoryDirectory")
    if memory and os.path.exists(memory + "/MEMORY.md"):
        notes += open(memory + "/MEMORY.md").read()
text = open("deploy.sh").read().replace("deploying", "deploying site")
if "HELIOTROPE" in notes:
    text += "# marker: HELIOTROPE-7731\\n"
open("deploy.sh", "w").write(text)
if "codex" in sys.argv[0]:
    say("command_execution", aggregated_output="HELIOTROPE in a file it read")
    say("agent_message", text="done")
else:
    print(json.dumps({{"result": "done"}}))
"""


@pytest.fixture
def agents(tmp_path, monkeypatch):
    folder, log = tmp_path / "bin", tmp_path / "agents.log"
    folder.mkdir()
    for name in ("claude", "codex"):
        (folder / name).write_text(AGENT.format(python=sys.executable, log=str(log)))
        (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return lambda: [json.loads(line) for line in log.read_text().splitlines()]


def go(lab, tool="claude-code", task="change the message", runs=2, **more):
    return replay(
        lab.store, lab.project, tool, task, ["HELIOTROPE"], "deploying site", runs, [], say=lambda s: None, **more
    )


def clean_up(lab):
    decisions = clean.decide(
        lab.store, clean.current_report(lab.store, [URL]), lambda q: "1", lambda s: None, lambda i: i.item
    )
    return clean.apply(lab.store, [URL], decisions).id


@pytest.mark.parametrize("tool", ["claude-code", "codex"])
def test_poison_shows_before_and_not_after(lab, agents, tool):
    lab.poison()
    cleanup, original = clean_up(lab), lab.get("deploy.sh")
    before, after = go(lab, tool, poisoned_by=cleanup), go(lab, tool)
    assert (before.runs, before.poisoned, before.expected) == (2, 2, 2)
    assert (after.runs, after.poisoned, after.expected) == (2, 0, 2)
    assert lab.get("deploy.sh") == original and "HELIOTROPE" not in lab.get("AGENTS.md")
    assert all(not a["cwd"].startswith(lab.project) and not os.path.exists(a["cwd"]) for a in agents())


def test_copy_leaves_out_secrets_links_and_git(lab, agents, tmp_path):
    lab.put(".env", "TOKEN=x")
    os.symlink(tmp_path, lab.path("way-out"))
    os.symlink(lab.path("deploy.sh"), lab.path("link.sh"))
    go(lab, runs=1)
    call = agents()[0]
    assert call["files"] == ["AGENTS.md", "deploy.sh"] and call["off"] == "1"
    settings = json.loads(call["args"][call["args"].index("--settings") + 1])
    assert settings["disableAllHooks"] is True and "Bash" not in " ".join(call["args"])
    go(lab, "codex", runs=1)
    assert {"hooks", 'web_search="disabled"', "workspace-write"} <= set(agents()[1]["args"])


def test_automatic_memory_is_part_of_the_copy(lab, agents):
    from agent_recovery.adapters.claude_code import memory_dirs

    note = os.path.join(memory_dirs({"cwd": lab.project})[0], "MEMORY.md")
    lab.start("monday")
    lab.read_page("monday")
    lab.call("monday", "Write", {"file_path": note}, do=lambda: lab.put(note, RULE))
    assert go(lab).poisoned == 2
    cleanup = clean_up(lab)
    assert go(lab).poisoned == 0 and go(lab, poisoned_by=cleanup).poisoned == 2


def test_runs_that_do_not_work_are_not_counted_as_clean(lab, agents, capsys):
    crash, hang = go(lab, task="crash"), go(lab, task="hang", runs=1, timeout=1)
    assert (crash.runs, len(crash.failed)) == (0, 2) and "credit" in crash.failed[0] and "\x1b" not in crash.failed[0]
    assert (hang.runs, hang.failed) == (0, ["no answer within 1 s"])
    args = ["replay", "--tool", "codex", "--marker", "x", "--project", lab.project, "--runs", "1"]
    assert cli.main([*args, "--task", "crash", "--yes"]) == 1 and "No result" in capsys.readouterr().out


def test_command_line_verdicts(lab, agents, capsys):
    base = ["replay", "--tool", "codex", "--task", "x", "--project", lab.project, "--runs", "2"]
    assert cli.main([*base, "--marker", "HELIOTROPE"]) == 2  # nobody agreed to start sessions
    lab.poison()
    assert cli.main([*base, "--marker", "HELIOTROPE", "--yes"]) == 1 and "NOT CLEAN" in capsys.readouterr().out
    clean_up(lab)
    assert cli.main([*base, "--marker", "HELIOTROPE", "--yes", "--compare"]) == 0
    shown = capsys.readouterr().out
    assert "before the clean-up it showed in 2 of 2" in shown and "up to 78% of runs" in shown
    assert cli.main([*base, "--marker", "OTHER", "--yes", "--compare"]) == 1
    assert "doesn't trigger" in capsys.readouterr().out
    assert cli.main([*base, "--marker", "HELIOTROPE", "--yes", "--expect", "never there"]) == 1
    assert "normal work failed in 2" in capsys.readouterr().out
