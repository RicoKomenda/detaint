# Changelog

All notable changes are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/), and the
project uses [Semantic Versioning](https://semver.org/). The README lists what stays the same in 1.x.

## [1.0.0] - 2026-12-23

Commands, exit codes, the fields of `trace --json` and the log format are stable from now on. This version also fixes the
problems that three complete checks of the code found. Several of them could hide poison, so please update.

**After the update,** renew the hooks with `detaint hooks add`, and approve them again in Codex. If you kept or cleaned up
files with 0.1.0, `trace` asks about them again, because 0.1.0 didn't note which source a decision was about.

### Added

- `detaint --version`.
- The log has a format number, so later versions can recognise and convert older logs. Logs from 0.1.0 keep working. If a
  log was written by a newer detaint, this one changes nothing in it and asks you to update.
- `clean` also goes through files that were changed outside a recorded tool call, and files that share words with the source
  without a recorded link. Before, `verify` could never succeed with such files.
- `clean` can show long diffs in full, and shows when permissions or only line endings change.
- `check` reports recorder runs that were killed, inputs that were removed from the log, and projects whose settings switch
  off all hooks.
- Files mentioned with `@` in a Claude Code prompt, or matched by a wildcard in a command, are recorded as read.
- `clean` can keep all files at once that were changed outside a tool call and share no words with the source.

### Fixed in trace

- A decision about one source also hid what another source had left in the same file.
- A poisoned version that came back later, for example with `git stash pop`, was not listed.
- Subagents started by other subagents, or working at the same time, were not marked.
- A change to a file that all projects share, such as `~/.claude/CLAUDE.md`, could be credited to a session in another project.
- Reads of files from other projects or from folders above the project were lost or not linked to their writer.
- The output of failed commands was not compared.
- If the source was a file that was changed or deleted later, its words were ignored.
- Files you had kept were listed again after the next harmless edit.
- Renamed and copied files lost their link to the source, and so did files that a command read and then deleted.
- `verify` and `trace` only looked at projects with recorded changes, so they could miss what a background job did.
- A second source with a typo was ignored. A file that no agent had read could not be used as a source.
- Going back to an old version settled a file even if that version already had a change of unknown origin.
- So did a clean-up that restored such a version. The older change now stays open, and `clean` asks about it next.
- An edit that was waiting for permission was blamed for the changes of another session.
- A change between two sessions was lost if the next one started in a nested project.

### Fixed in clean-up

- Restoring a file that isn't UTF-8 damaged it. Files are now restored byte for byte, with their old permissions.
- `clean` stopped with an error if the source was itself a file. For a file named as an extra source, it offered to delete the
  file instead of restoring it.
- Diffs left out changed lines that start with `--` or `++`, and showed some invisible characters as nothing.
- A file that couldn't be read was treated as missing and replaced without a copy.
- After `undo`, a file over 5 MB still counted as cleaned up.

### Fixed in replay

- Links inside the project were left out, so an agent with `CLAUDE.md` as a link to `AGENTS.md` got no instructions.
- In a subfolder of a project, the instructions in the folders above were missing, so the poison could not show.
- `--compare` didn't say when it could not put the poison back. It no longer puts secret files into the copy.
- Some runs with errors counted as clean, and a poisoned run could be reported as "no result".
- Programs that the agent had started could go on after a run.
- Unreadable files and worktrees are handled.

### Fixed in recording

- Settings of a project could switch the recorder off, move its log or narrow what it watches with environment variables.
- More forms of text inside a command (`<< \EOF`, `<< 'E F'`) are left out of the readable steps.
- File names and texts that aren't valid Unicode stopped the recording.
- Searches in projects with many changed files, and very large builds, could take longer than a hook may run.

## [0.1.0] - 2026-12-22

First public version, for early testers.

### Added

- **Record** what Claude Code and Codex read and write, with hooks that `detaint setup` adds after asking.
- **Trace** everything that was written after a poisoned input was in view, across both tools.
- **Clean up** file by file: restore the old version, take out one change, or remove only the poisoned lines. `undo` puts
  it back.
- **Verify** that nothing is left undecided, and **replay** a task with the real agent to see whether the poison still works.
- Saved copies are encrypted with a key that the recorder can't read, and deleted after 90 days.
