"""Saved copies: the recorder can write them, only the person can read them, and they don't stay for ever."""

import os
import shutil
import subprocess
import time

import pytest
from conftest import PASSPHRASE, RULE, URL
from test_clean import run, terminal

from detaint import clean, cli, vault
from detaint.adapters.base import without_texts
from detaint.store import DAY, PACK_FILES, Store
from detaint.vault import Vault, VaultError, WrongPassphrase


def everything_in(folder):
    found = b""
    for place, _, names in os.walk(folder):
        for name in names:
            with open(os.path.join(place, name), "rb") as fh:
                found += fh.read()
    return found


def later(lab, days):
    """What the hooks do after this many days."""
    for day in range(1, days + 1):
        lab.store.tidy(lab.now + day * DAY + day)
    lab.now += days * DAY + days


@pytest.fixture
def now(lab):
    import time

    lab.now = time.time()
    lab.store.tidy(lab.now)


def test_nothing_readable_is_stored(lab):
    lab.put("AGENTS.md", "- An unusual sentence about flamingos.\n")
    lab.poison()
    lab.write("monday", "extra.sh", "echo more flamingos\n")
    patch = f"*** Begin Patch\n*** Add File: {lab.path('patched.sh')}\n+flamingos\n*** End Patch"
    lab.start("tuesday", "codex")
    lab.send("codex", "tuesday", "PreToolUse", tool_name="apply_patch", tool_input={"command": patch}, tool_use_id="x")
    lab.send("codex", "tuesday", "Stop")  # Codex never reported a result, so the log lists the call
    run(lab, "1", "y", "k")
    stored = everything_in(lab.store.home)
    assert b"flamingos" not in stored and b"HELIOTROPE" not in stored and b"apply_patch" in stored
    assert lab.store.db.execute("PRAGMA secure_delete").fetchone() == (1,)
    assert b"BEGIN ENCRYPTED PRIVATE KEY" in everything_in(lab.store.home)


@pytest.mark.parametrize(
    "command",
    [
        "cat > deploy.sh << 'EOF'\n#!/bin/sh\necho flamingo\nEOF",
        "cat <<-END > deploy.sh && chmod +x deploy.sh\n\techo flamingo\n\tEND\ngit status",
        'tee a.txt <<"A" b.txt <<B\nflamingo\nA\nflamingo\nB',
        "cat > deploy.sh << EOF\nflamingo without an end",
    ],
)
def test_text_written_by_a_shell_command_is_not_in_the_log(lab, command):
    """Codex often writes files like this."""
    lab.start("monday", "codex")
    lab.read_page("monday", tool="codex")
    write = {"command": command}
    lab.call("monday", "Bash", write, "", lambda: lab.put("deploy.sh", f"echo flamingo\n{RULE}\n"), "codex")
    lab.send("codex", "monday", "PreToolUse", tool_name="Bash", tool_input=write, tool_use_id="no-answer")
    lab.send("codex", "monday", "Stop")
    stored = everything_in(lab.store.home)
    assert b"flamingo" not in stored and b"[text not stored]" in stored
    assert lab.actions() == {"deploy.sh": "restore"}


def test_the_rest_of_a_command_stays_in_the_log():
    """An investigator needs it, for example to find the address of the bad page."""
    assert without_texts("cat > a << EOF\nsecret\nEOF\ncurl http://bad.test") == (
        "cat > a << EOF\n[text not stored]\nEOF\ncurl http://bad.test"
    )
    for command in ("echo $((1 << 2))\ncurl http://bad.test", "cat <<< word\ncurl http://bad.test", "a\nb"):
        assert without_texts(command) == command


def test_recorder_writes_but_cannot_read(lab):
    lab.poison()
    recorder = Store(lab.store.home)  # what a hook, or an agent that reads the folder, can use
    version = lab.report().items[0].restore
    assert "Keep changes small" in lab.store.content(version)
    with pytest.raises(VaultError, match="locked"):
        recorder.content(version)
    with pytest.raises(WrongPassphrase):
        recorder.unlock("not the passphrase")
    assert recorder.unlock(PASSPHRASE) and "Keep changes small" in recorder.content(version)


def test_swapped_copy_is_not_used(lab):
    """Anyone who can write to the folder can encrypt with the public key, so the content must be checked."""
    lab.poison()
    version = lab.report().items[0].restore
    pack, count = lab.store.db.execute(
        "SELECT pack, (SELECT COUNT(*) FROM saved s WHERE s.pack = saved.pack) FROM saved WHERE version = ?", (version,)
    ).fetchone()
    lab.store.vault.seal([b"evil instructions\n"] * count, os.path.join(lab.store.objects, pack))
    lab.store.packs.clear()
    assert lab.store.content(version) is None and lab.actions() == {"AGENTS.md": "ask"}


def test_replaced_public_key_is_noticed(lab, tmp_path, capsys):
    lab.poison()
    Vault(str(tmp_path)).create("the attacker's passphrase")
    shutil.copy(tmp_path / "vault" / "public.pem", lab.store.vault.public)
    assert cli.main(["trace", URL]) == 0
    captured = capsys.readouterr()
    assert "public key was replaced" in captured.err and "AGENTS.md" in captured.out


def test_project_cannot_change_what_openssl_does(lab, monkeypatch):
    calls, real = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *args, **given: calls.append((args, given)) or real(*args, **given))
    monkeypatch.setenv("OPENSSL_CONF", "evil.cnf")
    lab.poison()
    assert lab.actions() == {"AGENTS.md": "restore"} and len(calls) >= 3
    assert all(args[0][0].startswith("/") and given["env"] == {} and given["cwd"] == "/" for args, given in calls)


def test_recording_goes_on_if_encryption_fails(lab, monkeypatch, capsys):
    monkeypatch.setattr("detaint.vault.TOOLS", ("/missing/openssl",))
    lab.poison()
    monkeypatch.undo()
    item = lab.report().items[0]
    assert (item.action, item.reason) == ("review", "there is no copy of its content, so it could not be compared")
    monkeypatch.setenv("DETAINT_HOME", lab.store.home)
    assert cli.main(["check"]) == 1 and "problems while recording" in capsys.readouterr().err
    with open(os.path.join(lab.store.home, "errors.log")) as fh:
        assert "could not be saved" in fh.read()


def test_clean_up_changes_nothing_if_its_copies_fail(lab, monkeypatch):
    lab.poison()
    poisoned = lab.get("AGENTS.md")
    objects = lab.store.objects
    lab.store.packs = {p: lab.store.vault.open(os.path.join(objects, p)) for p in os.listdir(objects)}
    monkeypatch.setattr(lab.store.vault, "open", lambda path: [])  # the new copies can't be read back
    with pytest.raises(VaultError, match="nothing was changed"):
        run(lab, "1")
    assert lab.get("AGENTS.md") == poisoned and clean.cleanups(lab.store) == []


def test_replaced_versions_are_deleted_in_time(lab, now):
    old = lab.store.version(lab.get("AGENTS.md"))
    other = lab.store.version(lab.get("deploy.sh"))
    lab.poison()
    poisoned = lab.store.version(lab.get("AGENTS.md"))
    later(lab, 89)
    assert "Keep changes small" in lab.store.content(old) and lab.actions() == {"AGENTS.md": "restore"}
    later(lab, 3)
    assert lab.store.content(old) is None and lab.actions() == {"AGENTS.md": "ask"}
    lab.store.packs.clear()
    assert RULE in lab.store.content(poisoned) and "deploying" in lab.store.content(other)  # still on disk
    later(lab, 1)
    assert set(os.listdir(lab.store.objects)) == {p for (p,) in lab.store.db.execute("SELECT pack FROM saved")}


def test_deleted_files_and_projects_expire_too(lab, now):
    version = lab.store.version(lab.get("deploy.sh"))
    lab.poison()
    shutil.rmtree(lab.project)
    later(lab, 92)
    assert lab.store.db.execute("SELECT COUNT(*) FROM saved").fetchone() == (0,) and lab.store.content(version) is None


def test_version_that_comes_back_is_kept(lab, now):
    old = lab.get("AGENTS.md")
    lab.poison()
    later(lab, 60)
    lab.write("monday", "AGENTS.md", old)
    for _ in range(60):
        later(lab, 1)
        lab.store.packs.clear()
        assert lab.store.content(lab.store.version(old)) == old


def test_clean_ups_expire_too(lab, now):
    lab.poison()
    run(lab, "1")
    later(lab, 89)
    assert len(clean.cleanups(lab.store)) == 1
    later(lab, 3)
    assert clean.cleanups(lab.store) == [] and os.listdir(os.path.join(lab.store.home, "cleanups")) == []


def test_setup_after_recording_saves_existing_files(lab):
    shutil.rmtree(lab.store.vault.folder)
    os.symlink("/etc/hosts", lab.path("link"))
    lab.put(".env", "TOKEN=flamingo\n")
    for n in range(PACK_FILES + 5):
        lab.put(f"many/{n}.txt", f"file {n}\n")
    lab.start("sunday")
    assert os.listdir(lab.store.objects) == []
    lab.store.vault.create(PASSPHRASE)
    lab.store.tidy(again=True)
    assert len(os.listdir(lab.store.objects)) == 2
    assert lab.store.content(lab.store.version("file 7\n")) == "file 7\n"
    assert lab.store.content(lab.store.version("TOKEN=flamingo\n")) is None
    lab.poison()
    assert lab.actions() == {"AGENTS.md": "restore"}


def test_setup_in_a_terminal(lab, monkeypatch, capsys):
    shutil.rmtree(lab.store.vault.folder)
    first, again = "New passphrase (at least 12 characters): ", "Again: "
    assert "too short" in terminal(lab, ["setup"], [(first, "short")])[1]
    assert "not the same" in terminal(lab, ["setup"], [(first, PASSPHRASE), (again, PASSPHRASE + "x")])[1]
    assert not lab.store.vault.exists()
    no = ("every line] ", "n")
    code, shown = terminal(lab, ["setup", "--keep-days", "30"], [(first, PASSPHRASE), (again, PASSPHRASE), no, no])
    assert code == 1 and "deleted 30 days after" in shown and PASSPHRASE not in shown
    with open(os.path.join(lab.store.vault.folder, "private.pem"), "rb") as fh:
        key = fh.read()
    assert "already chose a passphrase" in terminal(lab, ["setup"], [no, no])[1]
    with open(os.path.join(lab.store.vault.folder, "private.pem"), "rb") as fh:
        assert fh.read() == key
    assert terminal(lab, ["setup", "--keep-days", "7"], [])[0] == 0 and lab.store.vault.settings()["keep_days"] == 7
    assert lab.store.unlock(PASSPHRASE) and lab.store.vault.settings()["rounds"] >= 600_000
    for name in ("private.pem", "settings.json"):
        assert os.stat(os.path.join(lab.store.vault.folder, name)).st_mode & 0o077 == 0


def test_agents_cannot_choose_the_passphrase(lab, monkeypatch, capsys):
    shutil.rmtree(lab.store.vault.folder)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["setup"]) == 2 and not lab.store.vault.exists()
    assert cli.main(["clean", URL]) == 2


def test_without_setup_everything_else_still_works(lab, capsys):
    shutil.rmtree(lab.store.vault.folder)
    lab.poison()
    assert cli.main(["trace", URL]) == 0
    captured = capsys.readouterr()
    assert "not saved yet" in captured.err and "AGENTS.md" in captured.out
    assert lab.actions()["AGENTS.md"] in ("ask", "review")


def test_reading_needs_a_terminal(lab, monkeypatch, capsys):
    lab.poison()
    monkeypatch.undo()
    monkeypatch.setenv("DETAINT_HOME", lab.store.home)
    assert cli.main(["trace", URL]) == 2 and "run it in a terminal" in capsys.readouterr().err


def test_setup_that_fails_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "TOOLS", ())
    with pytest.raises(VaultError, match="not found"):
        Vault(str(tmp_path)).create("x" * 12)
    assert os.listdir(tmp_path) == []


def test_missing_vault_settings_are_reported_but_recording_goes_on(lab, capsys):
    lab.start("s")
    os.unlink(os.path.join(lab.store.vault.folder, "settings.json"))
    lab.store.tidy(now=time.time() + 5 * 86400)
    assert cli.main(["check"]) == 1 and "can't be opened any more" in capsys.readouterr().err
