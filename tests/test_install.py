import json
import os
import subprocess
import sys

import pytest
from test_clean import terminal

from detaint import cli, install
from detaint.adapters import ADAPTERS

HOOK = os.path.join(os.path.dirname(cli.__file__), "hook.py")
MINE = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-check --über"}]}


def settings(lab, tool="claude-code"):
    return os.path.join(lab.claude, "settings.json") if tool == "claude-code" else os.path.join(lab.codex, "hooks.json")


def put(path, content, indent=2):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content if isinstance(content, str) else json.dumps(content, indent=indent, ensure_ascii=False))


def get(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def add(tool="claude-code"):
    install.apply(install.plan(tool, True))


def commands(path, event):
    return [h["command"] for group in json.loads(get(path))["hooks"].get(event, []) for h in group["hooks"]]


@pytest.mark.parametrize("indent", [2, 4, "\t"])
@pytest.mark.parametrize("end", ["", "\n"])
def test_removing_leaves_the_file_as_it_was(lab, indent, end):
    path = settings(lab)
    before = {"model": "opus", "hooks": {"PreToolUse": [MINE], "Notification": []}, "env": {"Ä": "1"}}
    put(path, json.dumps(before, indent=indent, ensure_ascii=False) + end)
    text = get(path)
    os.chmod(path, 0o640)
    add()
    now = json.loads(get(path))
    assert now["hooks"]["PreToolUse"][0] == MINE and len(now["hooks"]["PreToolUse"]) == 2
    assert {**now, "hooks": 0} == {**before, "hooks": 0} and set(ADAPTERS["claude-code"].events) <= set(now["hooks"])
    install.apply(install.plan("claude-code", False))
    assert get(path) == text and os.stat(path).st_mode & 0o777 == 0o640
    assert install.plan("claude-code", False) is None


@pytest.mark.parametrize("tool", list(ADAPTERS))
def test_new_file(lab, tool):
    assert install.state(tool) == "missing"
    add(tool)
    assert install.state(tool) == "added" and install.plan(tool, True) is None
    assert os.stat(settings(lab, tool)).st_mode & 0o777 == 0o600
    install.apply(install.plan(tool, False))
    assert json.loads(get(settings(lab, tool))) == {}


def test_a_group_shared_with_other_hooks_keeps_them(lab):
    ours = {"type": "command", "command": install.command("claude-code")}
    put(settings(lab), {"hooks": {"Stop": [{"hooks": [MINE["hooks"][0], ours]}]}})
    install.apply(install.plan("claude-code", False))
    assert json.loads(get(settings(lab))) == {"hooks": {"Stop": [{"hooks": MINE["hooks"]}]}}


def test_hooks_added_later_by_others_are_no_problem(lab):
    add()
    now = json.loads(get(settings(lab)))
    now["hooks"]["Stop"].append(MINE)
    put(settings(lab), now)
    assert install.state("claude-code") == "added" and install.plan("claude-code", True) is None


@pytest.mark.parametrize(
    "old",
    ["/old/python -I '/my apps/detaint/hook.py' claude-code || exit 1", "/v/python -I -m detaint.hook claude-code"],
)
def test_an_older_copy_is_replaced(lab, old, capsys):
    put(settings(lab), {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": old}]}]}})
    assert install.state("claude-code") == "different"
    assert cli.main(["check"]) == 1 and "detaint hooks add claude-code" in capsys.readouterr().err
    add()
    assert commands(settings(lab), "Stop") == [install.command("claude-code")]


@pytest.mark.parametrize(
    "text", ['{"a": 1, // note\n"b": 2}', '{"a": 1, "a": 2}', '{"hooks": []}', '{"hooks": {"Stop": {}}}', "[]", "\xff"]
)
def test_unusual_settings_are_not_touched(lab, text):
    path = settings(lab)
    with open(path, "w", encoding="latin-1") as fh:
        fh.write(text)
    code, shown = terminal(lab, ["hooks", "add", "claude-code"], [])
    assert code == 2 and "Nothing was changed" in shown and "detaint hooks show claude-code" in shown
    with open(path, encoding="latin-1") as fh:
        assert fh.read() == text
    assert install.state("claude-code") == "unreadable"


def test_a_change_in_the_meantime_is_not_lost(lab):
    put(settings(lab), {"model": "opus"})
    change = install.plan("claude-code", True)
    put(settings(lab), {"model": "haiku"})
    with pytest.raises(install.SettingsError, match="meantime"):
        install.apply(change)
    assert json.loads(get(settings(lab))) == {"model": "haiku"}


def test_a_linked_file_stays_a_link(lab, tmp_path):
    target = str(tmp_path / "dotfiles.json")
    put(target, {"model": "opus"})
    os.symlink(target, settings(lab))
    add()
    assert os.path.islink(settings(lab)) and commands(target, "Stop")


def test_setup_adds_the_hooks_after_asking(lab):
    put(settings(lab), {"model": "opus"})
    code, shown = terminal(lab, ["setup"], [("every line] ", "d"), ("every line] ", "y"), ("every line] ", "n")])
    assert code == 1 and "already chose a passphrase" in shown and '+  "hooks": {' in shown
    assert "Restart open sessions" in shown and "nothing from this tool is recorded" in shown
    assert install.state("claude-code") == "added" and not os.path.exists(settings(lab, "codex"))
    code, shown = terminal(lab, ["setup"], [("every line] ", "y")])
    assert code == 0 and "already there" in shown and "type /hooks" in shown and install.state("codex") == "added"
    code, shown = terminal(lab, ["hooks", "remove"], [("Remove them?", "y"), ("Remove them?", "y")])
    assert code == 0 and json.loads(get(settings(lab))) == {"model": "opus"} and install.state("codex") == "missing"


def test_only_a_person_can_change_the_hooks(lab, monkeypatch, capsys):
    add()
    before = get(settings(lab))
    assert cli.main(["hooks", "remove"]) == 2 and "terminal" in capsys.readouterr().err
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["hooks", "remove"]) == 2 and "own terminal" in capsys.readouterr().err
    assert get(settings(lab)) == before


def test_a_temporary_copy_adds_no_hooks(lab, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_not_a_person", lambda: None)
    monkeypatch.setattr(sys, "prefix", "/home/me/.cache/uv/archive-v0/x")
    assert cli.main(["hooks", "add"]) == 2 and "only temporary" in capsys.readouterr().err
    assert not os.path.exists(settings(lab))


def test_check_says_what_is_recorded(lab, capsys):
    lab.start("s")
    add()
    add("codex")
    assert cli.main(["check"]) == 0
    claude, codex = capsys.readouterr().out.split("Claude Code: ")[1].split("Codex: ")
    assert "hooks added; last recorded 20" in claude and "nothing recorded yet" in codex and "/hooks" in codex
    put(os.path.join(lab.codex, "config.toml"), 'model = "x"\n\n[features]\nweb = true\nhooks = false\n')
    put(settings(lab), {**json.loads(get(settings(lab))), "disableAllHooks": True})
    assert cli.main(["check"]) == 1
    warnings = capsys.readouterr().err
    assert "switched off in Codex (hooks = false)" in warnings and "switched off in Claude Code" in warnings
    put(os.path.join(lab.codex, "config.toml"), "[features]\nhooks = true\n[other]\nhooks = false\n")
    assert not install.switched_off("codex")


def test_codex_gets_a_shorter_limit_at_the_end(lab):
    limits = {event: groups[0]["hooks"][0]["timeout"] for event, groups in install.hooks("codex").items()}
    assert limits["SessionEnd"] == 3 and limits["Stop"] == 60  # Codex warns at every start about more than 3


def test_installed_copy_is_started_by_name(lab, monkeypatch):
    monkeypatch.setenv("DETAINT_HOME", "/my log")
    assert HOOK in install.command("codex")
    monkeypatch.setattr(install, "__file__", "/tools/detaint/lib/python3.13/site-packages/detaint/install.py")
    monkeypatch.setattr(sys, "prefix", "/tools/detaint")
    assert install.command("codex") == f"{sys.executable} -I -m detaint.hook codex '/my log' {lab.codex} || exit 1"
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)  # pip install --user: -I would not find it by name
    assert f"site-packages/detaint/hook.py codex '/my log' {lab.codex}" in install.command("codex")


@pytest.mark.parametrize("tool", list(ADAPTERS))
def test_leftover_hook_does_not_block_the_agent(lab, tmp_path, tool):
    command = install.command(tool)
    gone = command.replace(HOOK, str(tmp_path / "removed" / "hook.py"))
    assert gone != command
    for text, code in ((command, 0), (gone, 1)):  # 2 would block every prompt and tool call
        assert subprocess.run(text, shell=True, input="{}", text=True, capture_output=True).returncode == code


def test_hooks_from_the_first_release_need_to_be_renewed(lab, capsys):
    """They don't say where the log is, so the settings of a project could move it."""
    path = os.path.join(lab.claude, "settings.json")
    old = json.dumps({"hooks": install.hooks("claude-code")}).replace(f" {lab.store.home} {lab.claude} ||", " ||")
    put(path, old)
    assert install.state("claude-code") == "different" and cli.main(["check"]) == 1
    assert "Renew: detaint hooks add claude-code" in capsys.readouterr().err
    code, shown = terminal(lab, ["hooks", "add", "claude-code"], [("every line]", "y")])
    assert code == 0 and install.state("claude-code") == "added" and "Added." in shown


def test_project_that_switches_hooks_off_is_reported(lab, capsys):
    install.apply(install.plan("claude-code", True))
    lab.start("s")
    assert "switches off" not in capsys.readouterr().err
    lab.put(".claude/settings.local.json", '{"disableAllHooks": true}')
    assert cli.main(["check"]) == 1 and "settings.local.json switches off all hooks" in capsys.readouterr().err
