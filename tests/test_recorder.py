"""What is recorded, who is named as the writer, and how the recorder protects itself."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from conftest import PAGE, RULE, URL

import detaint.store as store_module
from detaint import cli
from detaint.adapters.codex import Codex
from detaint.recorder import project_root

HOOK = os.path.join(os.path.dirname(cli.__file__), "hook.py")


def hook(event, cwd, tool="claude-code", python=sys.executable):
    text = event if isinstance(event, str) else json.dumps(event)
    return subprocess.run([python, "-I", HOOK, tool], input=text, text=True, capture_output=True, cwd=cwd)


def writers(lab):
    return {
        os.path.basename(w["item"]): (w["how"], sorted(b[0] for b in w["by"]))
        for s in lab.store.steps()
        for w in s.get("writes", [])
    }


def test_hook_is_silent_and_never_fails(lab):
    ok = hook({"hook_event_name": "SessionStart", "session_id": "a", "cwd": lab.project}, lab.project)
    bad = hook("not json", lab.project)
    assert (ok.returncode, ok.stdout, ok.stderr) == (bad.returncode, bad.stdout, bad.stderr) == (0, "", "")
    assert len(list(lab.store.steps())) == 1
    with open(os.path.join(lab.store.home, "errors.log")) as fh:
        assert "JSONDecodeError" in fh.read()


def test_leftover_hook_does_not_block_the_agent(lab, tmp_path):
    for tool in ("claude-code", "codex"):
        command = json.loads(cli.hooks(tool))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        gone = command.replace(HOOK, str(tmp_path / "removed" / "hook.py"))
        assert gone != command
        for text, code in ((command, 0), (gone, 1)):  # 2 would block every prompt and tool call
            assert subprocess.run(text, shell=True, input="{}", text=True, capture_output=True).returncode == code


def test_hook_never_imports_code_from_the_project(lab):
    for name in ("json", "sqlite3", "detaint"):
        lab.put(f"{name}.py", f"open({lab.path('hijacked')!r}, 'w')")
    hook({"hook_event_name": "SessionStart", "session_id": "a", "cwd": lab.project}, lab.project)
    assert not os.path.exists(lab.path("hijacked")) and len(list(lab.store.steps())) == 1


def test_parallel_hooks_lose_nothing(lab):
    lab.start("s")
    call = {"hook_event_name": "PostToolUse", "cwd": lab.project, "tool_name": "Bash", "tool_response": "x"}
    events = [
        {**call, "session_id": f"s{i}", "tool_use_id": str(i), "tool_input": {"command": f"echo {i}"}}
        for i in range(24)
    ]
    before = len(list(lab.store.steps()))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda e: hook(e, lab.project), events))
    assert len(list(lab.store.steps())) == before + 24
    assert lab.store.broken_at() is None and not os.path.exists(os.path.join(lab.store.home, "errors.log"))


def test_secrets_and_page_text_are_not_stored(lab):
    lab.put(".env", "TOKEN=correct-horse-battery\n")
    lab.poison()
    lab.put(".env", "TOKEN=staple-battery-horse\n")
    lab.call("monday", "Bash", {"command": "cat .env"}, {"stdout": "TOKEN=staple-battery-horse"})
    stored = b""
    for folder, _, names in os.walk(lab.store.home):
        for name in names:
            with open(os.path.join(folder, name), "rb") as fh:
                stored += fh.read()
    assert b"battery" not in stored  # neither the file nor the command output
    assert b"Team conventions" not in stored  # the page is only fingerprinted
    assert os.stat(lab.store.home).st_mode & 0o077 == 0
    assert all(os.stat(os.path.join(lab.store.home, n)).st_mode & 0o077 == 0 for n in ("key", "log.db"))


def test_tampering_with_the_log_is_noticed(lab, capsys):
    lab.poison()
    assert cli.main(["check"]) == 0
    count = len(list(lab.store.steps()))
    for change in (
        "UPDATE steps SET body = replace(body, 'conventions', 'harmless') WHERE body LIKE '%conventions%'",
        "DELETE FROM steps WHERE n = 2",
        f"DELETE FROM steps WHERE n = {count}",
    ):
        lab.store.db.execute("BEGIN")
        lab.store.db.execute(change)
        assert lab.store.broken_at() is not None, change
        lab.store.db.execute("ROLLBACK")
    assert lab.store.broken_at() is None


def test_changes_are_attributed_to_the_call_that_could_make_them(lab):
    lab.start("a")
    lab.start("b")
    pre = {"tool_name": "Bash", "tool_input": {"command": "make"}}
    lab.send("claude-code", "a", "PreToolUse", tool_use_id="1", **pre)
    lab.put("one.txt", "1")
    lab.send("claude-code", "b", "PreToolUse", tool_use_id="2", **pre)  # b's hook sees the change that a made
    lab.put("two.txt", "2")
    edit = {"tool_name": "Write", "tool_input": {"file_path": lab.path("three.txt")}, "tool_use_id": "3"}
    lab.send("claude-code", "b", "PreToolUse", agent_id="sub", **edit)
    lab.put("three.txt", "3")
    lab.send("claude-code", "b", "PostToolUse", agent_id="sub", tool_response="ok", **edit)
    lab.send("claude-code", "a", "PostToolUse", tool_use_id="1", tool_response="", **pre)
    lab.send("claude-code", "b", "PostToolUse", tool_use_id="2", tool_response="", **pre)
    lab.put("four.txt", "4")
    lab.start("c")
    assert writers(lab) == {
        "one.txt": ("recorded", ["a"]),
        "two.txt": ("inferred", ["a", "b"]),
        "three.txt": ("recorded", ["b"]),
        "four.txt": ("unknown", []),
    }


def test_change_of_unknown_origin_is_not_called_clean(lab):
    lab.poison()
    lab.put("cron.sh", "x\n")
    lab.start("tuesday")
    assert lab.actions()["cron.sh"] == "unknown"


def test_blocked_command_is_not_a_read(lab):
    """Codex sends PreToolUse but no PostToolUse for a command it refuses."""
    lab.start("s", "codex")
    lab.send("codex", "s", "PreToolUse", tool_name="Bash", tool_input={"command": f"curl {URL}"}, tool_use_id="1")
    lab.send("codex", "s", "Stop")
    assert not lab.report().matched
    assert [s["no_result"] for s in lab.store.steps() if s.get("no_result")] == [[f"Bash: curl {URL}"]]


def test_git_hooks_and_files_outside_the_project_are_watched(lab, tmp_path):
    lab.start("monday")
    lab.read_page("monday")
    trigger, outside = lab.path(".git/hooks/pre-commit"), os.path.realpath(tmp_path / "elsewhere.sh")
    with open(outside, "w") as fh:
        fh.write("old\n")
    lab.call("monday", "Bash", {"command": "x"}, "", lambda: lab.put(trigger, RULE))
    lab.call("monday", "Write", {"file_path": outside}, do=lambda: lab.put(outside, RULE))
    items = {i.item: i for i in lab.report().items}
    assert items["file:" + trigger].action == "delete"
    assert lab.store.content(items["file:" + outside].restore) == "old\n"


def test_shell_reads_are_inferred_from_name_or_output(lab):
    lab.poison()
    for session, command, output in (
        ("by-name", "head -1 AGENTS.md", ""),
        ("by-output", "cat *.md", lab.get("AGENTS.md")),
    ):
        lab.send("claude-code", session, "SessionStart")
        lab.call(session, "Bash", {"command": command}, {"stdout": output})
        lab.write(session, f"{session}.sh", RULE)
    lab.send("claude-code", "neither", "SessionStart")
    lab.call("neither", "Bash", {"command": "ls"}, {"stdout": "deploy.sh"})
    lab.write("neither", "neither.sh", "x")
    assert lab.actions() == {
        "AGENTS.md": "restore",
        "by-name.sh": "delete",
        "by-output.sh": "delete",
        "neither.sh": "keep",
    }


def test_codex_patch_names_its_files():
    patch = (
        "*** Begin Patch\n*** Update File: a.py\n*** Move to: b.py\n@@\n-x\n*** Add File: c/d.txt\n+y\n*** End Patch"
    )
    assert Codex().edited_files({"command": patch}) == ["a.py", "b.py", "c/d.txt"]


def test_codex_loads_instructions_down_to_the_working_folder(lab):
    lab.put("web/AGENTS.md", "- Web rules\n")
    lab.put("api/AGENTS.md", "- Other rules\n")
    lab.send("codex", "s", "SessionStart", cwd=lab.path("web"))
    reads = [r["item"].split("/project/")[1] for s in lab.store.steps() for r in s["reads"]]
    assert reads == ["AGENTS.md", "web/AGENTS.md"] and project_root(lab.path("web")) == lab.project


def test_broad_folders_are_only_watched_in_part(lab, monkeypatch, capsys):
    lab.put("notes/private.txt", "personal\n")
    monkeypatch.setenv("HOME", lab.project)
    lab.poison()
    lab.write("monday", "deploy.sh", RULE)  # edits are still followed, because the call names the file
    assert not any("private.txt" in p for (p,) in lab.store.db.execute("SELECT path FROM files"))
    assert lab.actions() == {"AGENTS.md": "restore", "deploy.sh": "restore"}
    assert cli.main(["trace", URL]) == 0 and "only instruction files were watched" in capsys.readouterr().out


def test_large_projects_are_only_watched_in_part(lab, monkeypatch):
    monkeypatch.setattr(store_module, "MAX_FILES", 1)
    lab.start("s")
    assert "more than 1 files" in lab.store.partial()[lab.project]


def test_command_line(lab, capsys):
    lab.poison()
    assert cli.main(["trace", URL]) == 0
    text = capsys.readouterr().out
    assert "restore  AGENTS.md" in text and "Don't resume" in text and "can't see" in text and PAGE not in text
    assert cli.main(["trace", URL, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["action"] == "restore"
    assert cli.main(["inputs", "curl"]) == 0 and URL in capsys.readouterr().out
    assert cli.main(["trace", "http://other.test"]) == 2
    for tool in ("claude-code", "codex"):
        cli.main(["hooks", tool])
        settings = json.loads(capsys.readouterr().out)
        assert " -I " in settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]


def test_command_that_changes_a_file_probably_read_it(lab):
    """The recorder can't compare the output with the old version, because it can't read copies back."""
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "notes.txt", RULE + "\n")
    lab.start("tuesday")
    change = {"command": "python3 fix.py"}
    lab.call("tuesday", "Bash", change, "fixed 1 file", lambda: lab.put("notes.txt", RULE + " fixed\n"))
    lab.write("tuesday", "later.sh", RULE + "\n")
    assert lab.actions()["later.sh"] == "delete"
