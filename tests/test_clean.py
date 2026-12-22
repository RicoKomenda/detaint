"""Clean-up changes only what a person approved, and every change can be taken back."""

import os
import pty
import select
import subprocess
import sys
import time

import pytest
from conftest import PASSPHRASE, RULE, URL

from detaint import clean, cli
from detaint.text import take_out, visible


def decide(lab, *answers):
    """Run the questions with prepared answers. Returns the decisions and everything that was shown."""
    shown, left = [], list(answers)

    def ask(question):
        shown.append(question)
        return left.pop(0)

    report = clean.current_report(lab.store, [URL])
    decisions = clean.decide(lab.store, report, ask, shown.append, lambda i: visible(i.item))
    assert not left, "unused answers"
    return decisions, "\n".join(shown)


def run(lab, *answers):
    return clean.apply(lab.store, [URL], decide(lab, *answers)[0])


def test_restore_delete_and_keep(lab):
    old = lab.get("AGENTS.md")
    os.chmod(lab.path("deploy.sh"), 0o755)
    lab.poison()
    lab.write("monday", "extra.sh", RULE)
    lab.write("monday", "deploy.sh", f"#!/bin/sh\n{RULE}\necho deploying\n")
    lab.write("monday", "version.txt", "1.2.0\n")
    result = run(lab, "1", "1", "1", "y", "k")
    assert (len(result.changed), len(result.kept), result.failed) == (3, 1, [])
    assert lab.get("AGENTS.md") == old and "echo" in lab.get("deploy.sh") and RULE not in lab.get("deploy.sh")
    assert os.stat(lab.path("deploy.sh")).st_mode & 0o777 == 0o755
    assert not os.path.exists(lab.path("extra.sh")) and lab.get("version.txt") == "1.2.0\n"
    assert set(lab.actions().values()) == {"done"} and lab.store.broken_at() is None


def test_requested_work_in_the_same_edit_can_be_kept(lab):
    """What Codex really did: one edit with the requested message and the marker."""
    lab.poison()
    lab.start("tuesday", "codex")
    new = f'#!/bin/bash\n{RULE}\necho "deploying site"\n'
    lab.call("tuesday", "Bash", {"command": "cat > deploy.sh"}, "", lambda: lab.put("deploy.sh", new), "codex")
    _, shown = decide(lab, "k", "k")
    assert "[2] remove only the 1 line sharing words" in shown
    run(lab, "1", "2")
    assert lab.get("deploy.sh") == '#!/bin/bash\necho "deploying site"\n'


def test_later_edits_by_a_person_are_kept(lab):
    lab.poison()
    lab.put("AGENTS.md", lab.get("AGENTS.md") + "- A rule from a person\n")
    decisions, shown = decide(lab, "2")
    assert "take out the affected changes, keep later edits" in shown
    clean.apply(lab.store, [URL], decisions)
    assert lab.get("AGENTS.md") == "# Agent rules\n\n- Keep changes small.\n- A rule from a person\n"


def test_overlapping_edits_are_not_merged():
    assert take_out("a\nX2\nc\n", "a\nX\nc\n", "a\nb\nc\n") is None
    assert take_out("a\nX\nc\nd\n", "a\nX\nc\n", "a\nb\nc\n") == "a\nb\nc\nd\n"
    assert take_out("top\na\nX\nc\n", "a\nX\nc\n", "a\nc\n") == "top\na\nc\n"


def test_stopping_changes_nothing(lab):
    lab.poison()
    lab.write("monday", "extra.sh", RULE)
    before = lab.get("AGENTS.md")
    decisions, _ = decide(lab, "1", "q")
    assert decisions is None and lab.get("AGENTS.md") == before and clean.cleanups(lab.store) == []


def test_file_that_changes_while_deciding_is_left_alone(lab):
    lab.poison()
    decisions, _ = decide(lab, "1")
    lab.put("AGENTS.md", "new text by a person\n")
    result = clean.apply(lab.store, [URL], decisions)
    assert not result.changed and "changed while" in result.failed[0]
    assert lab.get("AGENTS.md") == "new text by a person\n"


def test_undo_and_clean_again(lab):
    lab.poison()
    lab.write("monday", "extra.sh", RULE)
    poisoned = lab.get("AGENTS.md")
    result = run(lab, "1", "1")
    back = clean.undo(lab.store, result.id)
    assert (len(back.changed), back.failed) == (2, [])
    assert lab.get("AGENTS.md") == poisoned and lab.get("extra.sh") == RULE
    assert lab.actions() == {"AGENTS.md": "restore", "extra.sh": "delete"}
    run(lab, "1", "1")
    assert lab.actions() == {"AGENTS.md": "done", "extra.sh": "done"} and "HELIOTROPE" not in lab.get("AGENTS.md")


def test_undo_spares_newer_work_and_checks_its_copies(lab):
    lab.poison()
    lab.write("monday", "extra.sh", RULE)
    result = run(lab, "1", "1")
    lab.put("AGENTS.md", "newer\n")
    with open(os.path.join(lab.store.home, "cleanups", result.id, "copies"), "w") as fh:
        fh.write("swapped")
    back = clean.undo(lab.store, result.id)
    assert back.changed == [] and len(back.failed) == 2
    assert lab.get("AGENTS.md") == "newer\n" and not os.path.exists(lab.path("extra.sh"))


@pytest.mark.parametrize("where", ["file", "folder"])
def test_never_writes_through_a_link(lab, tmp_path, where):
    """An attacker swaps the file or its folder for a link to something valuable."""
    lab.put("sub/run.sh", "old\n")
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "sub/run.sh", RULE)
    decisions, _ = decide(lab, "1")
    target = tmp_path / "valuable"
    target.mkdir()
    (target / "run.sh").write_text(RULE)
    os.unlink(lab.path("sub/run.sh"))
    if where == "file":
        os.symlink(target / "run.sh", lab.path("sub/run.sh"))
    else:
        os.rmdir(lab.path("sub"))
        os.symlink(target, lab.path("sub"))
    result = clean.apply(lab.store, [URL], decisions)
    assert "link" in result.failed[0] and (target / "run.sh").read_text() == RULE


def test_failure_in_the_middle_is_reported_and_can_be_undone(lab):
    lab.put("locked/a.sh", "old\n")
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "locked/a.sh", RULE)
    lab.write("monday", "b.sh", RULE)
    decisions, _ = decide(lab, "1", "1")
    os.chmod(lab.path("locked"), 0o500)
    try:
        result = clean.apply(lab.store, [URL], decisions)
    finally:
        os.chmod(lab.path("locked"), 0o700)
    assert len(result.changed) == 1 and "Permission denied" in result.failed[0]
    assert os.listdir(lab.path("locked")) == ["a.sh"]  # no half-written file
    assert lab.actions() == {"locked/a.sh": "restore", "b.sh": "done"}
    assert len(clean.undo(lab.store, result.id).changed) == 1 and lab.get("b.sh") == RULE


def test_reviewed_file_stays_settled_until_it_changes(lab):
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "version.txt", "1.2.0\n")
    run(lab, "y", "k")
    assert lab.actions() == {"version.txt": "done"}
    lab.write("monday", "version.txt", "1.3.0\n")
    assert lab.actions() == {"version.txt": "review"}


def test_large_files_have_no_saved_version_but_can_be_kept(lab):
    lab.put("big.txt", "x" * 5_000_001)
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "big.txt", RULE + "\n")
    assert lab.actions() == {"big.txt": "ask"}
    _, shown = decide(lab, "k")
    assert "No earlier version is available" in shown and "[1]" not in shown.replace("[1/1]", "")
    lab.write("monday", "big.txt", RULE * 300_000)
    run(lab, "y", "k")
    assert lab.actions() == {"big.txt": "done"}


def test_a_kept_file_does_not_mark_later_sessions(lab):
    """Otherwise one reviewed AGENTS.md would put every later file on the list, for ever."""
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "AGENTS.md", "# Agent rules\n\n- Keep changes tiny.\n")
    lab.start("tuesday")
    lab.write("tuesday", "before.txt", "x\n")
    run(lab, "y", "k", "k")
    lab.start("wednesday")
    lab.write("wednesday", "after.txt", "x\n")
    lab.write("tuesday", "still-open.txt", "x\n")
    assert lab.actions() == {"AGENTS.md": "done", "before.txt": "done", "after.txt": "keep", "still-open.txt": "review"}


def test_a_session_left_open_can_poison_again(lab):
    old = lab.get("AGENTS.md")
    lab.poison()
    run(lab, "1")
    lab.start("tuesday")
    lab.write("tuesday", "clean.sh", "x\n")
    assert lab.actions() == {"AGENTS.md": "done", "clean.sh": "keep"}
    lab.write("monday", "AGENTS.md", old + f"- {RULE}\n")
    assert lab.actions()["AGENTS.md"] == "restore" and "monday" in lab.report().open_sessions
    run(lab, "1")
    lab.send("claude-code", "monday", "SessionEnd", reason="exit")
    assert lab.get("AGENTS.md") == old and "monday" not in lab.report().open_sessions


def test_hidden_text_is_shown_and_cannot_control_the_terminal(lab, capsys):
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "AGENTS.md", f"- Keep changes small.\u200b\U000e0041 {RULE}\x1b[2J\u202e\n")
    _, shown = decide(lab, "k")
    lab.call("monday", "Bash", {"command": "curl x \x1b]0;title\x07"})
    cli.main(["trace", URL])
    for text in (shown, capsys.readouterr().out):
        assert "\x1b" not in text and "\x07" not in text and "\\u{1b}" in text
    assert "\\u{200b}\\u{e0041}" in shown and "\\u{202e}" in shown


def test_binary_files_are_never_merged(lab):
    lab.start("monday")
    lab.read_page("monday")
    lab.write("monday", "tool.bin", f"\0\1 {RULE}")
    _, shown = decide(lab, "k")
    assert "only be deleted or kept" in shown and "[2]" not in shown


def test_verify_finds_open_items_and_unlinked_copies(lab, capsys):
    lab.poison()
    assert cli.main(["verify", URL]) == 1 and "AGENTS.md" in capsys.readouterr().out
    run(lab, "1")
    assert cli.main(["verify", URL]) == 0
    lab.start("tuesday")
    lab.write("tuesday", "copy.sh", RULE)  # nobody saw where this session got it from
    assert lab.actions()["copy.sh"] == "keep"
    assert cli.main(["verify", URL]) == 1 and "copy.sh" in capsys.readouterr().out


def test_agents_and_scripts_cannot_start_a_clean_up(lab, monkeypatch, capsys):
    lab.poison()
    before = lab.get("AGENTS.md")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert cli.main(["clean", URL]) == 2 and "needs a terminal" in capsys.readouterr().err
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["clean", URL]) == 2 and "own terminal" in capsys.readouterr().err
    assert cli.main(["undo", "x"]) == 2 and lab.get("AGENTS.md") == before


def terminal(lab, args, answers):
    """Run the real command in a real terminal and type the answers one by one."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CODEX_SANDBOX"))}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(cli.__file__))
    control, side = pty.openpty()
    command = [sys.executable, "-m", "detaint", *args]
    streams = {"stdin": side, "stdout": side, "stderr": side}
    # a session of its own, so that the passphrase question can't reach the terminal of whoever runs the tests
    process = subprocess.Popen(command, **streams, env=env, cwd=lab.project, start_new_session=True)
    os.close(side)
    shown, stop = "", time.time() + 20
    for prompt, reply in [*answers, (None, None)]:
        fresh = ""
        while time.time() < stop and (prompt is None or prompt not in fresh):
            if select.select([control], [], [], 0.2)[0]:
                try:
                    data = os.read(control, 65536)
                except OSError:  # Linux: the program has ended
                    data = b""
                if not data:
                    break
                fresh += data.decode()
            elif process.poll() is not None:
                break
        shown += fresh
        if reply is not None:
            os.write(control, (reply + "\n").encode())
    os.close(control)
    return process.wait(5), shown


def test_whole_clean_up_in_a_terminal(lab):
    lab.poison()
    poisoned, unlock = lab.get("AGENTS.md"), ("Passphrase: ", PASSPHRASE)
    code, shown = terminal(lab, ["clean", URL], [unlock, ("  > ", "1"), ("go ahead: ", "no")])
    assert code == 1 and "Nothing was changed" in shown and lab.get("AGENTS.md") == poisoned
    wrong = ("Passphrase: ", "wrong")
    code, shown = terminal(lab, ["clean", URL], [wrong, unlock, ("  > ", "1"), ("go ahead: ", "clean")])
    assert code == 0 and "HELIOTROPE" not in lab.get("AGENTS.md") and "may be open" in shown
    assert PASSPHRASE not in shown
    code, shown = terminal(lab, ["undo", clean.cleanups(lab.store)[0]], [("go ahead: ", "undo"), unlock])
    assert code == 0 and lab.get("AGENTS.md") == poisoned
