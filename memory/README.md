# Agent Memory

A small memory that any assistant can use. It is one log that is never edited, two kinds of
link, and four commands. It does not import or need Work Agent, the rest of this repository.

- **Rests on** is recorded by the code when an assistant opens an entry and then writes something.
- **Replaces** is recorded when an entry takes over from an older one.

Whether an entry is current, replaced or on hold is worked out from those links on every read.
There are no summaries, no background jobs and no model inside.

## Start

Python 3.11 or later. The library and the owner's commands need nothing else; serving assistants
over MCP needs the `mcp` extra.

```sh
pip install './memory[mcp]'
agent-memory work.db init
agent-memory work.db allow purchasing plan quotes     # an assistant, and the labels it may see
agent-memory work.db allow logistics plan
agent-memory work.db add "Plan: 10 units in 2 shipments" --label plan
agent-memory work.db serve purchasing                 # one assistant, one job, over MCP
```

Point any MCP client at the `serve` command, and start one server per conversation. From Python:

```python
from agent_memory import INSTRUCTIONS, TOOLS, Memory, run

session = Memory("work.db").session("purchasing")
run(session, "find", {"words": "shipments"})   # the text to hand back to the model
```

`INSTRUCTIONS` is everything the model is told: [100 words](agent_memory/instructions.txt).
`TOOLS` describes the four commands in the form most model APIs take.

## What the code enforces

| Rule | How |
| --- | --- |
| Access | An entry is visible only to assistants with all of its labels. Hidden and missing entries get the same answer, and numbers are random, so gaps say nothing. |
| Limits travel | Whatever a job writes inherits the labels of everything it opened or found, and of what it replaces. Neighbours, suggestions and held work are listed without their words when showing them would add a limit. The owner can `widen` one entry. |
| Holds | When a source is replaced or withdrawn, everything resting on it is on hold, however far down. A hold clears when someone opens the change and then writes a version that replaces the held one. Replacing a held entry, or opening it and copying it, does not clear it unless the change was opened too. |
| The owner's word | No assistant can write as the owner, or replace or withdraw an owner entry. |
| History | The database refuses edits and deletes. `open` shows the owner what an entry said, who wrote it and what replaced it. |
| Erasing | `erase` first lists everything that rests on the entry or repeats its words, and does nothing until each is put under `--also` or `--keep`. The words then leave the database file. |

Cards from `find` never show a whole entry, because only opening one records that work rests on it.

Programs that act on an entry should do it inside `session.release(number, to=[...])`. That checks
again that it is current and that the readers may see it, and nothing can change until it finishes.

## Limits

- **Keep the file out of an assistant's reach.** Someone who can open the file, or run the owner's
  commands, is not bound by the rules. An assistant that can run shell commands should reach
  memory through a server running as another user, for example with `sudo -u memory` allowed for
  that one exact `serve` command, or in a container.
- The code knows what an assistant was shown *in this job*. Give each conversation its own job, and
  do not carry text between jobs outside the memory. Some MCP clients restart a server in the middle
  of a conversation, which would start a new job and lose its links and limits. Pass `--job` with a
  name for the conversation to carry on where it left off.
- Anything added with the owner's command line counts as the owner's word, instructions included. Give
  email and other people's text to an assistant's session, such as one named `mail`, instead.
- Work based only on a card inherits its limits but does not go on hold with it. That includes words
  copied from the card of a held entry, unless the new entry is saved as replacing it.
- A new entry that matters to finished work but replaces nothing does not put that work on hold.
- A replacement hidden from a reader still shows that something changed, without saying what.
- Holds depend on someone recording that a fact was replaced. `add` answers with the five closest
  entries to prompt for it. No model has been tried on this yet.
- Search matches words, not meanings. Its ranking counts hidden entries too, so the order of results
  can hint that a word appears in one. It never shows which entry or what it says.
- Erasing finds repeated wording and recorded links, not a loose retelling elsewhere. It does not
  reach backups or copies of the file.

## Tests

From this folder, with no model and no network:

```sh
python -m unittest discover -s tests -t .
python -m tests.speed          # timings from 10 to 100,000 entries, about two minutes
```

`tests/test_two_clients.py` is the worked example of two assistants and one correction.
`tests/test_random.py` compares 300 random histories with a separate, slower version of the rules.
