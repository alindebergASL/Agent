"""The log and the rules.

Entries and links are only ever added. Whether an entry is current, replaced or on
hold is never stored: it is worked out from the links each time someone looks.
"""
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone

SCHEMA = """
create table if not exists entry(
  id integer primary key,              -- order in the log; never shown to anyone
  number integer not null unique,      -- random, so gaps say nothing about hidden entries
  recorded text not null, dated text not null, author text not null, job text,
  body text not null, erased text);
create table if not exists limits(     -- a reader needs every label that has not been released
  entry integer not null, label text not null, released text,
  primary key(entry, label)) without rowid;
create table if not exists link(       -- the child is always the newer entry
  child integer not null, parent integer not null,
  kind text not null check(kind in ('rests_on', 'replaces', 'withdraws')),
  primary key(child, parent, kind), check(child > parent)) without rowid;
create index if not exists link_parent on link(parent, kind);
create table if not exists access(who text primary key, labels text not null);
create table if not exists opened(who text, job text, entry integer,
  primary key(who, job, entry)) without rowid;
create table if not exists carried(who text, job text, label text,
  primary key(who, job, label)) without rowid;
create virtual table if not exists words using fts5(
  body, content='entry', content_rowid='id', tokenize='porter unicode61');

create trigger if not exists entry_fixed before update on entry
  when not (old.erased is null and new.erased is not null and new.body = ''
    and new.id = old.id and new.number = old.number and new.recorded = old.recorded
    and new.dated = old.dated and new.author = old.author and new.job is old.job)
  begin select raise(abort, 'entries are never edited'); end;
create trigger if not exists entry_kept before delete on entry
  begin select raise(abort, 'entries are never deleted'); end;
create trigger if not exists link_fixed before update on link
  begin select raise(abort, 'links are never edited'); end;
create trigger if not exists link_kept before delete on link
  begin select raise(abort, 'links are never deleted'); end;
"""

OWNER = "owner"
MAX_TEXT = 50_000
MAX_HELD = 10
NAME = re.compile(r"[\w.-]{1,64}")
STOP = frozenset(
    "a an the is are was were be been do does did has have had of in on at to for from by with "
    "and or what when where who which how why would could can will it its this that as about".split())

# :may is the reader's labels as JSON, or null for the owner.
SEES = """(:may is null or not exists(select 1 from limits l where l.entry = e.id
  and l.released is null and l.label not in (select value from json_each(:may))))"""
# Withdrawn entries and the notices that withdraw them stay out of searches.
LISTED = """e.erased is null
  and not exists(select 1 from link w where w.parent = e.id and w.kind = 'withdraws')
  and not exists(select 1 from link w where w.child = e.id and w.kind = 'withdraws')"""


class NotFound(LookupError):
    """No such entry, or one this reader may not see. The two are deliberately the same."""


class NotAllowed(PermissionError):
    """The rules do not let this caller do that."""


class Undecided(Exception):
    """Erasing has to wait: the owner has not said what happens to these entries."""

    def __init__(self, entries):
        self.entries = entries
        super().__init__("Nothing was erased. Decide on each of these first: "
                         + ", ".join(f"#{e.number}" for e in entries))


@dataclass(frozen=True)
class Entry:
    number: int
    dated: str
    author: str
    state: str            # current, replaced, on hold, withdrawn, withdrawal or erased
    why: str              # what changed, naming only entries this reader may see
    text: str
    labels: tuple = ()    # these three are filled in for the owner only
    rests_on: tuple = ()
    replaces: tuple = ()


@dataclass(frozen=True)
class Held:
    """Entries on hold because of a change, as far as whoever made it may see."""
    entries: tuple = ()   # cards for the newest few
    total: int = 0


@dataclass(frozen=True)
class Added:
    number: int
    new: bool             # False when the same text was already saved in this job
    state: str            # on hold already if a source changed while the work was under way
    why: str
    held: Held
    closest: tuple        # nearest current entries, in case this one replaces one of them


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"not a usable name: {value!r}")
    return value


def _search_words(text):
    words = list(dict.fromkeys(_words(text)))
    return ([w for w in words if w not in STOP] or words)[:32]


def _card(text):
    """The start of an entry. Never all of it, so relying on one means opening it."""
    text = " ".join(text.split())
    return text[:min(160, len(text) // 2)] + "…"


class Memory:
    """One log in one SQLite file. Several processes may use the same file."""

    def __init__(self, path, create=False):
        path = str(path)
        existed = os.path.exists(path)
        if path != ":memory:" and not existed:
            if not create:
                raise FileNotFoundError(path)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock, self._depth, self._memo = threading.RLock(), 0, {}
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=False)
        tables = {r[0] for r in self.db.execute("select name from sqlite_master")}
        if existed and tables and "entry" not in tables:
            self.db.close()
            raise ValueError(f"{path} belongs to another program.")
        # secure_delete makes erasing overwrite the words on disk. recursive_triggers
        # stops "insert or replace" from slipping past the triggers above.
        for pragma in ("journal_mode=wal", "secure_delete=on", "recursive_triggers=on"):
            self.db.execute(f"pragma {pragma}").fetchall()
        self.db.executescript(SCHEMA)
        if not self.db.execute("select 1 from words_config where k = 'secure-delete'").fetchone():
            self.db.execute("insert into words(words, rank) values('secure-delete', 1)")

    def close(self):
        self.db.close()

    def owner(self):
        """Everything the owner can do. Never hand this to an assistant."""
        return Owner(self, OWNER, None, ())

    def session(self, who, job=None, labels=()):
        """One assistant doing one job. `labels` limit everything it writes in this job.

        Links and limits are gathered per job, so use a new job for each conversation.
        """
        if _name(who).casefold() == OWNER:
            raise NotAllowed("an assistant cannot be the owner")
        session = Session(self, who, _name(job or secrets.token_hex(8)),
                          tuple(sorted(map(_name, labels))))
        with self._tx():
            if not set(session.labels) <= self._may(who):
                raise NotAllowed("an assistant cannot write under a label it does not have")
            # Kept with the job, so that continuing it later cannot lose the limit.
            self.db.executemany("insert or ignore into carried values(?, ?, ?)",
                                [(who, session.job, label) for label in session.labels])
        return session

    # Everything below runs inside one transaction that holds the write lock, so what
    # a caller is told and what is recorded always agree, across processes too.

    @contextmanager
    def _tx(self):
        with self._lock:
            step = self._depth
            self.db.execute(f"savepoint s{step}" if step else "begin immediate")
            self._depth += 1
            self._memo.clear()
            try:
                yield
                self.db.execute(f"release s{step}" if step else "commit")
            except BaseException:
                self.db.execute(f"rollback to s{step}" if step else "rollback")
                raise
            finally:
                self._depth -= 1
                self._memo.clear()

    def _ids(self, sql, *args):
        return [r[0] for r in self.db.execute(sql, args)]

    def _may(self, who):
        """The labels this caller has now, or None for the owner, who sees everything."""
        if who == OWNER:
            return None
        row = self.db.execute("select labels from access where who = ?", (who,)).fetchone()
        if not row:
            raise NotAllowed(f"{who} has no access to this memory")
        return set(json.loads(row[0]))

    def _reader(self, who):
        may = self._may(who)
        return {"may": None if may is None else json.dumps(sorted(may))}

    def _sees(self, who, i):
        sql = f"select 1 from entry e where e.id = :i and {SEES}"
        if who != OWNER:
            sql += (" and e.erased is null and not exists"
                    "(select 1 from link w where w.parent = e.id and w.kind = 'withdraws')")
        return bool(self.db.execute(sql, {"i": i, **self._reader(who)}).fetchone())

    def _find_id(self, who, number):
        ids = self._ids("select id from entry where number = ?", number)
        if not ids or not self._sees(who, ids[0]):
            raise NotFound(f"There is no entry #{number}.")
        return ids[0]

    def _labels(self, i):
        return set(self._ids("select label from limits where entry = ? and released is null", i))

    # Working out the state of an entry.

    def _links(self, i, kind, up):
        key = (i, kind, up)
        if key not in self._memo:
            here, there = ("child", "parent") if up else ("parent", "child")
            self._memo[key] = self._ids(
                f"select {there} from link where {here} = ? and kind = ?", i, kind)
        return self._memo[key]

    def _reach(self, starts, kind, up, done=None):
        """Everything linked to these. Goes no further where `done` is already worked out."""
        seen, todo = set(starts), list(starts)
        while todo:
            for i in self._links(todo.pop(), kind, up):
                if i not in seen and (done, i) not in self._memo:
                    seen.add(i)
                    todo.append(i)
        return seen

    def _replaced_by(self, i, apart_from=None):
        """The newest entries that stand in for this one now. Empty if it still stands."""
        first = [c for c in self._links(i, "replaces", up=False) if c != apart_from]
        for c in sorted(self._reach(first, "replaces", up=False, done="ends"), reverse=True):
            if ("ends", c) not in self._memo:
                ends = set().union(*(self._memo["ends", n]
                                     for n in self._links(c, "replaces", up=False)))
                # A withdrawn replacement does not count, but one that came after it does.
                if not ends and not self._links(c, "withdraws", up=False):
                    ends = {c}
                self._memo["ends", c] = ends
        return set().union(*(self._memo["ends", c] for c in first))

    def _unseen_changes(self, i):
        """Changes to anything this entry rests on that its writer did not open.

        Returns {the change: the source it changed}. Opening the change and writing
        again is what clears a hold, so a hold cannot be passed on by copying.
        """
        for n in sorted(self._reach([i], "rests_on", up=True, done="changes")):  # sources first
            if ("changes", n) in self._memo:
                continue
            sources, found = self._links(n, "rests_on", up=True), {}
            for s in sources:
                rewritten = n in self._links(s, "replaces", up=False)
                changes = {*self._links(s, "withdraws", up=False),
                           *self._replaced_by(s, apart_from=n)}
                found.update(dict.fromkeys(changes, s))
                # A rewrite still rests on whatever the version before it rested on.
                if rewritten or not changes:
                    found = {**self._memo["changes", s], **found}
            self._memo["changes", n] = {c: s for c, s in found.items()
                                        if c != n and c not in sources}
        return self._memo["changes", i]

    def _state(self, who, i):
        number = lambda n: self._ids("select number from entry where id = ?", n)[0]
        shown = lambda ids: ", ".join(f"#{number(n)}" for n in sorted(ids) if self._sees(who, n))
        if self._ids("select 1 from entry where id = ? and erased is not null", i):
            return "erased", ""
        if notices := self._links(i, "withdraws", up=False):
            return "withdrawn", shown(notices)
        if targets := self._links(i, "withdraws", up=True):
            return "withdrawal", f"takes back #{number(targets[0])}"
        if ends := self._replaced_by(i):
            return "replaced", "by " + (shown(ends) or "an entry you may not see")
        if changes := self._unseen_changes(i):
            for change, source in sorted(changes.items(), reverse=True):
                if self._sees(who, change):
                    verb = "withdrawn" if self._links(change, "withdraws", up=True) else "replaced"
                    name = f"#{number(source)}" if self._sees(who, source) else "a source"
                    return "on hold", f"{name} was {verb}, see #{number(change)}"
            return "on hold", "a source changed in a way you may not see; ask the owner"
        return "current", ""

    def _entry(self, who, i, card=False):
        number, dated, author, body = self.db.execute(
            "select number, dated, author, body from entry where id = ?", (i,)).fetchone()
        state, why = self._state(who, i)
        extra = {}
        if who == OWNER and not card:
            numbers = "select number from entry join link on parent = id where child = ? and kind = ?"
            extra = dict(labels=tuple(sorted(self._labels(i))),
                         rests_on=tuple(self._ids(numbers, i, "rests_on")),
                         replaces=tuple(self._ids(numbers, i, "replaces")))
        return Entry(number, dated, author, state, why, _card(body) if card else body, **extra)

    def _held(self, who, among):
        return [i for i in sorted(among)
                if self._sees(who, i) and self._state(who, i)[0] == "on hold"]

    def _search(self, who, text, count):
        words = _search_words(text)
        if not words:
            return []
        rows = self.db.execute(
            f"""select e.id from words cross join entry e on e.id = words.rowid
                where words match :q and {SEES} and {LISTED} order by words.rank limit :n""",
            {"q": " OR ".join(f'"{w}"' for w in words), "n": count, **self._reader(who)})
        return [r[0] for r in rows]


class Session:
    """The four commands, for one caller and one job."""

    def __init__(self, memory, who, job, labels):
        self.memory, self.who, self.job, self.labels = memory, who, job, labels

    def _show(self, ids):
        """Cards. Their words count towards the limits on what this job writes next."""
        if self.who != OWNER:
            for i in ids:
                self.memory.db.executemany("insert or ignore into carried values(?, ?, ?)", [
                    (self.who, self.job, label) for label in self.memory._labels(i)])
        return [self.memory._entry(self.who, i, card=True) for i in ids]

    def _mention(self, ids):
        """Cards nobody asked for. They leave out words that would add to the job's limits."""
        cards, limits = [self.memory._entry(self.who, i, card=True) for i in ids], self._limits()
        return [card if self.who == OWNER or self.memory._labels(i) <= limits
                else replace(card, text="(limited: open it to read it)")
                for i, card in zip(ids, cards)]

    def _limits(self):
        """The labels on whatever this job writes now."""
        return set(self.memory._ids("select label from carried where who = ? and job = ?",
                                    self.who, self.job))

    def _now_held(self, ids):
        held = self.memory._held(self.who, ids)
        return Held(tuple(self._mention(held[::-1][:MAX_HELD])), len(held))

    def find(self, text, count=10):
        with self.memory._tx():
            return self._show(self.memory._search(self.who, text, count))

    def open(self, number):
        """The full entry, then cards for up to two entries either side of it."""
        m = self.memory
        with m._tx():
            i = m._find_id(self.who, number)
            self._show([i])
            if self.who != OWNER:
                m.db.execute("insert or ignore into opened values(?, ?, ?)", (self.who, self.job, i))
            near = []
            for side, order in (("<", "desc"), (">", "asc")):
                near += [r[0] for r in m.db.execute(
                    f"""select e.id from entry e where e.id {side} :i and {SEES} and {LISTED}
                        order by e.id {order} limit 2""", {"i": i, **m._reader(self.who)})]
            return m._entry(self.who, i), self._mention(sorted(near))

    def add(self, text, replaces=(), dated=None):
        """Save an entry. It rests on everything this job opened and on what it replaces,
        and keeps the limits of both."""
        return self._add(text, replaces, dated, None)

    def _add(self, text, replaces, dated, labels):
        m = self.memory
        with m._tx():
            olds = [m._find_id(self.who, n) for n in dict.fromkeys(replaces)]
            for i in olds:
                e = m._entry(self.who, i, card=True)
                if e.author == OWNER != self.who:
                    raise NotAllowed(f"Only the owner can replace #{e.number}.")
                if e.state in ("withdrawal", "withdrawn", "erased"):
                    raise NotAllowed(f"#{e.number} cannot be replaced. Its state is: {e.state}.")
            sources = {*self._opened(), *olds} if self.who != OWNER else set()
            i, new = self._already(text, sources), False
            for old in olds:
                ends = m._replaced_by(old, apart_from=i)
                if ends and all(m._sees(self.who, n) for n in ends):
                    e = m._entry(self.who, old, card=True)
                    raise NotAllowed(f"#{e.number} is already replaced {e.why}. Replace that instead.")
            if labels is None:
                labels = self._writable(self._limits().union(*map(m._labels, olds)))
            if i is None:
                i, new = self._put(text, dated), True
            m.db.executemany("insert or ignore into limits(entry, label) values(?, ?)",
                             [(i, label) for label in labels])
            m.db.executemany("insert or ignore into link values(?, ?, 'rests_on')",
                             [(i, s) for s in sources - {i}])
            m.db.executemany("insert or ignore into link values(?, ?, 'replaces')",
                             [(i, old) for old in olds if old != i])
            m._memo.clear()
            held = self._now_held(m._reach(olds, "rests_on", up=False) - {i, *olds})
            closest = []
            if new and not olds:
                near = [n for n in m._search(self.who, text, 16)
                        if n != i and not m._replaced_by(n)]
                closest = self._mention(near[:5])
            e = m._entry(self.who, i, card=True)
            return Added(e.number, new, e.state, e.why, held, tuple(closest))

    def _opened(self):
        return self.memory._ids("select entry from opened where who = ? and job = ?",
                                self.who, self.job)

    def _already(self, text, sources):
        """Adding the same text again in one job adds to its links; it is not stored twice.
        If it now rests on something newer than itself, it does have to be a new entry."""
        if self.who == OWNER:
            return None
        for i in self.memory._ids("select id from entry where author = ? and job = ? and body = ?"
                                  " and erased is null order by id desc limit 1",
                                  self.who, self.job, text):
            if (all(s <= i for s in sources) and self.memory._sees(self.who, i)
                    and self.memory._state(self.who, i)[0] == "current"):
                return i
        return None

    def _writable(self, labels):
        may = self.memory._may(self.who)
        if may is not None and not labels <= may:
            raise NotAllowed("This job has read something you may no longer see, "
                             "so nothing more can be saved from it. Start a new job.")
        return labels

    def _put(self, text, dated):
        m = self.memory
        if not isinstance(text, str) or not text.strip() or "\0" in text:
            raise ValueError("There is no text to save.")
        if len(text) > MAX_TEXT:
            raise ValueError(f"Too long: {len(text)} characters, and the limit is {MAX_TEXT}. Split it.")
        dated = datetime.fromisoformat(dated).isoformat() if dated else _now()
        while m._ids("select 1 from entry where number = ?",
                     number := 1_000_000 + secrets.randbelow(9_000_000)):
            pass
        i = m.db.execute(
            "insert into entry(number, recorded, dated, author, job, body) values(?, ?, ?, ?, ?, ?)",
            (number, _now(), dated, self.who, self.job, text)).lastrowid
        m.db.execute("insert into words(rowid, body) values(?, ?)", (i, text))
        return i

    def withdraw(self, number, reason=""):
        """Take back an entry. Returns what is now Held."""
        m = self.memory
        with m._tx():
            i = m._find_id(self.who, number)
            e = m._entry(self.who, i)
            if self.who not in (OWNER, e.author):
                raise NotAllowed(f"Only {e.author} or the owner can withdraw #{number}.")
            if e.state in ("withdrawal", "withdrawn", "erased"):
                raise NotAllowed(f"#{number} cannot be withdrawn. To bring something back, add it again.")
            labels = self._writable(self._limits() | m._labels(i))
            notice = self._put(reason if reason.strip() else "No reason given.", None)
            m.db.executemany("insert into limits(entry, label) values(?, ?)",
                             [(notice, label) for label in labels])
            m.db.execute("insert into link values(?, ?, 'withdraws')", (notice, i))
            m._memo.clear()
            return self._now_held(m._reach([i], "rests_on", up=False) - {i})

    @contextmanager
    def release(self, number, to=()):
        """For the program running the assistant: check a piece of work as it goes out.

            with session.release(draft, to=["logistics"]) as text:
                publish(text)

        Refuses unless the entry is current and this caller, and everyone in `to`, may
        still see it. Nothing in the log can change until the block ends, so keep it short.
        """
        m = self.memory
        with m._tx():
            i = m._find_id(self.who, number)
            e = m._entry(self.who, i)
            if e.state != "current":
                raise NotAllowed(f"#{number} is {e.state}{': ' + e.why if e.why else ''}.")
            for other in to:
                if not m._sees(other, i):
                    raise NotAllowed(f"{other} may not see #{number}.")
            yield e.text


class Owner(Session):
    """The same four commands with no limits, and the things only the owner decides."""

    def add(self, text, replaces=(), dated=None, labels=None):
        """Without `labels`, a replacement keeps the limits of what it replaces.
        Give an empty list to let every assistant see it."""
        return self._add(text, replaces, dated,
                         None if labels is None else set(map(_name, labels)))

    def allow(self, who, labels=()):
        """Set the labels an assistant has. This replaces the ones it had."""
        if _name(who).casefold() == OWNER:
            raise NotAllowed("the owner already sees everything")
        with self.memory._tx():
            self.memory.db.execute(
                "insert into access values(?, ?) on conflict(who) do update set labels = excluded.labels",
                (who, json.dumps(sorted(set(map(_name, labels))))))

    def remove(self, who):
        """Shut an assistant out completely. What it wrote stays."""
        with self.memory._tx():
            self.memory.db.execute("delete from access where who = ?", (who,))

    def widen(self, number, label):
        """Let readers see one entry without needing this label."""
        m = self.memory
        with m._tx():
            i = m._find_id(OWNER, number)
            if label not in m._labels(i):
                raise ValueError(f"#{number} is not limited to {label}.")
            m.db.execute("update limits set released = ? where entry = ? and label = ?",
                         (_now(), i, label))

    def held(self):
        """Everything on hold."""
        m = self.memory
        with m._tx():
            changed = m._ids("select distinct parent from link where kind <> 'rests_on'")
            return self._show(m._held(OWNER, m._reach(changed, "rests_on", up=False)))

    def erase(self, number, also=(), keep=()):
        """Destroy the words of an entry, leaving its number, date and author.

        Words travel, so this first gathers everything that rests on the entry, replaced
        it or withdrew it, and anything else in the log that shares a run of five words
        (or all of it, if it is shorter). Looser rewording elsewhere is not detected.
        Until each is listed in `also` or `keep` it raises Undecided and erases nothing.
        Returns False if another program was reading, which can leave old words in the
        file next to the database (-wal) until that program closes. Copies and backups
        of the file are not touched.
        """
        m = self.memory
        if m._depth:
            raise NotAllowed("erasing cannot be part of another step")
        with m._tx():
            targets = {m._find_id(OWNER, n) for n in (number, *also)}
            decided = targets | {m._find_id(OWNER, n) for n in keep}
            bodies = dict(m.db.execute("select id, body from entry where erased is null"))
            touched, todo = set(targets), list(targets & bodies.keys())
            while todo:
                for i in m._ids("select child from link where parent = ?", todo.pop()):
                    if i not in touched:
                        touched.add(i)
                        todo.append(i)
            for target in targets & bodies.keys():
                size = min(5, len(_words(bodies[target])))
                runs = _runs(bodies[target], size)
                touched |= {i for i, body in bodies.items() if runs & _runs(body, size)}
            touched &= bodies.keys()
            if touched - decided:
                raise Undecided([m._entry(OWNER, i) for i in sorted(touched - decided)])
            for i in targets & bodies.keys():
                m.db.execute("insert into words(words, rowid, body) values('delete', ?, ?)",
                             (i, bodies[i]))
                m.db.execute("insert into words(rowid, body) values(?, '')", (i,))
                m.db.execute("update entry set body = '', erased = ? where id = ?", (_now(), i))
        busy = m.db.execute("pragma wal_checkpoint(truncate)").fetchone()[0]
        return not busy


def _words(text):
    return re.findall(r"\w+", text.lower())


def _runs(text, size):
    words = _words(text)
    return {tuple(words[k:k + size]) for k in range(len(words) - size + 1)} if size else set()
