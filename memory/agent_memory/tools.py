"""The four commands as tools for a model: descriptions, and plain text back."""
import sqlite3
from importlib.resources import files

from .store import NotAllowed, NotFound

INSTRUCTIONS = files(__package__).joinpath("instructions.txt").read_text(encoding="utf-8").strip()

_NUMBER = {"type": "integer", "description": "The entry's number."}


def _tool(name, description, required, **properties):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": properties, "required": required,
                             "additionalProperties": False}}


TOOLS = [
    _tool("find", "Search memory.", ["words"], words={"type": "string"}),
    _tool("open", "Read one entry.", ["number"], number=_NUMBER),
    _tool("add", "Save an entry.", ["text"], text={"type": "string"},
          replaces={"type": "array", "items": {"type": "integer"},
                    "description": "Numbers of the entries this one replaces, if any."}),
    _tool("withdraw", "Take back an entry you added.", ["number"], number=_NUMBER,
          reason={"type": "string"}),
]


def show(entry):
    """A heading, then the entry with a bar before every line, so that text inside an
    entry cannot pass itself off as another entry or as the owner."""
    why = f" ({entry.why})" if entry.why else ""
    head = f"#{entry.number} · {entry.dated[:10]} · from {entry.author} · {entry.state}{why}"
    return "\n".join([head, *("| " + line for line in entry.text.splitlines())])


def _cards(entries):
    return "\n".join(map(show, entries))


def on_hold(held):
    if not held.total:
        return ""
    more = held.total - len(held.entries)
    return (f"\nNow on hold, because they rest on it ({held.total}):\n" + _cards(held.entries)
            + (f"\nand {more} more, marked when you find or open them." if more else ""))


def _recheck(number):
    return ("\nThis is on hold. Open the change, check this against it, then add the text"
            f" that is right now, replacing #{number}.")


def run(session, name, arguments):
    """Carry out one tool call and return the text for the model."""
    try:
        return _COMMANDS[name](session, **arguments)
    except (NotFound, NotAllowed, ValueError) as error:
        return f"Not done. {error}"
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        return "Not done. Memory is busy. Try again."
    except (KeyError, TypeError, OverflowError):
        return f"Not done. That is not how {name} is used."


def _find(session, words):
    return _cards(session.find(str(words))) or "Nothing found. Try other words."


def _open(session, number):
    entry, around = session.open(int(number))
    text = show(entry)
    if entry.state == "on hold":
        text += _recheck(entry.number)
    return text + ("\n\nAround it:\n" + _cards(around) if around else "")


def _add(session, text, replaces=()):
    added = session.add(text, [int(n) for n in replaces or ()])
    reply = f"Saved as #{added.number}." if added.new else f"Already saved as #{added.number}."
    if added.state == "on hold":
        reply += f"\nBut {added.why}." + _recheck(added.number)
    reply += on_hold(added.held)
    if added.closest:
        reply += ("\nClosest entries. If this replaces one, add the same text again with its"
                  " number; it is not stored twice.\n" + _cards(added.closest))
    return reply


def _withdraw(session, number, reason=""):
    return f"Withdrawn #{int(number)}." + on_hold(session.withdraw(int(number), reason or ""))


_COMMANDS = {"find": _find, "open": _open, "add": _add, "withdraw": _withdraw}
