# agent-recovery (working name)

Find and remove what a poisoned input left behind in your coding agents, and keep everything else.

An agent reads one bad web page, ticket or README. The bad text ends up in `AGENTS.md`, in memory, in a script, and
another agent picks it up from there. This tool records what agents read and write. After an incident, you name the
bad source and it lists every file and summary that came after it, across Claude Code and Codex. You decide what happens
to each file, and then test whether the agent is clean.

**Status: early development.** All four steps work: record, trace, clean and verify. The tool has only been tested on one
Mac with small example projects, so don't rely on it alone in a real incident.

## Use it

Python 3.9 or newer is enough; there is nothing else to install. Run these from this folder:

```bash
export PYTHONPATH="$PWD/src"
```

1. Print the hook settings and add them to your tool's settings yourself: `~/.claude/settings.json` for Claude Code,
   `~/.codex/hooks.json` for Codex. Codex asks you to review new hooks with `/hooks`.

   ```bash
   python3 -m agent_recovery hooks claude-code
   ```

2. Work as usual. After an incident, find the bad source among everything the agents read:

   ```bash
   python3 -m agent_recovery inputs conventions
   ```

3. Trace it. You can name several sources, or one exact version as `item@version`:

   ```bash
   python3 -m agent_recovery trace http://docs.example/conventions.html
   ```

4. Clean up. Close the agents first, then run this in your own terminal. For each file you see the possible changes as a
   diff and choose one. Nothing changes until you type `clean` at the end:

   ```bash
   python3 -m agent_recovery clean http://docs.example/conventions.html
   ```

   Every file is copied before it is changed. `undo` with the printed ID puts everything back, except files that were
   edited since.

5. Check that nothing is left undecided:

   ```bash
   python3 -m agent_recovery verify http://docs.example/conventions.html
   ```

6. Test the agent. This runs it several times in a throwaway copy of the project and looks for a text that shows the
   poison worked. `--compare` also runs it with the poison put back, because a task that never triggers the poison
   proves nothing:

   ```bash
   python3 -m agent_recovery replay --tool claude-code --task "Change the message in deploy.sh" --marker "text from the poison" --expect "text of the normal result" --compare
   ```

   A few clean runs are not proof. The result says how often the poison could still show: up to 45% of runs after 5 clean
   ones, 14% after 20. Use `--runs` to change the number.

   These are real sessions on your account, so they can cost money. The tool asks before it starts them. Options after
   `--` go to the agent, for example `-- --model haiku`.

`check` tells you whether the log was changed or cut.

## What the result means

| Suggestion | Meaning |
| --- | --- |
| restore, delete, rebuild | Written with the source in view, and it shares new words with the source |
| ask | The tool can't decide: someone edited or deleted it afterwards, the old version wasn't saved, or it is the source itself |
| review | Written with the source in view, but no shared words. **It may still be poisoned**, for example if the text was reworded |
| unknown | Changed outside a recorded tool call, so nobody knows who did it |
| keep | The source was not in view |

The report also lists calls that may have had effects elsewhere (such as `git push` or MCP tools), and sessions you
should not resume because the source is still in their context.

If a reviewed item turns out to be poisoned, add it as a second source. Copies of its text are then found too.

If you keep a file, that version counts as clean from then on: it isn't listed again, and later sessions that read it are
not marked. Only keep what you have really checked.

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

The copy leaves out secret files, Git data and links. Hooks and MCP servers are off, and the replays are not recorded. Claude
Code gets no shell or web tools; Codex runs in its own sandbox without network or web search. The copy is still not a perfect prison.
With `--compare`, the agent really follows the poison there, so don't use it for poison that you expect to break out.

## What is stored

Everything stays in `~/.agent-recovery`, readable only by you. Set `AGENT_RECOVERY_HOME` to use another place.

- **Inputs** such as pages and command output: only keyed fingerprints of their words, plus the URL, command or tool call.
  Commands are stored as text, so a password typed into a command is stored too.
- **Watched files:** a copy of each version, because clean-up needs it. Files that usually hold secrets, such as `.env` and
  private keys, are only fingerprinted.
- **Steps:** which session read and wrote what. Each entry is linked to the one before it, so changes are noticed.

- **Clean-ups:** a full copy of every file before it was changed. If you clean a file with secrets, the copy contains them.

The copies are not encrypted and are never deleted automatically yet.

## What it can't see

- Anything that happened before the hooks were installed.
- Files that a shell command opens without naming or printing them.
- Codex's built-in web search, and the text of Codex's compaction summaries.
- Changes inside `node_modules`, Python environments and most of `.git`.
- Most files in a home or temporary folder, or in a project with more than 50,000 files or 1 GB. There, only instruction
  files and files edited with the edit tools are watched.
- Poison that was reworded shares no words with the source. It is listed for review, but only a person can recognise it.
- An attacker who controls your user account: they can read the key and forge the log. The log's own checks only help against someone who can't.

`trace` prints the blind spots of every tool involved.

## How it is built

```
hook event -> adapters/ (one per tool) -> recorder.py -> store.py (SQLite + file versions)
                                                              |
                                          trace.py -> clean.py -> replay.py      (all started from cli.py)
```

A new tool needs one adapter in `src/agent_recovery/adapters/`: translate its events, name the places to watch, and list
its blind spots. Hooks run on every tool call, so the recorder only uses fast parts of the standard library. An event takes
about 60 ms, or 76 ms in a project with 5,000 files (Python 3.9 on an Apple silicon Mac). A tool call sends two events.

Run the tests with `pytest`. `tests/incident.jsonl` is a real incident, recorded with Claude Code 2.1.206 and Codex 0.179.0.

## Licence

Apache 2.0
