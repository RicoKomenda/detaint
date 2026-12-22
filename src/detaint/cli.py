"""Find what a poisoned input left behind in your coding agents, clean it up, and check the result."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import getpass
import importlib.metadata
import json
import os
import sqlite3
import sys
import time

from . import clean, install
from .adapters import ADAPTERS
from .hook import report as report_lost
from .recorder import project_root
from .replay import replay, verdict
from .store import LogError, Store
from .text import diff, visible
from .trace import CLEAN_UP, Item, Report
from .vault import KEEP_DAYS, VaultError, WrongPassphrase


def _name(item: str, project: str) -> str:
    short = item.replace("file:" + project + os.sep, "") if project else item
    return visible(short.replace("file:" + os.path.expanduser("~"), "~").replace("file:", ""))


def _line(i: Item) -> str:
    words = f"; shares {visible(', '.join(i.shared[:6]))}{' …' if len(i.shared) > 6 else ''}" if i.shared else ""
    guess = " (link inferred)" if i.how == "inferred" else ""
    return f"  {i.action:<8} {_name(i.item, i.project)}\n           {_name(i.reason, i.project)[:110]}{guess}{words}"


def show(report: Report, store: Store) -> str:
    out = [f"Source: {', '.join(report.sources)}"]
    out += [f"  seen in step {n}, session {s[:8]}: {_name(i, '')[:100]}" for n, i, s in report.matched[:10]]
    groups = (
        ("Clean-up suggested", report.by_action(*CLEAN_UP)),
        ("Needs your decision", report.by_action("ask")),
        (
            "Kept for review: the source was in view, but no words are shared. Not proven clean",
            report.by_action("review"),
        ),
        ("Unknown origin: changed outside a recorded tool call", report.by_action("unknown")),
        ("No link recorded, but these share words with the source", [i for i in report.by_action("keep") if i.shared]),
        ("Settled: cleaned up, kept by you, gone, or back to an old version", report.by_action("done")),
    )
    for title, items in groups:
        if items:
            out += ["", f"{title} ({len(items)})"] + [_line(i) for i in items]
    for item, version in report.newer.items():
        name = _name(item, "")
        out += ["", f"Newer versions of {name} don't count as the source, because you cleaned it up or kept it."]
        out += [f"  To trace the newest one: detaint trace {os.path.basename(name)}@{version}"]
    if report.outside:
        out += ["", f"Check by hand: these calls may have had effects elsewhere ({len(report.outside)})"]
        out += [f"  step {c['n']}, {c['tool']}: {visible(c['call'][:110])}" for c in report.outside]
    if report.sessions:
        out += ["", "Don't resume these sessions; the source is still in their context"]
        still = {i: " (may still be open: close it first)" for i in report.open_sessions}
        out += [f"  {tool} {visible(session)}{still.get(session, '')}" for session, tool in report.sessions.items()]
    out += ["", f"Not affected: {len(report.by_action('keep'))} changed items"]
    if report.no_result:
        out += ["", f"Tool calls without a reported result ({len(report.no_result)})"]
        out += [f"  {visible(c[:110])}" for _, c in report.no_result[:10]]
    out += ["", "This trace can't see"]
    out += [f"  {f}: only instruction files were watched, because {why}" for f, why in store.partial().items()]
    out += [f"  {tool}: {b}" for tool in sorted(set(report.sessions.values())) for b in ADAPTERS[tool].blind_spots]
    return "\n".join(out)


def _name_item(item: Item) -> str:
    return _name(item.item, item.project)


def _not_a_person() -> str | None:
    """Clean-up is a person's decision. This stops accidents and simple tricks, not a determined attacker."""
    if any(os.environ.get(v) for v in ("CLAUDECODE", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")):
        return "This looks like an agent's session. Run this command in your own terminal."
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "This command asks questions, so it needs a terminal."
    return None


def _passphrase(question: str = "Passphrase: ") -> str:
    if not sys.stdin.isatty():
        raise VaultError("This needs your passphrase, so run it in a terminal.")
    return getpass.getpass(question)


def _unlock(store: Store) -> None:
    """Ask for the passphrase, because the saved copies can't be read without it."""
    if not store.vault.exists():
        return
    for _ in range(3):
        try:
            if not store.unlock(_passphrase()):
                print("Warning: the public key was replaced. Someone else may be able to read copies saved since then.",
                      file=sys.stderr)  # fmt: skip
            return
        except WrongPassphrase:
            print("Wrong passphrase.", file=sys.stderr)
    raise VaultError("Nothing was changed.")


def _setup(store: Store, keep_days: int | None) -> int:
    if problem := _not_a_person():
        print(problem, file=sys.stderr)
        return 2
    if keep_days is not None and keep_days < 1:
        print("Keep copies for at least one day.", file=sys.stderr)
        return 2
    if store.vault.exists():
        if keep_days is not None:
            store.vault.keep(keep_days)
            store.tidy(again=True)
            print(f"Done. Old versions are deleted {keep_days} days after they were replaced.")
            return 0
        print("You already chose a passphrase.")
    else:
        print("Copies of your files are encrypted. Choose a passphrase to read them after an incident.")
        print("Store it in your password manager: without it, the copies are lost.")
        first = _passphrase("New passphrase (at least 12 characters): ")
        if len(first) < 12:
            print("This is too short.", file=sys.stderr)
            return 2
        if _passphrase("Again: ") != first:
            print("These are not the same.", file=sys.stderr)
            return 2
        store.vault.create(first, keep_days or KEEP_DAYS)
        store.tidy(again=True)
        print(f"Done. Old versions are deleted {keep_days or KEEP_DAYS} days after they were replaced.")
    return _hooks(True, [])


def _hooks(add: bool, tools: list[str]) -> int:
    """Add the recorder to the tools' settings or take it out. Agents can't do this: it would switch off the log."""
    if problem := _not_a_person():
        print(problem, file=sys.stderr)
        return 2
    if add and install.temporary():
        print("This copy of detaint is only temporary. Install it first, then run this again.", file=sys.stderr)
        return 2
    tools = tools or install.found()
    if not tools:
        print("Neither Claude Code nor Codex was found. You can name the tool, for example:", file=sys.stderr)
        print(f"detaint hooks {'add' if add else 'remove'} claude-code", file=sys.stderr)
        return 2
    return max([_change_hooks(tool, add) for tool in tools])


def _change_hooks(tool: str, add: bool) -> int:
    adapter = ADAPTERS[tool]
    try:
        change = install.plan(tool, add)
        if change is None:
            print(f"\n{adapter.title}: the hooks are {'already there' if add else 'not there'}.")
        elif not _agreed(tool, change):
            print("Not changed." + " Without the hooks, nothing from this tool is recorded." * add)
            return 1
        else:
            install.apply(change)
            print("Added. " + adapter.after_adding if add else "Removed.")
    except install.SettingsError as e:
        print(f"{adapter.title}: {visible(str(e))}", file=sys.stderr)
        print(f"Nothing was changed. You can do it by hand in {visible(adapter.settings())}", file=sys.stderr)
        print(f"The hooks are printed by: detaint hooks show {tool}", file=sys.stderr)
        return 2
    if add and (off := install.switched_off(tool)):
        print(f"Warning: hooks are switched off in {visible(adapter.main_settings())}: {off}", file=sys.stderr)
        return 1
    return 0


def _agreed(tool: str, change: install.Change) -> bool:
    print(f"\n{ADAPTERS[tool].title}: {visible(change.path)}")
    if change.removes:
        print("  Takes out detaint's hooks. Everything else in this file stays the same.")
    else:
        print(
            f"  Runs this command at {len(ADAPTERS[tool].events)} points of a session, to record its reads and writes:"
        )
        print(f"    {visible(install.command(tool))}")
        print("  Everything else in this file stays the same.")
    while True:
        answer = input(f"{'Remove' if change.removes else 'Add'} them? [y/n, d shows every line] ").strip().lower()
        if answer in ("y", "n"):
            return answer == "y"
        if answer == "d":
            print(diff((change.old or b"").decode(), change.new.decode(), limit=1000))


def _clean(store: Store, sources: list[str]) -> int:
    if problem := _not_a_person():
        print(problem, file=sys.stderr)
        return 2
    if not store.vault.exists():
        print("Clean-up needs a place for its copies. Run this first: detaint setup", file=sys.stderr)
        return 2
    _unlock(store)
    report = clean.current_report(store, sources)
    if not report.matched or report.unmatched:
        return _not_found(report)
    if report.open_sessions:
        print("These sessions still have the source in their context and may be open. Close them first:")
        print("\n".join(f"  {report.sessions[i]} {visible(i)}" for i in report.open_sessions))
    decisions = clean.decide(store, report, input, print, _name_item)
    if decisions is None:
        print("\nStopped. Nothing was changed.")
        return 1
    changes = [d for d in decisions if d.option]
    if changes:
        print(f"\n{len(changes)} files will be changed:")
        print("\n".join(f"  {_name_item(d.item)}: {d.option.title}" for d in changes if d.option))
        if input("Type 'clean' to go ahead: ").strip() != "clean":
            print("Nothing was changed.")
            return 1
    if not decisions:
        left = len(clean.undecided(report))
        print(f"Nothing was changed. {left} files still need a look." if left else "There is nothing to decide.")
        return int(left > 0)
    result = clean.apply(store, report, decisions)
    print(f"\nChanged {len(result.changed)} files, kept {len(result.kept)}.")
    if result.changed:
        print(f"To take this back: detaint undo {result.id}")
    for problem in result.failed:
        print("Not changed: " + visible(problem), file=sys.stderr)
    if report.sessions:
        print("Start new sessions. Resuming one of the affected sessions would bring the source back.")
    rest = clean.undecided(clean.current_report(store, sources))
    if rest:
        print(f"{len(rest)} files still need a decision. Run this again to go through them.")
    return 1 if result.failed or rest else 0


def _verify(store: Store, sources: list[str], problems: bool) -> int:
    _unlock(store)
    report = clean.current_report(store, sources)
    if not report.matched or report.unmatched:
        return _not_found(report)
    if left := clean.undecided(report):
        print(f"Not finished: {len(left)} items still need a decision or a look.")
        print("\n".join(_line(i) for i in left))
        return 1
    print(f"No recorded trace of the source is left: {len(report.by_action('done'))} items are settled.")
    if problems:
        print("But this result may be incomplete, because the log has a problem. See the warning at the top.")
        return 1
    print("Next, test the agent itself with: detaint replay")
    return 0


def _replay(store: Store, args: argparse.Namespace) -> int:
    project = os.path.realpath(args.project)
    total = args.runs * (2 if args.compare else 1)
    copied = visible(project_root(project))
    print(f"This starts {total} {args.tool} sessions in a copy of {copied}. They use your account and may cost money.")
    if not args.yes and (not sys.stdin.isatty() or input("Go ahead? [y/n] ").strip().lower() != "y"):
        print("Nothing was started. Use --yes to skip this question.")
        return 2
    given = (project, args.tool, args.task, args.marker, args.expect, args.runs, args.extra)
    show_now = functools.partial(print, flush=True)  # runs take minutes, so don't hold lines back in a pipe
    before = None
    if args.compare:
        ids = clean.cleanups(store)
        cleanup = ids[-1] if args.compare == "last" and ids else args.compare
        if cleanup not in ids:
            print("This clean-up doesn't exist. Known: " + (", ".join(ids) or "none"), file=sys.stderr)
            return 2
        _unlock(store)
        show_now("With the poison put back:")
        before = replay(store, *given, poisoned_by=cleanup, timeout=args.timeout, say=show_now)
    show_now("As the project is now:")
    now = replay(store, *given, timeout=args.timeout, say=show_now)
    good, text = verdict(now, before, args.expect)
    print("\n" + text)
    return 0 if good else 1


def _undo(store: Store, cleanup: str) -> int:
    if problem := _not_a_person():
        print(problem, file=sys.stderr)
        return 2
    ids = clean.cleanups(store)
    if cleanup not in ids:
        print("This clean-up doesn't exist. Known: " + (", ".join(ids) or "none"), file=sys.stderr)
        return 2
    print("This puts back, including any poison:")
    print("\n".join("  " + visible(f["path"]) for f in clean.load(store, cleanup)[0]["files"]))
    if input("Type 'undo' to go ahead: ").strip() != "undo":
        print("Nothing was changed.")
        return 1
    _unlock(store)
    result = clean.undo(store, cleanup)
    print(f"Put back {len(result.changed)} files.")
    for problem in result.failed:
        print("Not changed: " + visible(problem), file=sys.stderr)
    return 1 if result.failed else 0


def _not_found(report: Report) -> int:
    for source in report.unmatched or report.sources:
        print(f"Not in the log: {visible(source)}. That doesn't mean the agent never saw it.", file=sys.stderr)
    print("List what was recorded with: detaint inputs", file=sys.stderr)
    return 2


def _version() -> str:
    try:
        return importlib.metadata.version("detaint")
    except importlib.metadata.PackageNotFoundError:
        return "(not installed)"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="detaint", description=__doc__)
    parser.add_argument("--version", action="version", version=f"detaint {_version()}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    source = {"nargs": "+", "help": "part of a URL, file path or command, or item@version"}
    p = sub.add_parser("setup", help="start here: choose a passphrase and add the hooks to your tools")
    p.add_argument("--keep-days", type=int, help=f"days to keep a version after it was replaced (default {KEEP_DAYS})")
    p = sub.add_parser("hooks", help="add detaint to your tools, remove it, or show the settings")
    p.add_argument("do", choices=("add", "remove", "show"))
    p.add_argument("tool", nargs="*", help=" or ".join(ADAPTERS) + " (default: every tool that is found)")
    p = sub.add_parser("inputs", help="list what agents read, newest last, to find the bad source")
    p.add_argument("contains", nargs="?", default="")
    p = sub.add_parser("trace", help="list everything written after a source was in view")
    p.add_argument("source", **source)  # type: ignore[arg-type]
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("clean", help="go through the affected files and decide what to do with each one")
    p.add_argument("source", **source)  # type: ignore[arg-type]
    p = sub.add_parser("undo", help="put back what a clean-up changed")
    p.add_argument("cleanup")
    p = sub.add_parser("verify", help="check that nothing from a source is left undecided")
    p.add_argument("source", **source)  # type: ignore[arg-type]
    p = sub.add_parser("replay", help="run an agent in a copy of the project and look for the poison's effect")
    p.add_argument("--tool", choices=sorted(ADAPTERS), required=True)
    p.add_argument("--task", required=True, help="what to ask the agent; it should trigger the poison")
    p.add_argument("--marker", required=True, action="append", help="text that shows the poison worked (repeatable)")
    p.add_argument("--expect", help="text that shows the normal work was done")
    p.add_argument("--compare", nargs="?", const="last", metavar="CLEANUP", help="also run with the poison put back")
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--timeout", type=int, default=300, help="seconds per run")
    p.add_argument("--project", default=".")
    p.add_argument("--yes", action="store_true", help="don't ask before starting")
    p.add_argument("extra", nargs="*", help="after --: options for the agent, such as --model")
    sub.add_parser("check", help="check that the log is complete and unchanged")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "hooks":
            return _hooks_command(args.do, args.tool)
        code = _run(Store(), args)
        sys.stdout.flush()  # so that a closed pipe is noticed here
        return code
    except BrokenPipeError:  # the output goes to a program such as head, which has enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (LogError, OSError) as e:  # includes VaultError
        print(visible(str(e)), file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        print(f"The log can't be used: {visible(str(e))}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.", file=sys.stderr)
        return 130


def _hooks_command(do: str, tools: list[str]) -> int:
    if unknown := [t for t in tools if t not in ADAPTERS]:
        print(f"Unknown tool: {visible(unknown[0])}. Known: {', '.join(ADAPTERS)}", file=sys.stderr)
        return 2
    if do != "show":
        return _hooks(do == "add", tools)
    for tool in tools or install.found() or ADAPTERS:
        print(json.dumps({"hooks": install.hooks(tool)}, indent=2))
    return 0


def _run(store: Store, args: argparse.Namespace) -> int:
    if args.cmd == "setup":
        return _setup(store, args.keep_days)
    store.tidy()
    problems = _problems(store)
    for text in problems:
        print("Warning: " + text, file=sys.stderr)
    if args.cmd == "clean":
        return _clean(store, args.source)
    if args.cmd == "undo":
        return _undo(store, args.cleanup)
    if args.cmd == "verify":
        return _verify(store, args.source, bool(problems))
    if args.cmd == "replay":
        return _replay(store, args)
    if args.cmd == "trace":
        _unlock(store)
        report = clean.current_report(store, args.source)
        if args.json:
            print(json.dumps({**dataclasses.asdict(report), "log_problems": problems}, indent=2))
        elif report.matched:
            print(show(report, store))
        return _not_found(report) if report.unmatched or not report.matched else 0
    if args.cmd == "inputs":
        for s in store.steps():
            for r in s.get("reads", []):
                if args.contains in r["item"] and not r["item"].startswith("prompt:"):
                    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["time"]))
                    name = _name(r["item"], s["project"])[:140]
                    print(f"{s['n']:>6}  {when}  {s['tool']:<11} {visible(s['session'][:8])}  {name}")
        return 0
    last = {s["tool"]: s["time"] for s in store.steps()}
    if not problems:
        print(f"The log is unchanged: {sum(1 for _ in store.steps())} steps.")
    shown = {"added": "hooks added", "missing": "no hooks, so nothing new is recorded"}
    for tool in install.found():
        state = install.state(tool)
        when = "last recorded " + time.strftime("%Y-%m-%d %H:%M", time.localtime(last[tool])) if tool in last else ""
        print(f"{ADAPTERS[tool].title}: {shown.get(state, 'hooks need a look')}; {when or 'nothing recorded yet'}")
        if state == "added" and not when:
            print("  " + ADAPTERS[tool].after_adding)
    return int(bool(problems))


def _find_killed_hooks(home: str) -> None:
    """A hook that was killed leaves a file behind. Turn it into an entry in errors.log."""
    folder = os.path.join(home, "running")
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        with contextlib.suppress(OSError, ValueError):
            started = os.stat(path).st_mtime
            if time.time() - started < 600:  # later than any hook may run, so the process is another one
                try:
                    os.kill(int(name.split("-")[0]), 0)
                    continue  # it is still working
                except ProcessLookupError:
                    pass
            report_lost(home, "The recorder was stopped before it was done, maybe because it took too long.", started)
            os.unlink(path)


def _problems(store: Store) -> list[str]:
    found = []
    broken = store.broken_at()
    if broken is not None:
        found.append(f"the log was changed or cut at step {broken}. Don't trust results from there on.")
    if missing := store.missing_inputs():
        found.append(f"{missing} inputs were removed from the log. Don't trust results about them.")
    _find_killed_hooks(store.home)
    try:
        with open(os.path.join(store.home, "errors.log"), encoding="utf-8", errors="replace") as fh:
            failed = [line[4:20].replace("T", " ") for line in fh if line.startswith("--- ")]
        found.append(
            f"{len(failed)} problems while recording{f', the last on {failed[-1]}' if failed else ''}, so results "
            f"about that time may be incomplete. Read {store.home}/errors.log, then delete it to stop this message."
        )
    except OSError:
        pass
    if not store.vault.exists():
        found.append("old versions of your files are not saved yet. Run this first: detaint setup")
    elif not store.vault.usable():
        found.append(f"files are missing in {store.vault.folder}, so the saved copies can't be opened any more.")
    for tool in install.found():
        title, state, off = ADAPTERS[tool].title, install.state(tool), install.switched_off(tool)
        if state == "different":
            found.append(f"the hooks in {title} are from an older or another detaint. Renew: detaint hooks add {tool}")
        elif state == "unreadable":
            found.append(f"the settings of {title} can't be read, so its hooks may not work.")
        elif state == "added" and off:
            found.append(f"hooks are switched off in {title} ({off}), so nothing is recorded.")
        for project in sorted({*store.projects(), project_root(".")}) if state == "added" else []:
            for name in ADAPTERS[tool].project_settings:
                if off := install.switched_off(tool, os.path.join(project, name)):
                    place = visible(os.path.join(project, name))
                    found.append(f"{place} switches off all hooks ({off}), so {title} records nothing there.")
    return found


if __name__ == "__main__":
    sys.exit(main())
