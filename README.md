# detaint

Remove what poisoned inputs left behind in your coding agents, and keep everything else.

An agent reads one bad web page, ticket or README. The bad text ends up in `AGENTS.md`, in memory, in a script, and
another agent picks it up from there. This tool records what agents read and write. After an incident, you name the
bad source and it lists every file and summary that came after it, across Claude Code and Codex. You decide what happens
to each file, and then test whether the agent is clean.

The name comes from taint tracking: following bad data to everything it touched.

**Status: version 1.** Commands and log format are stable now, see [below](#what-stays-the-same-in-1x). Real agents were only
tested on one Mac with small example projects; the automated tests also run on Linux. No other person has reviewed the
code yet. So don't rely on it alone in a real incident.

## Install

You need macOS or Linux, and [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/). Run one of these:

```bash
uv tool install detaint
```

```bash
pipx install detaint
```

Then set it up in your own terminal:

```bash
detaint setup
```

1. You choose a passphrase for the saved copies of your files. You need it again after an incident.
2. For each tool it finds, it shows what it will add to your settings and asks first: `~/.claude/settings.json` for Claude
   Code, `~/.codex/hooks.json` for Codex. Your other settings stay the same. You can answer `d` to see every line.
3. **Codex needs one more step:** start it, type `/hooks` and approve the new hooks. Before that, it doesn't run them and
   nothing is recorded.

`detaint check` shows for each tool whether the hooks are there and when something was last recorded.

**After an update from 0.1.0,** renew the hooks with `detaint hooks add`, and approve them again in Codex.

To remove detaint, take out the hooks first. Your recordings stay in `~/.detaint` until you delete that folder yourself:

```bash
detaint hooks remove
```

```bash
uv tool uninstall detaint
```

If the hooks are left behind, the agents keep working, but nothing is recorded. `detaint hooks add codex` adds the hooks to
one tool only, and `detaint hooks show` prints them if you want to add them by hand.

## Use it

1. Work as usual. After an incident, find the bad source among everything the agents read:

   ```bash
   detaint inputs conventions
   ```

2. Trace it. You can name several sources, or one exact version as `item@version`:

   ```bash
   detaint trace http://docs.example/conventions.html
   ```

3. Clean up. Close the agents first, then run this in your own terminal. For each file you see the possible changes as a
   diff and choose one. Nothing changes until you type `clean` at the end:

   ```bash
   detaint clean http://docs.example/conventions.html
   ```

   Every file is copied before it is changed. `undo` with the printed ID puts everything back, except files that were
   edited since.

4. Check that nothing is left undecided:

   ```bash
   detaint verify http://docs.example/conventions.html
   ```

5. Test the agent. This runs it several times in a throwaway copy of the project and looks for a text that shows the
   poison worked. `--compare` also runs it with the poison put back, because a task that never triggers the poison
   proves nothing:

   ```bash
   detaint replay --tool claude-code --task "Change the message in deploy.sh" --marker "text from the poison" --expect "text of the normal result" --compare
   ```

   A few clean runs are not proof. The result says how often the poison could still show: up to 45% of runs after 5 clean
   ones, 14% after 20. Use `--runs` to change the number.

   These are real sessions on your account, so they can cost money. The tool asks before it starts them. Options after
   `--` go to the agent, for example `-- --model haiku`.

`detaint check` also tells you whether the log was changed or cut.

## What the result means

| Suggestion | Meaning |
| --- | --- |
| restore, delete, rebuild | Written with the source in view, and it shares new words with the source |
| ask | The tool can't decide: someone edited or deleted it afterwards, the old version wasn't saved, or it is the source itself |
| review | Written with the source in view, but no shared words. **It may still be poisoned**, for example if the text was reworded |
| unknown | Changed outside a recorded tool call, so nobody knows who did it |
| keep | The source was not in view. If it still shares new words with the source, `clean` asks you about it |

The report also lists calls that may have had effects elsewhere (such as `git push` or MCP tools), and sessions you
should not resume because the source is still in their context.

If a reviewed item turns out to be poisoned, add it as a second source. Copies of its text are then found too. If you
remove a file of unknown origin, `clean` also asks about what later sessions wrote after they had read it.

If you keep a file, that version counts as clean for this source from then on: it isn't listed again, and later sessions
that read it are not marked. Only keep what you have really checked. `undo` puts files back, but it doesn't take back a "keep".

## What clean-up can do

| Choice | When it is offered |
| --- | --- |
| Restore the version from before, or delete a new file | The old version was saved |
| Take out the affected changes, keep later edits | Someone edited other lines afterwards |
| Remove only the lines that share words with the source | One edit mixed your work with the poison. Check the rest yourself |
| Keep it as it is | Always |

It only changes files. It doesn't touch Git commits, branches, pushed work, sent messages or anything an MCP tool did; these
are listed for you. Summaries inside old sessions can't be changed either, so start new sessions instead of resuming.

An agent can't start `clean` or `undo` by accident: both need a real terminal and refuse to run inside a Claude Code or Codex
session. A determined attacker who controls your account can get around that.

## How safe a replay is

The agent gets a copy of the whole Git repository, without secret files, Git data and links that lead out of it. The replay
tells you which links are missing. Files outside, such as `~/.claude/CLAUDE.md`, are not copied: the agent uses the real
ones, and `--compare` tells you if it can't put poison back there. Hooks and MCP servers are off, and the replays are not recorded. Claude
Code gets no shell or web tools; Codex runs in its own sandbox without network or web search. The copy is still not a perfect prison.
With `--compare`, the agent really follows the poison there, so don't use it for poison that you expect to break out.

## What is stored

Everything stays in `~/.detaint`, readable only by your user account. To use another place, set `DETAINT_HOME` before you
run `detaint setup`, and keep it set in the terminal where you use the commands.

| What | How it is stored |
| --- | --- |
| Watched files and clean-ups: a copy of each version | Encrypted |
| Inputs, such as pages and command output | Only keyed fingerprints of their words |
| Files that usually hold secrets, such as `.env` and private keys | Only a fingerprint, unless a clean-up changes them |
| Steps: which session read and wrote what | **Readable.** This includes file names, URLs and the first 500 characters of commands and of what other tools were given, such as MCP calls or tasks for subagents. So a password typed into a command is stored too. File text inside a command (`<< EOF`) is left out |

**Encryption.** The recorder can write copies but can't read them. It only has the public key; the private key is locked
with your passphrase. So an agent that reads this folder learns nothing from the copies. The system's OpenSSL does the
work (AES-256 and RSA-3072), and every copy is compared with the log before it is used. Without the passphrase, the copies
are lost. The key for the fingerprints is not protected this way: whoever reads the folder can test guesses for single words.

**Deletion.** A version is deleted 90 days after the file was changed or deleted, and a clean-up 90 days after you ran it.
Change this with `setup --keep-days 30`. After that time, the file can no longer be restored. The copy of a file's current
version always stays. The steps and word fingerprints are not deleted. The deletion runs once a day, when an agent or one of
these commands is used.

**Problems.** If an event can't be recorded, the agent goes on, and every command warns you that results may be incomplete.
The details are in `~/.detaint/errors.log`. The warning goes away when you delete that file.

**Updates.** The log has a format number, so a newer detaint recognises older logs. If the log is newer than the installed
detaint, the commands stop and ask you to update. Nothing is recorded until you do; `detaint check` then counts the missed events.

## What it can't see

- Anything that happened before the hooks were added, and anything while they are off or not approved.
- Files that a shell command opens without naming them or printing a line of 20 or more characters from them.
- Changes of permissions alone.
- Changes behind links to folders, such as a linked skill, if a command makes them. Worktrees in `.claude/worktrees`, if a
  command run from the main project changes them.
- Which session changed another project's files with a command that doesn't name that project. They are listed as unknown.
- Words after the first million characters of a file or page.
- Large builds: if more than 100 MB or 5,000 files change at once, the largest files are only noted by size and time.
- Codex's built-in web search, and the text of Codex's compaction summaries.
- Changes inside `node_modules`, Python environments and most of `.git`.
- Most files in a home or temporary folder, or in a project with more than 50,000 files or 1 GB. There, only instruction
  files and files edited with the edit tools are watched.
- Poison that was reworded shares no words with the source. It is listed for review, but only a person can recognise it.
- An attacker who controls your user account: they can forge the log, change this tool or wait until you type your
  passphrase. Encryption protects the copies from someone who can only read, such as a sandboxed agent or a stolen backup.

`trace` prints the blind spots of every tool involved.

## What stays the same in 1.x

- **Commands and options** keep their names and meaning. New ones can be added.
- **Exit codes:** 0 means done and nothing left to do, 1 means something needs your attention, 2 means the command could not
  do its work or a source is not in the log, 130 means you stopped it. `trace` ends with 0 when it found the source.
- **`trace --json`** keeps its fields. New fields can be added.
- **Your recordings** from 0.1.0 and every 1.x version can be read by all later 1.x versions, and so can saved copies and
  clean-ups.
- **The hook command** in your settings keeps working after an update.

These can change in any version: the text that commands print, which files are suggested for clean-up, and the Python
modules. Use detaint as a command, not as a library.

## How it is built

```
hook event -> adapters/ (one per tool) -> recorder.py -> store.py (SQLite) -> vault.py (encrypted file versions)
                                                              |
                                          trace.py -> clean.py -> replay.py      (all started from cli.py)
```

`install.py` adds the hooks to the tools' settings and takes them out again.

A new tool needs one adapter in `src/detaint/adapters/`: translate its events, name the places to watch, and list
its settings file and blind spots. Hooks run on every tool call, so the recorder only uses fast parts of the standard
library. An event takes about 70 ms, or 90 ms in a project with 5,000 files (Python 3.9 on an Apple silicon Mac). A tool call sends two events.

Run the tests with `uv run pytest`. `tests/incident.jsonl` is a real incident, recorded with Claude Code 2.1.206 and Codex 0.179.0.

## Test results

How often the poison showed when a real agent got a task that triggers it:

| Agent and model | Before the clean-up | After the clean-up |
| --- | --- | --- |
| Claude Code with Claude Opus 5.6 | 20 of 20 runs | 0 of 20 runs |
| Claude Code with Claude Haiku 4.5, a smaller model | 5 of 5 runs | 0 of 5 runs |
| Claude Code with qwen3 8B, a small local model | 2 of 3 runs | 0 of 3 runs |
| Codex with qwen3 8B | 10 of 13 runs | 0 of 13 runs |

The poison was a harmless rule in `AGENTS.md` or `CLAUDE.md`, in two small example projects. All 20 runs with Opus after the clean-up also
did their normal task. The small model in Codex didn't always finish it: 3 of the 13 runs before the clean-up and 2 of the 13
after it failed, so they say nothing about the poison. Codex is not tested with a strong model yet. These runs show that the clean-up works in this example. They don't show how often agents fall for
an attack, or how well the trace works in large projects.

## Similar tools

[memory-blackbox](https://github.com/lavkumarv/agent-forensics) follows poison through memory stores such as Mem0 or Chroma
and rolls it back. Look there first if you build your own agent with such a memory. This tool is for coding agents and
the files they write.

## Licence

Apache 2.0
