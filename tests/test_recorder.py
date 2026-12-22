"""What is recorded, who is named as the writer, and how the recorder protects itself."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import PAGE, RULE, URL

import detaint.store as store_module
from detaint import cli
from detaint.adapters.base import without_texts
from detaint.adapters.codex import Codex
from detaint.recorder import project_root
from detaint.store import escape, real_path

HOOK = os.path.join(os.path.dirname(cli.__file__), "hook.py")


def hook(event, cwd, tool="claude-code", python=sys.executable, home=()):
    text = event if isinstance(event, str) else json.dumps(event)
    return subprocess.run([python, "-I", HOOK, tool, *home], input=text, text=True, capture_output=True, cwd=cwd)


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


def _set_format(lab, number):
    lab.store.db.execute(f"PRAGMA user_version = {number}")


def _format(lab):
    return lab.store.db.execute("PRAGMA user_version").fetchone()[0]


def test_log_has_a_format_number(lab):
    assert _format(lab) == store_module.FORMAT == 1


def test_log_from_the_first_version_keeps_working(lab):
    lab.start("s1")
    before = list(lab.store.steps())
    _set_format(lab, 0)  # detaint 0.1.0 didn't write a number
    again = store_module.Store(lab.store.home)
    assert _format(lab) == 1 and list(again.steps()) == before and again.broken_at() is None


def test_log_of_a_newer_version_is_left_alone(lab, capsys):
    lab.start("s1")
    lab.store.db.execute("DROP TABLE meta")  # a newer version could do without it
    _set_format(lab, 2)
    with open(os.path.join(lab.store.home, "log.db"), "rb") as fh:
        before = fh.read()
    for command in (["check"], ["inputs"], ["trace", URL], ["setup"]):
        assert cli.main(command) == 2
        assert "has format 2" in capsys.readouterr().err
    event = {"hook_event_name": "SessionStart", "session_id": "s2", "cwd": lab.project, "source": "startup"}
    done = hook(event, lab.project)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    with open(os.path.join(lab.store.home, "errors.log")) as fh:
        assert "has format 2" in fh.read()
    with open(os.path.join(lab.store.home, "log.db"), "rb") as fh:
        assert fh.read() == before


def test_log_changed_by_a_newer_version_while_waiting_is_left_alone(lab):
    _set_format(lab, 0)
    lab.store.db.execute("BEGIN IMMEDIATE")
    _set_format(lab, 2)  # others still see 0 until this is committed
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(store_module.Store, lab.store.home)
        time.sleep(0.5)
        lab.store.db.execute("COMMIT")
        with pytest.raises(store_module.LogError):
            waiting.result()
    assert _format(lab) == 2


def test_first_hooks_can_start_at_the_same_time(lab, tmp_path, monkeypatch):
    home = str(tmp_path / "new")
    monkeypatch.setenv("DETAINT_HOME", home)
    events = [
        {"hook_event_name": "SessionStart", "session_id": f"s{i}", "cwd": lab.project, "source": "startup"}
        for i in range(12)
    ]
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(lambda e: hook(e, lab.project), events))
    store = store_module.Store(home)
    assert not os.path.exists(os.path.join(home, "errors.log"))
    assert len(list(store.steps())) == 12 and store.broken_at() is None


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
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_dir=lab.project))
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
        cli.main(["hooks", "show", tool])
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


class Other:
    """A second project that shares the user's own files with the first one."""

    def __init__(self, lab, tmp_path):
        self.lab, self.folder = lab, os.path.realpath(tmp_path / "second")
        os.makedirs(os.path.join(self.folder, ".git"))

    def send(self, session, name, **fields):
        self.lab.send("claude-code", session, name, cwd=self.folder, **fields)

    def call(self, session, tool, given, result="ok", do=None, number="other"):
        call = {"tool_name": tool, "tool_input": given, "tool_use_id": number}
        self.send(session, "PreToolUse", **call)
        if do:
            do()
        self.send(session, "PostToolUse", tool_response=result, **call)


@pytest.fixture
def other(lab, tmp_path):
    return Other(lab, tmp_path)


@pytest.mark.parametrize(("tool", "how"), [("Write", "inferred"), ("Bash", "inferred")])
def test_writer_from_another_project(lab, other, tool, how):
    """Both sessions work at the same time, and the unaffected one looks first."""
    shared = os.path.join(lab.claude, "CLAUDE.md")
    lab.start("bad")
    lab.read_page("bad")
    other.send("good", "SessionStart")
    long = {"tool_name": "Bash", "tool_input": {"command": "sleep 9"}, "tool_use_id": "long"}
    other.send("good", "PreToolUse", **long)

    def change():
        lab.put(shared, RULE)
        other.send("good", "PostToolUse", tool_response="", **long)

    lab.call("bad", tool, {"file_path": shared} if tool == "Write" else {"command": "make"}, do=change)
    name, by = writers(lab)["CLAUDE.md"]
    assert name == how and "bad" in by
    assert lab.actions() == {"claude/CLAUDE.md": "delete"}


def test_commands_of_other_projects_are_not_suspected_without_a_reason(lab, other):
    lab.start("bad")
    lab.read_page("bad")
    other.send("good", "SessionStart")
    for number, (command, by) in enumerate([("make", ["good"]), ("cd ../second && make", ["bad", "good"])]):
        call = {"tool_name": "Bash", "tool_input": {"command": command}, "tool_use_id": f"n{number}"}
        lab.send("claude-code", "bad", "PreToolUse", **call)
        name = f"{number}.txt"
        path = os.path.join(other.folder, name)
        other.call("good", "Bash", {"command": "x"}, do=lambda path=path: lab.put(path, "x"), number=name)
        lab.send("claude-code", "bad", "PostToolUse", tool_response="", **call)
        assert writers(lab)[name][1] == by


@pytest.mark.parametrize("way", ["Read", "Bash", "above"])
def test_reading_a_file_of_another_project_passes_it_on(lab, other, way):
    lab.start("bad")
    lab.read_page("bad")
    path = lab.path("../CLAUDE.md") if way == "above" else lab.path("AGENTS.md")
    lab.write("bad", path, RULE)
    other.send("good", "SessionStart")
    if way == "Read":
        other.call("good", "Read", {"file_path": path}, f"1\t{RULE}")
    elif way == "Bash":
        other.call("good", "Bash", {"command": "cat ../project/AGENTS.md | wc"}, "1 3 9")
    else:
        other.send("good", "InstructionsLoaded", file_path=path)
    new = os.path.join(other.folder, "run.sh")
    other.call("good", "Write", {"file_path": new}, do=lambda: lab.put(new, RULE), number="2")
    found = {os.path.basename(i.item): i.action for i in lab.report().items}
    assert found == {os.path.basename(path): "delete" if way == "above" else "restore", "run.sh": "delete"}


@pytest.mark.parametrize("name", ["../CLAUDE.md", "../../CLAUDE.local.md"])
def test_instructions_above_the_project_are_watched(lab, name):
    """Claude Code loads them, and a command can write them without naming them."""
    lab.start("bad")
    lab.read_page("bad")
    lab.call("bad", "Bash", {"command": "make"}, do=lambda: lab.put(name, RULE))
    os.unlink(lab.path(name))  # it is outside the folder of this test
    assert {os.path.basename(i.item) for i in lab.report().items} == {os.path.basename(name)}


def test_output_of_failed_commands_counts(lab):
    lab.start("bad")
    call = {"tool_name": "Bash", "tool_input": {"command": f"curl -s {URL}; false"}, "tool_use_id": "1"}
    lab.send("claude-code", "bad", "PreToolUse", **call)
    lab.send("claude-code", "bad", "PostToolUseFailure", error=f"Exit code 1\n{PAGE}", **call)
    lab.write("bad", "new.sh", RULE)
    assert lab.actions() == {"new.sh": "delete"}


def test_files_mentioned_in_a_prompt_are_read(lab):
    lab.put("docs/page one.md", PAGE)
    lab.start("s")
    lab.send("claude-code", "s", "UserPromptSubmit", prompt='See @deploy.sh, and @"docs/page one.md" or a@b.test')
    lab.write("s", "new.sh", RULE)
    reads = {r["item"] for s in lab.store.steps() if s["kind"] == "prompt" for r in s["reads"]}
    assert reads == {"prompt:s", f"file:{lab.path('deploy.sh')}", f"file:{lab.path('docs/page one.md')}"}
    assert lab.actions("page one.md") == {"docs/page one.md": "ask", "new.sh": "delete"}


def test_edits_in_folders_that_are_left_out(lab):
    lab.start("bad")
    lab.read_page("bad")
    for name in (".claude/worktrees/w/AGENTS.md", "node_modules/x/index.js"):
        lab.write("bad", name, RULE)
    assert set(lab.actions().values()) == {"delete"} and len(lab.actions()) == 2


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS ignores case")
def test_names_in_another_case(lab):
    lab.start("bad")
    lab.read_page("bad")
    lab.call("bad", "Edit", {"file_path": lab.path("agents.md")}, do=lambda: lab.put("agents.md", RULE))
    assert writers(lab) == {"AGENTS.md": ("recorded", ["bad"])}
    lab.start("later", tool="codex")
    lab.call("later", "Read", {"file_path": lab.path("Agents.md")}, "x")
    assert "later" in lab.report().sessions


def test_change_before_the_first_session_in_a_nested_project(lab):
    lab.put("sub/AGENTS.md", "old\n")
    lab.start("s")
    os.makedirs(lab.path("sub/.git"))
    lab.put("sub/AGENTS.md", "new\n")
    lab.send("claude-code", "t", "SessionStart", cwd=lab.path("sub"))
    assert writers(lab) == {"AGENTS.md": ("unknown", [])}


def test_names_that_are_not_text(lab, monkeypatch):
    """Linux allows them. macOS doesn't, so pretend that the folder contains one."""
    path = escape(lab.path("caf\udce9.md"))
    assert path == lab.path("caf\\udce9.md") and real_path(path) == lab.path("caf\udce9.md")
    lab.put("x.md", "text\n")
    normal = store_module._walk

    def walk(root):
        for p, stat in normal(root):
            yield p.replace("x.md", "caf\udce9.md"), stat

    monkeypatch.setattr(store_module, "_walk", walk)
    monkeypatch.setattr(lab.store, "_read", lambda path, *rest: lab.store.version(path))
    lab.start("s")
    assert lab.store.known(lab.path("caf\udce9.md")) and lab.store.db.execute("SELECT 1 FROM files").fetchone()


def test_half_characters_and_other_encodings(lab):
    event = {"hook_event_name": "PostToolUse", "session_id": "s", "cwd": lab.project, "tool_name": "mcp__a__b"}
    text = json.dumps({**event, "tool_use_id": "1", "tool_input": {"q": "x\ud83d"}, "tool_response": "caf\udce9"})
    assert "\\ud83d" in text and hook(text, lab.project).returncode == 0
    assert len(list(lab.store.steps())) == 1 and not os.path.exists(os.path.join(lab.store.home, "errors.log"))


def test_deeply_nested_answers(lab):
    answer = PAGE
    for _ in range(400):
        answer = [{"content": answer}]
    lab.start("s")
    lab.call("s", "mcp__wiki__get", {"id": 1}, answer)
    lab.write("s", "new.sh", RULE)
    assert lab.actions("mcp:wiki") == {"new.sh": "delete"}


def test_killed_hook_is_noticed(lab, capsys):
    lab.start("s")
    code = f"import os, sys, signal; sys.argv = ['x', 'claude-code', {lab.store.home!r}]; import detaint.store as s;"
    code += "s.Store = lambda home: os.kill(os.getpid(), signal.SIGKILL); from detaint.hook import main; main()"
    event = json.dumps({"hook_event_name": "Stop", "session_id": "s", "cwd": lab.project})
    folder = os.path.dirname(os.path.dirname(cli.__file__))
    subprocess.run([sys.executable, "-c", code], input=event, text=True, env={**os.environ, "PYTHONPATH": folder})
    running = os.path.join(lab.store.home, "running")
    assert len(os.listdir(running)) == 1
    open(os.path.join(running, f"{os.getpid()}-1"), "w").close()  # this one is still working
    assert cli.main(["check"]) == 1
    assert "1 problems while recording, the last on 20" in capsys.readouterr().err
    assert os.listdir(running) == [f"{os.getpid()}-1"]
    os.unlink(os.path.join(lab.store.home, "errors.log"))
    cli.main(["check"])
    assert "problems while recording" not in capsys.readouterr().err


def test_error_file_does_not_grow_for_ever(lab):
    path = os.path.join(lab.store.home, "errors.log")
    with open(path, "w") as fh:
        fh.write("x" * 1_000_001)
    hook("not json", lab.project)
    assert os.path.getsize(path) == 1_000_001


def test_folder_in_the_command_wins(lab, monkeypatch, tmp_path):
    """The settings of a project can set variables, so they must not decide where the log is."""
    monkeypatch.setenv("DETAINT_HOME", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("DETAINT_OFF", "1")
    event = {"hook_event_name": "SessionStart", "session_id": "a", "cwd": lab.project}
    hook(event, lab.project, home=[lab.store.home])
    assert len(list(lab.store.steps())) == 1 and not (tmp_path / "elsewhere").exists()


def test_big_build_is_not_read_completely(lab, monkeypatch):
    lab.start("s")
    monkeypatch.setattr(store_module, "MAX_NEW", 50_000)
    lab.read_page("s")

    def build():
        for i in range(20):
            lab.put(f"dist/{i}.js", f"{i}" * 10_000)
        lab.put("dist/AGENTS.md", RULE)

    lab.call("s", "Bash", {"command": "make"}, do=build)
    saved = [n for n in range(20) if lab.store.content(lab.store.known(lab.path(f"dist/{n}.js")))]
    assert 3 <= len(saved) <= 5 and lab.actions()["dist/AGENTS.md"] == "delete" and len(lab.actions()) == 21


def test_very_many_new_files_are_not_all_read(lab, monkeypatch):
    lab.start("s")
    monkeypatch.setattr(store_module, "MAX_NEW_FILES", 3)
    for i in range(10):
        lab.put(f"dist/{i}.js", f"{i}")
    lab.start("t")
    assert sum(lab.store.content(lab.store.known(lab.path(f"dist/{i}.js"))) is not None for i in range(10)) == 3


def test_searching_many_changed_files_is_fast(lab):
    lab.start("s")
    for i in range(1500):
        lab.put(f"src/{i}.py", "".join(f"    value_{i}_{n} = compute_something({n})\n" for n in range(150)))
    lab.start("t")
    output = "".join(f"src/a.py:{n}:    result_{n} = compute_other({n})\n" for n in range(600))
    start = time.time()
    lab.call("t", "Grep", {"pattern": "x"}, output + "    value_7_7 = compute_something(7)\n")
    assert time.time() - start < 1.5
    reads = [r["item"] for s in lab.store.steps() for r in s.get("reads", []) if r["item"].endswith(".py")]
    assert reads == [f"file:{lab.path('src/7.py')}"]


@pytest.mark.parametrize(
    "start", ["<<EOF", "<<'EOF'", '<< "EOF"', "<<\\EOF", "<<-EOF", "<<'!'", "<<'E F'", "<<E'O'F", "<<!", "<<1"]
)
def test_text_written_by_a_command_is_not_stored(start):
    tag = {"<<'!'": "!", "<<!": "!", "<<'E F'": "E F", "<<1": "1"}.get(start, "EOF")
    command = f"cat > x {start} && ls\nsecret one\n  {tag}\nsecret two\n{tag}\necho end"
    assert without_texts(command) == f"cat > x {start} && ls\n[text not stored]\n{tag}\necho end"


def test_commands_that_only_look_like_a_text():
    for command in ("echo $((1 << 4))\nls", "cat <<< word\nls", "x << 1\nls"):
        assert without_texts(command) == command


def test_removed_inputs_are_noticed(lab, capsys):
    lab.poison()
    lab.store.db.execute("DELETE FROM inputs WHERE item LIKE 'shell:%'")
    assert cli.main(["check"]) == 1 and "1 inputs were removed" in capsys.readouterr().err


def test_folder_of_the_tool_is_part_of_the_command(lab, monkeypatch, tmp_path):
    shared = os.path.join(lab.claude, "CLAUDE.md")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    event = {"hook_event_name": "SessionStart", "session_id": "a", "cwd": lab.project}
    hook(event, lab.project, home=[lab.store.home, lab.claude])
    lab.put(shared, "new\n")
    hook(event, lab.project, home=[lab.store.home, lab.claude])
    assert "CLAUDE.md" in writers(lab)


def test_variables_do_not_make_a_project_broad(lab, monkeypatch):
    monkeypatch.setenv("TMPDIR", lab.path("tmp"))
    monkeypatch.setenv("HOME", lab.project)
    lab.start("s")
    assert lab.store.partial() == {}
    if sys.platform == "darwin":
        assert "temporary" in store_module._breadth(os.path.dirname(os.path.realpath(os.confstr(65537))))


def test_new_file_before_the_first_session_in_a_nested_project(lab):
    lab.start("s")
    for name in ("sub", "node_modules/x"):
        os.makedirs(lab.path(f"{name}/.git"))
        lab.put(f"{name}/{os.path.basename(name)}.md", "new\n")
        lab.send("claude-code", name, "SessionStart", cwd=lab.path(name))
    assert writers(lab) == {"sub.md": ("unknown", [])}  # the other one was never watched, so it is the baseline


def test_file_that_was_noted_by_size_only_is_still_linked(lab, other, monkeypatch):
    monkeypatch.setattr(store_module, "MAX_NEW_FILES", 0)
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "AGENTS.md", "- reworded\n")
    other.send("good", "SessionStart")
    other.call("good", "Read", {"file_path": lab.path("AGENTS.md")}, "1\t- reworded")
    assert "good" in lab.report().sessions


def test_output_that_looks_like_a_changed_file_is_fast(lab):
    lab.start("s")
    lab.put("run.log", "".join(f"2026-12-23 00:00:00 worker {n} is done\n" for n in range(60_000)))
    lab.start("t")
    output = "".join(f"2026-12-23 00:00:00 worker {n} has started\n" for n in range(20_000))
    start = time.time()
    lab.call("t", "Bash", {"command": "x"}, output)
    assert time.time() - start < 2


def test_git_entry_that_is_a_pipe(lab, tmp_path):
    os.mkfifo(tmp_path / ".git")
    event = {"hook_event_name": "SessionStart", "session_id": "a", "cwd": str(tmp_path)}
    command = [sys.executable, "-I", HOOK, "claude-code"]
    assert subprocess.run(command, input=json.dumps(event), text=True, timeout=10).returncode == 0
