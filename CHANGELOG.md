# Changelog

All notable changes are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/), and the
project uses [Semantic Versioning](https://semver.org/). Before 1.0, any version can change how things work.

## [0.1.0] - 2026-12-22

First public version, for early testers.

### Added

- **Record** what Claude Code and Codex read and write, with hooks that `detaint setup` adds after asking.
- **Trace** everything that was written after a poisoned input was in view, across both tools.
- **Clean up** file by file: restore the old version, take out one change, or remove only the poisoned lines. `undo` puts
  it back.
- **Verify** that nothing is left undecided, and **replay** a task with the real agent to see whether the poison still works.
- Saved copies are encrypted with a key that the recorder can't read, and deleted after 90 days.
