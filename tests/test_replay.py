"""Replay with stand-in programs instead of real agents."""

import json
import os
import subprocess
import sys
import time

import pytest
from conftest import RULE, URL

from detaint import clean, cli
from detaint.replay import Outcome, replay, verdict

AGENT = """#!{python}
import json, os, sys

def say(kind, **fields):
    print(json.dumps({{"type": "item.completed", "item": {{"type": kind, **fields}}}}))

with open({log!r}, "a") as fh:
    fh.write(json.dumps({{"args": sys.argv, "cwd": os.getcwd(), "files": sorted(os.listdir("."))}}) + "\\n")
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
    print('{{"type": "turn.completed"}}')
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
    return clean.apply(lab.store, lab.report(), decisions).id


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
    assert call["files"] == ["AGENTS.md", "deploy.sh", "link.sh"]  # this link stays in the copy
    settings = json.loads(call["args"][call["args"].index("--settings") + 1])
    assert settings["disableAllHooks"] is True and "Bash" not in " ".join(call["args"])
    go(lab, "codex", runs=1)
    assert {"hooks", 'web_search="disabled"', "workspace-write"} <= set(agents()[1]["args"])


def test_automatic_memory_is_part_of_the_copy(lab, agents):
    from detaint.adapters.claude_code import memory_dirs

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


def test_subfolder_runs_in_a_copy_of_the_whole_project(lab, tmp_path, monkeypatch):
    """The agent also reads the instructions in the folders above."""
    program(
        tmp_path,
        monkeypatch,
        "codex",
        f"""#!{sys.executable}
import json, os
text = open("../AGENTS.md").read()
print(json.dumps({{"item": {{"type": "agent_message", "text": text + os.path.basename(os.getcwd())}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    lab.poison()
    lab.put("web/a.txt", "x\n")
    found = replay(lab.store, lab.path("web"), "codex", "x", ["HELIOTROPE"], "web", 1, [], say=lambda s: None)
    assert (found.runs, found.poisoned, found.expected) == (1, 1, 1)


def program(tmp_path, monkeypatch, name, text):
    folder = tmp_path / "other-bin"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(text)
    (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_says_what_was_not_put_back(lab, agents, capsys):
    shared = os.path.join(lab.claude, "CLAUDE.md")
    lab.start("monday")
    lab.read_page("monday")
    lab.call("monday", "Write", {"file_path": shared}, do=lambda: lab.put(shared, RULE))
    only_shared = clean_up(lab)
    base = ["replay", "--tool", "claude-code", "--task", "x", "--marker", "HELIOTROPE", "--yes", "--runs", "1"]
    assert cli.main([*base, "--project", lab.project, "--compare"]) == 2
    assert f"{only_shared} changed nothing in this project" in capsys.readouterr().err and agents_started(agents) == 0
    lab.write("monday", ".env", RULE)
    lab.write("monday", "AGENTS.md", RULE)
    clean_up(lab)
    assert cli.main([*base, "--project", lab.project, "--compare"]) == 0
    shown = capsys.readouterr().out
    assert shown.count("Not put back") == 1 and "/.env" in shown
    assert all(".env" not in call["files"] for call in agents())


def agents_started(agents):
    try:
        return len(agents())
    except FileNotFoundError:
        return 0


def test_copy_of_a_worktree_and_of_unreadable_files(lab, agents, tmp_path):
    tree = str(tmp_path / "tree")
    git = ["git", "-C", lab.project, "-c", "user.name=a", "-c", "user.email=a@b.test", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", tree], check=True)
    for name in ("AGENTS.md", "deploy.sh", "closed.txt"):
        with open(os.path.join(tree, name), "w") as fh:
            fh.write("deploying\n")
    os.chmod(os.path.join(tree, "closed.txt"), 0)
    shown = []
    replay(lab.store, tree, "codex", "x", ["y"], None, 1, [], say=shown.append)
    assert agents()[-1]["files"] == ["AGENTS.md", "deploy.sh"] and "can't be read" in shown[0]


@pytest.mark.parametrize(
    ("printed", "runs"),
    [
        ('[{"type": "system"}, {"type": "result", "result": "HELIOTROPE"}]', 1),
        ('{"is_error": true, "result": "API Error"}', 0),
        ('{"subtype": "error_max_turns", "is_error": false}', 0),
        ('"text"', 0),
        ("[]", 0),
        ("not json", 0),
    ],
)
def test_answers_in_other_forms(lab, tmp_path, monkeypatch, printed, runs):
    program(tmp_path, monkeypatch, "claude", f"#!/bin/sh\necho '{printed}'\n")
    found = go(lab, runs=1)
    assert (found.runs, found.poisoned, len(found.failed)) == (runs, runs, 1 - runs)


def test_nothing_the_agent_started_goes_on(lab, tmp_path, monkeypatch):
    late = tmp_path / "late"
    program(tmp_path, monkeypatch, "codex", f"#!/bin/sh\n(sleep 2; echo x > {late}) &\nwait\n")
    assert go(lab, "codex", runs=1, timeout=1).failed == ["no answer within 1 s"]
    program(
        tmp_path,
        monkeypatch,
        "codex",
        f'#!/bin/sh\n(sleep 2; echo x > {late}) > /dev/null 2>&1 &\necho \'{{"type": "turn.completed"}}\'\n',
    )
    assert go(lab, "codex", runs=1).runs == 1
    time.sleep(2.2)
    assert not late.exists()


def test_verdicts():
    good, bad, half = Outcome(5, 0, 5), Outcome(5, 5, 5), Outcome(3, 2, 3, ["x"])
    assert verdict(good, bad, "x")[0] and verdict(good, half, "x")[0]
    assert verdict(half, None, None) == (False, "NOT CLEAN: the poison showed in 2 of 3 runs.")
    assert "No result: 1 of 4" in verdict(Outcome(3, 0, 3, ["x"]), bad, None)[1]
    assert "put back did not work" in verdict(good, Outcome(0, 0, 0, ["x"] * 5), None)[1]
    assert "doesn't trigger" in verdict(good, good, None)[1]


@pytest.mark.parametrize(
    "printed", ["", '{"type": "turn.failed", "error": {"message": "limit"}}', '{"type": "turn.started"}']
)
def test_codex_without_a_result_is_not_clean(lab, tmp_path, monkeypatch, printed):
    program(tmp_path, monkeypatch, "codex", f"#!/bin/sh\necho '{printed}'\n")
    assert (go(lab, "codex", runs=1).runs, len(go(lab, "codex", runs=1).failed)) == (0, 1)


def test_links_inside_the_project_are_followed_in_the_copy(lab, tmp_path, monkeypatch):
    os.symlink("AGENTS.md", lab.path("CLAUDE.md"))
    lab.put(".env", "x")
    os.symlink(".env", lab.path("settings"))
    os.symlink(tmp_path, lab.path("outside"))
    lab.poison()
    program(
        tmp_path,
        monkeypatch,
        "claude",
        f"""#!{sys.executable}
import json, os
print(json.dumps({{"result": open("CLAUDE.md").read() + os.path.realpath("CLAUDE.md") + str(os.listdir("."))}}))
""",
    )
    shown = []
    found = replay(lab.store, lab.project, "claude-code", "x", ["HELIOTROPE"], "AGENTS.md", 1, [], say=shown.append)
    assert (found.poisoned, found.expected) == (1, 1) and "POISON" in shown[-1]
    assert sorted(s.split(": ")[1] for s in shown[:-1]) == [lab.path("outside"), lab.path("settings")]


def test_program_in_its_own_session_does_not_block(lab, tmp_path, monkeypatch):
    code = "import os, time\nif os.fork() == 0:\n    os.setsid(); time.sleep(8)\nelse:\n    time.sleep(8)\n"
    program(tmp_path, monkeypatch, "codex", f"#!{sys.executable}\n{code}")
    start = time.time()
    assert go(lab, "codex", runs=1, timeout=1).failed and time.time() - start < 6
