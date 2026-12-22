"""What gets marked, and what is suggested for it."""

import json
import os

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
