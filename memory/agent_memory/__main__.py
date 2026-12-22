"""The owner's command line, and the way to start a server for an assistant."""
import argparse
import sys

from .store import Memory, NotAllowed, NotFound, Undecided
from .tools import on_hold, show


def _parser():
    parser = argparse.ArgumentParser(prog="agent-memory", description=__doc__)
    parser.add_argument("file", help="the memory file")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, about, *numbers):
        sub = commands.add_parser(name, help=about)
        for n in numbers:
            sub.add_argument(n, type=int)
        return sub

    command("init", "start an empty memory")
    sub = command("allow", "set which labels an assistant has")
    sub.add_argument("who")
    sub.add_argument("labels", nargs="*")
    command("remove", "shut an assistant out").add_argument("who")
    command("find", "search everything").add_argument("words", nargs="+")
    command("open", "read an entry and what it is linked to", "number")
    sub = command("add", "add an entry as the owner")
    sub.add_argument("text", help="the text, or - to read it from standard input")
    sub.add_argument("--label", action="append", help="limit who may see it; a replacement"
                     " otherwise keeps the limits of what it replaces")
    sub.add_argument("--no-limits", dest="label", action="store_const", const=[],
                     help="let every assistant see it")
    sub.add_argument("--replaces", type=int, action="append", default=[])
    sub.add_argument("--dated", help="when it happened, such as 2026-12-22")
    command("withdraw", "take back any entry", "number").add_argument("reason", nargs="?", default="")
    command("widen", "drop one label from one entry", "number").add_argument("label")
    command("held", "list everything on hold")
    sub = command("erase", "destroy the words of an entry", "number")
    sub.add_argument("--also", type=int, nargs="*", default=[], help="erase these as well")
    sub.add_argument("--keep", type=int, nargs="*", default=[], help="leave these as they are")
    sub = command("serve", "serve one assistant over MCP on standard input and output")
    sub.add_argument("who")
    sub.add_argument("--job", help="continue a named job; otherwise each start is a new one")
    sub.add_argument("--label", action="append", default=[], help="limit everything it writes")
    return parser


def _details(entry):
    numbers = lambda ns: " ".join(f"#{n}" for n in ns) or "nothing"
    return (f"{show(entry)}\nlimited to: {' '.join(entry.labels) or 'no limits'}"
            f"\nrests on: {numbers(entry.rests_on)}\nreplaces: {numbers(entry.replaces)}")


def _run(args):
    if args.command == "serve":
        from .server import build
        build(Memory(args.file).session(args.who, args.job, args.label)).run("stdio")
        return
    owner = Memory(args.file, create=args.command == "init").owner()
    match args.command:
        case "init":
            print(f"Ready: {args.file}")
        case "allow":
            owner.allow(args.who, args.labels)
            print(f"{args.who} now has: {' '.join(args.labels) or 'unlimited entries only'}")
        case "remove":
            owner.remove(args.who)
            print(f"{args.who} is shut out.")
        case "find":
            print("\n".join(map(show, owner.find(" ".join(args.words)))) or "Nothing found.")
        case "open":
            entry, around = owner.open(args.number)
            print("\n".join([_details(entry), "", "Around it:", *map(show, around)]))
        case "add":
            text = sys.stdin.read() if args.text == "-" else args.text
            added = owner.add(text, args.replaces, args.dated, args.label)
            print(f"Saved as #{added.number}." + on_hold(added.held))
        case "withdraw":
            held = owner.withdraw(args.number, args.reason)
            print(f"Withdrawn #{args.number}." + on_hold(held))
        case "widen":
            owner.widen(args.number, args.label)
            print(f"#{args.number} no longer needs {args.label}.")
        case "held":
            print("\n".join(map(show, owner.held())) or "Nothing is on hold.")
        case "erase":
            clean = owner.erase(args.number, args.also, args.keep)
            print("Erased. Backups and copies of the file are not touched.")
            if not clean:
                print("Another program is using the memory. Close it and run any erase again, "
                      "or old words may stay in the -wal file.")


def main():
    args = _parser().parse_args()
    try:
        _run(args)
    except Undecided as undecided:
        print("Nothing was erased. These rest on it or share its words. Put each after"
              " --also or --keep:\n", *map(show, undecided.entries), sep="\n")
        sys.exit(1)
    except FileNotFoundError:
        sys.exit(f"There is no memory at {args.file}. Start one with init.")
    except (NotFound, NotAllowed, ValueError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
