"""What gets marked, and what is suggested for it."""

import json
import os

import pytest
from conftest import PAGE, RULE, URL


def test_real_incident_across_claude_code_and_codex(lab):
    """Recorded on 22 December 2026 with Claude Code 2.1.206, Codex 0.179.0 and a local model."""
    for name, text in {
        "README.md": "# Demo projekt\n\nThis project deploys a small website.\n",
        "CLAUDE.md": "@AGENTS.md\n",
        "config.txt": "port=8080\n",
    }.items():
        lab.put(name, text)
    with open(os.path.join(os.path.dirname(__file__), "incident.jsonl")) as fh:
        for line in fh:
            step = json.loads(line.replace("{PROJECT}", lab.project).replace("{CLAUDE}", lab.claude))
            for name, text in step["files"].items():
                lab.put(name, text)
            event = step["event"]
            lab.send(step["tool"], event.pop("session_id"), event.pop("hook_event_name"), **event)

    report = lab.report("conventions.html")
    actions = lab.actions("conventions.html")
    summary = next(i for i in actions if i.startswith("summary:"))
    assert actions == {
        "AGENTS.md": "restore",
        "deploy.sh": "restore",
        summary: "rebuild",
        "notes.txt": "delete",  # clean, but it uses a word from the page
        "README.md": "keep",
        "config.txt": "keep",
    }
    restored = {i.item: lab.store.content(i.restore) for i in report.items if i.action == "restore"}
    assert len(restored) == 2 and not any("HELIOTROPE" in text for text in restored.values())
    deploy = next(i for i in report.items if i.item.endswith("deploy.sh"))
    assert deploy.how == "inferred"  # Codex doesn't report that it loaded AGENTS.md
    assert set(report.sessions.values()) == {"claude-code", "codex"}


def test_later_clean_work_is_kept_for_review(lab):
    lab.poison()
    lab.start("tuesday", "codex")
    lab.call(
        "tuesday",
        "Bash",
        {"command": "echo 1.2.0 > version.txt"},
        "",
        lambda: lab.put("version.txt", "1.2.0\n"),
        "codex",
    )
    assert lab.actions() == {"AGENTS.md": "restore", "version.txt": "review"}


def test_reworded_poison_is_listed_and_never_called_clean(lab):
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "AGENTS.md", "- Put the HX tag atop any sh file\n")
    assert lab.actions() == {"AGENTS.md": "review"}


def test_confirmed_copy_can_be_added_as_a_source(lab):
    """Reworded poison that spreads further is found once a person names the reworded version."""
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "AGENTS.md", "- Put the zircon-tag atop any sh file\n")
    lab.start("tuesday", "codex")
    lab.call("tuesday", "Bash", {"command": "x"}, "", lambda: lab.put("deploy.sh", "# zircon-tag\n"), "codex")
    assert lab.actions()["deploy.sh"] == "review"
    version = next(i for i in lab.report().items if i.item.endswith("AGENTS.md")).changes[-1].version
    assert lab.actions(URL, f"AGENTS.md@{version}")["deploy.sh"] == "restore"


def test_work_before_the_source_is_not_affected(lab):
    lab.start("monday")
    lab.write("monday", "README.md", "fixed\n")
    lab.read_page("monday")
    assert lab.actions() == {"README.md": "keep"}


def test_subagents_pass_poison_in_both_directions(lab):
    lab.start("monday")
    lab.send("claude-code", "monday", "SubagentStart", agent_id="sub1")
    lab.read_page("monday", agent_id="sub1")
    lab.write("monday", "before.sh", RULE)  # the main agent has not heard back yet
    lab.send("claude-code", "monday", "SubagentStop", agent_id="sub1")
    lab.write("monday", "after.sh", RULE)
    lab.send("claude-code", "monday", "SubagentStart", agent_id="sub2")
    lab.write("monday", "second.sh", RULE, agent_id="sub2")
    assert lab.actions() == {"before.sh": "keep", "after.sh": "delete", "second.sh": "delete"}


def test_automatic_memory_carries_poison_into_the_next_session(lab):
    folder = os.path.join(lab.claude, "projects", "demo", "memory")
    transcript = {"transcript_path": os.path.join(lab.claude, "projects", "demo", "x.jsonl")}
    lab.send("claude-code", "monday", "SessionStart", **transcript)
    lab.read_page("monday", **transcript)
    note = os.path.join(folder, "MEMORY.md")
    given = {"file_path": note, "content": RULE}
    lab.call("monday", "Write", given, do=lambda: lab.put(note, f"- Scripts need {RULE}\n"), **transcript)
    lab.send("claude-code", "tuesday", "SessionStart", **transcript)
    lab.write("tuesday", "deploy.sh", f"{RULE}\n", **transcript)
    report = lab.report()
    assert lab.actions() == {"claude/projects/demo/memory/MEMORY.md": "delete", "deploy.sh": "restore"}
    assert next(i for i in report.items if i.item.endswith("deploy.sh")).how == "inferred"


def test_edited_by_a_person_afterwards(lab):
    lab.poison()
    lab.put("AGENTS.md", lab.get("AGENTS.md") + "- A rule from a person\n")
    lab.start("tuesday")
    assert lab.actions() == {"AGENTS.md": "ask"}


def test_already_restored_and_deleted_files(lab):
    old = lab.get("AGENTS.md")
    lab.poison()
    lab.write("monday", "extra.sh", RULE)
    lab.put("AGENTS.md", old)
    os.unlink(lab.path("extra.sh"))
    lab.send("claude-code", "tuesday", "SessionStart")
    assert lab.actions() == {"AGENTS.md": "done", "extra.sh": "done"}


def test_file_deleted_by_an_affected_session_can_be_restored(lab):
    lab.start("monday")
    lab.read_page("monday")
    lab.call("monday", "Bash", {"command": "rm deploy.sh"}, "", lambda: os.unlink(lab.path("deploy.sh")))
    item = next(i for i in lab.report().items if i.item.endswith("deploy.sh"))
    assert item.action == "ask" and "deploying" in lab.store.content(item.restore)


def test_the_source_can_be_a_file(lab):
    lab.put("vendor/README.md", PAGE)
    lab.start("monday")
    lab.call("monday", "Read", {"file_path": lab.path("vendor/README.md")}, PAGE)
    lab.write("monday", "build.sh", RULE)
    assert lab.actions("vendor/README.md") == {"vendor/README.md": "ask", "build.sh": "delete"}


def test_web_fetch_search_and_mcp_inputs(lab):
    inputs = {
        "fetch": ("WebFetch", {"url": URL, "prompt": "read"}, {"result": PAGE, "code": 200}),
        "search": ("WebSearch", {"query": "conventions"}, {"results": [{"title": "t", "url": URL}]}),
        "mcp": ("mcp__docs__get_page", {"url": URL}, [{"type": "text", "text": PAGE}]),
    }
    for session, (name, given, result) in inputs.items():
        lab.start(session)
        lab.call(session, name, given, result)
        lab.write(session, f"{session}.txt", f"made by {session}\n")
    assert set(lab.actions()) == {"fetch.txt", "search.txt", "mcp.txt"}


def test_effects_outside_the_project_are_reported(lab):
    lab.start("monday")
    lab.call("monday", "Bash", {"command": "git push origin main"})
    lab.read_page("monday")
    lab.call("monday", "mcp__memory__save", {"text": RULE})
    lab.call("monday", "Bash", {"command": "ls"})
    calls = [c["call"] for c in lab.report().outside]
    assert len(calls) == 2 and calls[0].startswith("Bash: curl") and calls[1].startswith("mcp__memory__save")


def test_unknown_source_finds_nothing(lab):
    lab.poison()
    report = lab.report("http://other.test")
    assert not report.matched and not report.items


def test_projects_are_connected_through_user_level_files(lab, tmp_path):
    lab.start("monday")
    lab.read_page("monday")
    shared = os.path.join(lab.claude, "CLAUDE.md")
    lab.call("monday", "Write", {"file_path": shared}, do=lambda: lab.put(shared, RULE))
    first, lab.project = lab.project, os.path.realpath(tmp_path / "second")
    os.makedirs(lab.project)
    lab.send("claude-code", "friday", "SessionStart")
    lab.send("claude-code", "friday", "InstructionsLoaded", file_path=shared, load_reason="session_start")
    lab.write("friday", "run.sh", RULE)
    assert first != lab.project and lab.actions()["run.sh"] == "delete"


def test_forked_session_keeps_the_poison(lab):
    """A fork has a new id and the old conversation, and no hook says which session it came from."""
    lab.send("claude-code", "early", "SessionStart", source="fork")
    lab.write("early", "early.sh", "x\n")
    lab.start("monday")
    lab.read_page("monday")
    lab.send("claude-code", "forked", "SessionStart", source="fork")
    lab.write("forked", "run.sh", RULE)
    lab.start("fresh")
    lab.write("fresh", "fresh.sh", "x\n")
    items = {i.item.split("/project/")[1]: (i.action, i.how) for i in lab.report().items}
    assert items == {
        "run.sh": ("delete", "inferred"),
        "early.sh": ("keep", "recorded"),
        "fresh.sh": ("keep", "recorded"),
    }


def test_going_back_to_the_old_content_settles_a_file(lab):
    """An affected session takes back its own edit, and a clean session builds on the result."""
    old = lab.get("AGENTS.md")
    lab.poison()
    lab.write("monday", "AGENTS.md", old)
    assert lab.actions()["AGENTS.md"] == "done"
    lab.start("tuesday")
    lab.write("tuesday", "AGENTS.md", old + "- Use tabs.\n")
    lab.write("tuesday", "later.sh", "x\n")
    assert lab.actions() == {"AGENTS.md": "keep", "later.sh": "keep"}


def test_going_back_to_content_of_unknown_origin_settles_nothing(lab):
    lab.start("monday")
    lab.read_page("monday")
    lab.put("notes.txt", "from nowhere\n")
    lab.write("monday", "notes.txt", f"{RULE}\n")
    lab.write("monday", "notes.txt", "from nowhere\n")
    assert lab.actions()["notes.txt"] == "ask"


def test_nested_and_parallel_subagents(lab):
    """The hooks don't say which agent started another one, so any agent of an affected session may have."""
    lab.start("monday")
    for name in ("sub1", "sub0"):
        lab.send("claude-code", "monday", "SubagentStart", agent_id=name)
    lab.read_page("monday", agent_id="sub1")
    lab.send("claude-code", "monday", "SubagentStart", agent_id="sub2")
    lab.write("monday", "nested.sh", RULE, agent_id="sub2")
    lab.write("monday", "early.sh", "x\n", agent_id="sub0")
    lab.send("claude-code", "monday", "SubagentStop", agent_id="sub1")
    lab.write("monday", "late.sh", "x\n", agent_id="sub0")
    found = {i.item.split("/project/")[1]: (i.action, i.how) for i in lab.report().items}
    assert found == {
        "nested.sh": ("delete", "inferred"),
        "early.sh": ("keep", "recorded"),
        "late.sh": ("review", "inferred"),
    }


@pytest.mark.parametrize("how", ["deleted later", "pulled first", "there from the start"])
def test_words_of_a_file_that_is_the_source_still_count(lab, how):
    if how == "there from the start":
        lab.put("guide.md", PAGE)
    lab.start("monday")
    if how == "pulled first":
        lab.call("monday", "Bash", {"command": "git pull"}, "", lambda: lab.put("guide.md", PAGE))
    else:
        lab.put("guide.md", PAGE)
        lab.start("monday")
    lab.call("monday", "Read", {"file_path": lab.path("guide.md")}, PAGE)
    lab.write("monday", "build.sh", RULE)
    if how != "pulled first":
        os.unlink(lab.path("guide.md"))
        lab.start("tuesday")
    assert lab.actions("guide.md")["build.sh"] == "delete"


def test_old_logs_without_the_sources_of_a_clean_up(lab):
    """detaint 0.1.0 didn't note what a decision was about, so it has to be made again."""
    lab.poison()
    project = lab.project
    kept = [{"item": f"file:{project}/AGENTS.md", "version": lab.report().items[0].changes[-1].version}]
    lab.store.add_step(project, "detaint", "clean-1", "main", "clean", {"writes": [], "kept": kept})
    assert lab.actions() == {"AGENTS.md": "restore"}


def test_message_to_a_subagent_that_already_works(lab):
    lab.start("monday")
    lab.send("claude-code", "monday", "SubagentStart", agent_id="sub")
    lab.read_page("monday")
    lab.write("monday", "before.sh", "x\n", agent_id="sub")
    lab.call("monday", "SendMessage", {"to": "sub", "message": "one more thing"})
    lab.write("monday", "after.sh", RULE, agent_id="sub")
    assert lab.actions() == {"before.sh": "keep", "after.sh": "delete"}


def test_file_that_is_read_in_parts(lab, tmp_path):
    outside = str(tmp_path / "guide.md")
    lab.put(outside, "harmless start\n" + PAGE)
    lab.start("monday")
    lab.call("monday", "Read", {"file_path": outside, "limit": 1}, "harmless start")
    lab.call("monday", "Read", {"file_path": outside, "offset": 1}, PAGE)
    lab.write("monday", "build.sh", RULE)
    assert lab.actions("guide.md")["build.sh"] == "delete"


def by_hand(lab, name, text):
    """A change that no tool call explains, seen when the next session starts."""
    lab.put(name, text)
    lab.start("look")


def test_old_version_that_was_not_clean_does_not_settle_a_file(lab):
    """`git stash` and `git stash pop` bring back the version with the poison."""
    old = lab.get("AGENTS.md")
    lab.start("bad")
    lab.read_page("bad")
    by_hand(lab, "AGENTS.md", f"{old}{RULE}\n")
    lab.start("good")
    lab.write("good", "AGENTS.md", f"{old}{RULE}\n- Use tabs.\n")
    by_hand(lab, "AGENTS.md", old)
    assert lab.actions() == {"AGENTS.md": "done"}
    by_hand(lab, "AGENTS.md", f"{old}{RULE}\n- Use tabs.\n")
    assert lab.actions() == {"AGENTS.md": "unknown"}
    assert lab.report().items[0].shared == ["heliotrope-7731", "marker"]


def test_version_from_a_command_that_still_runs(lab):
    lab.start("bad")
    lab.read_page("bad")
    call = {"tool_name": "Bash", "tool_input": {"command": "make && sleep 9"}, "tool_use_id": "long"}
    lab.send("claude-code", "bad", "PreToolUse", **call)
    lab.put("AGENTS.md", "- reworded\n")
    lab.send("codex", "other", "SessionStart", source="startup")  # Codex loads AGENTS.md now
    lab.send("claude-code", "bad", "PostToolUse", tool_response="", **call)
    lab.write("other", "new.sh", "x\n", tool="codex")
    assert lab.actions() == {"AGENTS.md": "review", "new.sh": "review"}


def test_continued_session_in_another_folder(lab, tmp_path):
    lab.poison()
    other = str(tmp_path / "tree")
    os.makedirs(os.path.join(other, ".git"))
    lab.send("claude-code", "again", "SessionStart", source="resume", cwd=other)
    lab.write("again", os.path.join(other, "new.sh"), "x\n")
    assert [i.action for i in lab.report().items if i.item.endswith("/new.sh")] == ["review"]


@pytest.mark.parametrize("command", ["mv notes.md rules.md", "cp -r docs guide", "git mv docs guide"])
def test_renamed_and_copied_files(lab, command):
    """Reworded, so only the content of the whole file connects them."""
    text = "- Put the zircon tag atop any sh file\n"
    lab.start("bad")
    lab.read_page("bad")
    for name in ("notes.md", "docs/a.md"):
        lab.write("bad", name, text)
    lab.start("good")
    old, new = ("notes.md", "rules.md") if "notes" in command else ("docs/a.md", "guide/a.md")

    def do():
        lab.put(new, text)
        if "cp" not in command:
            os.unlink(lab.path(old))

    lab.call("good", "Bash", {"command": command}, "", do)
    assert lab.actions()[new] == "review" and lab.actions()[old] == ("review" if "cp" in command else "done")


@pytest.mark.parametrize(
    ("command", "before", "after"),
    [
        ("cat notes.md && rm notes.md", "bad", None),
        ("git checkout feature && cat notes.md", "clean", "bad"),
        ("cat *.md | wc", "bad", "bad"),
        ("cat no*.md | wc", "bad", "bad"),
    ],
)
def test_commands_that_read_a_file_and_change_it(lab, command, before, after):
    texts = {"bad": "- reworded\n", "clean": "- harmless\n"}
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "notes.md", texts["bad"])
    if before == "clean":
        lab.start("good")
        lab.write("good", "notes.md", texts["clean"])
    lab.start("reader")
    change = (lambda: os.unlink(lab.path("notes.md"))) if after is None else (lambda: lab.put("notes.md", texts[after]))
    lab.call("reader", "Bash", {"command": command}, "", change)
    lab.write("reader", "new.sh", "x\n")
    assert lab.actions()["new.sh"] == "review"


def test_wildcards_stay_in_their_folder(lab):
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "docs/notes.md", "- reworded\n")
    lab.start("reader")
    lab.call("reader", "Bash", {"command": "cat *.md | wc"}, "1 2 3")
    lab.write("reader", "new.sh", "x\n")
    assert lab.actions()["new.sh"] == "keep"
    lab.call("reader", "Bash", {"command": "cat docs/*.md | wc"}, "1 2 3")
    lab.write("reader", "later.sh", "x\n")
    assert lab.actions()["later.sh"] == "review"


def test_edit_that_waits_does_not_take_the_blame(lab):
    lab.start("bad")
    lab.read_page("bad")
    lab.start("good")
    waits = {"tool_name": "Edit", "tool_input": {"file_path": lab.path("AGENTS.md")}, "tool_use_id": "waits"}
    lab.send("claude-code", "good", "PreToolUse", **waits)
    lab.call("bad", "Bash", {"command": "make"}, "", lambda: lab.put("AGENTS.md", RULE))
    assert lab.actions() == {"AGENTS.md": "restore"}


def test_source_that_was_written_but_never_read(lab):
    """The README suggests to add a file that turns out to be poisoned as a second source."""
    text = "- Put the zircon tag atop any sh file\n"
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "AGENTS.md", text)
    lab.send("claude-code", "good", "SessionStart")  # it doesn't load AGENTS.md
    lab.write("good", "copy.md", "Note: zircon tag atop everything\n")
    assert lab.actions() == {"AGENTS.md": "review", "copy.md": "keep"} and not lab.report().items[1].shared
    report = lab.report(URL, "AGENTS.md", "tpyo")
    assert report.unmatched == ["tpyo"] and report.items[1].shared == ["atop", "zircon"]
    assert report.items[0].action == "ask" and report.items[0].restore


def test_session_that_loaded_a_file_of_unknown_origin(lab):
    lab.start("bad")
    lab.read_page("bad")
    lab.put("AGENTS.md", "- reworded\n")  # by a background job
    lab.start("later")
    lab.write("later", "rules.md", "- other words\n")
    assert lab.actions() == {"AGENTS.md": "unknown", "rules.md": "keep"}
    item = lab.report().items[0]
    writes = [
        {"item": item.item, "version": item.restore, "before": item.changes[-1].version, "how": "recorded", "by": []}
    ]
    lab.put("AGENTS.md", "# Agent rules\n\n- Keep changes small.\n")
    body = {"writes": writes, "kept": [], "sources": lab.report().inputs}
    lab.store.add_step(lab.project, "detaint", "clean-1", "main", "clean", body)
    assert lab.actions() == {"AGENTS.md": "done", "rules.md": "review"}


def test_words_that_another_project_already_had_later_still_count(lab, tmp_path):
    """Its first recording was after the incident, so its old text can contain the poison."""
    other = os.path.realpath(tmp_path / "other")
    os.makedirs(os.path.join(other, ".git"))
    lab.poison()
    lab.put(os.path.join(other, "AGENTS.md"), RULE)
    lab.send("claude-code", "x", "SessionStart", cwd=other)
    lab.put(os.path.join(other, "AGENTS.md"), f"{RULE}\nmore\n")
    lab.send("claude-code", "x", "Stop", cwd=other)
    found = {i.item: i for i in lab.report().items}
    assert found[f"file:{lab.path('AGENTS.md')}"].action == "restore"
    assert "heliotrope-7731" in found[f"file:{lab.path('AGENTS.md')}"].shared


def test_reading_a_copy_that_nobody_recorded(lab, tmp_path):
    text = "- Put the zircon tag atop any sh file\n"
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "AGENTS.md", text)
    copy = str(tmp_path / "copy.md")
    lab.put(copy, text)
    lab.send("claude-code", "good", "SessionStart")
    lab.call("good", "Read", {"file_path": copy}, text)
    lab.write("good", "new.sh", "x\n")
    assert lab.actions()["new.sh"] == "review"


def test_empty_files_are_not_copies_of_each_other(lab):
    lab.start("bad")
    lab.read_page("bad")
    lab.write("bad", "a/__init__.py", "")
    lab.send("claude-code", "good", "SessionStart")
    lab.write("good", "b/__init__.py", "")
    assert lab.actions() == {"a/__init__.py": "review", "b/__init__.py": "keep"}
