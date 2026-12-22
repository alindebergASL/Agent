"""Random histories, checked against a slow, plain restatement of the rules."""
import random
import re
import unittest

from agent_memory import Memory, NotAllowed, NotFound, run

ACCESS = {"a": {"red", "blue"}, "b": {"red"}, "c": set()}


class Plain:
    """What the rules say, kept in ordinary Python and recalculated from nothing."""

    def __init__(self):
        self.order, self.author, self.labels = [], {}, {}
        self.sources, self.replaced, self.notice = {}, {}, {}

    def put(self, n, who, labels, sources=()):
        self.order.append(n)
        self.author[n], self.labels[n], self.sources[n] = who, set(labels), set(sources)
        self.replaced[n] = []

    def sees(self, who, n):
        return self.labels[n] <= ACCESS[who] and n not in self.notice

    def ends(self, n, skip=None):
        found = set()
        for r in self.replaced[n]:
            if r != skip:
                found |= self.ends(r) or (set() if r in self.notice else {r})
        return found

    def changes(self, n):
        found = set()
        for s in self.sources[n]:
            here = self.ends(s, skip=n) | ({self.notice[s]} if s in self.notice else set())
            found |= here
            if not here or n in self.replaced[s]:
                found |= self.changes(s)
        return found - self.sources[n] - {n}

    def state(self, n):
        if n in self.notice:
            return "withdrawn"
        if n in self.notice.values():
            return "withdrawal"
        return "replaced" if self.ends(n) else "on hold" if self.changes(n) else "current"


class RandomHistories(unittest.TestCase):
    def test_states_limits_and_leaks(self):
        seen_states = {}
        for seed in range(300):
            with self.subTest(seed=seed):
                self.history(random.Random(seed), seen_states)
        self.assertGreater(min(seen_states.get(s, 0) for s in
                               ("current", "replaced", "on hold", "withdrawn", "withdrawal")), 200)

    def history(self, rnd, seen_states):
        m, plain = Memory(":memory:"), Plain()
        owner = m.owner()
        for who, labels in ACCESS.items():
            owner.allow(who, labels)
        jobs = {}
        for step in range(35):
            who = rnd.choice("aabbc")
            if (who not in jobs) or rnd.random() < .3:
                jobs[who] = (m.session(who), set(), set(), [])
            s, opened, carried, written = jobs[who]
            visible = [n for n in plain.order if plain.sees(who, n)]
            pick = lambda: rnd.choice(visible[-8:])
            action = rnd.choice(["owner", "open", "open", "open", "add", "add", "replace", "replace", "again",
                                 "withdraw", "find"])
            if action == "owner" or not visible:
                labels = rnd.sample(["red", "blue"], rnd.choice([0, 0, 1, 2]))
                plain.put(owner.add(f"word fact {step}", labels=labels).number, "owner", labels)
            elif action == "open":
                n = pick()
                entry, near = s.open(n)
                opened.add(n)
                carried |= plain.labels[n]
                self.unasked(near, plain, carried)
            elif action == "find":
                for e in s.find("word"):
                    carried |= plain.labels[e.number]
            elif action == "withdraw":
                n, by = pick(), rnd.choice([s, owner])
                try:
                    held = by.withdraw(n)
                except NotAllowed:
                    self.assertTrue(by is s and plain.author[n] != who or n in plain.notice.values())
                    continue
                notice = m.db.execute("select number from entry order by id desc").fetchone()[0]
                plain.put(notice, "?", plain.labels[n] | (carried if by is s else set()))
                plain.notice[n] = notice
                if by is s:
                    self.unasked(held.entries, plain, carried)
            else:
                again = action == "again" and written
                olds = [pick()] if action == "replace" or again and rnd.random() < .5 else []
                text = rnd.choice(written)[0] if again else f"word note {step}"
                try:
                    added = s.add(text, olds)
                except NotAllowed:
                    n = olds[0]
                    self.assertTrue(plain.author[n] == "owner" or plain.ends(n)
                                    or n in plain.notice.values())
                    continue
                n, sources = added.number, opened | set(olds)
                labels = carried.union(*(plain.labels[old] for old in olds))
                same = [w for t, w in written if t == text][-1:]
                keep = same and plain.state(same[0]) == "current" and all(
                    plain.order.index(x) <= plain.order.index(same[0]) for x in sources)
                self.assertEqual(added.new, not keep)
                if keep:
                    self.assertEqual(n, same[0])
                    plain.labels[n] |= labels
                    plain.sources[n] |= sources - {n}
                else:
                    plain.put(n, who, labels, sources)
                    written.append((text, n))
                for old in olds:
                    if old != n and n not in plain.replaced[old]:
                        plain.replaced[old].append(n)
                self.assertEqual(added.state, plain.state(n))
                self.unasked((*added.closest, *added.held.entries), plain, carried)
            self.compare(m, owner, plain, seen_states)
        for who in ACCESS:
            s = m.session(who)
            for n in plain.order:
                reply = run(s, "open", {"number": n}) + run(s, "find", {"words": "word note fact"})
                hidden = {int(x) for x in re.findall(r"#(\d+)", reply.replace(f"#{n}.", ""))
                          if not plain.sees(who, int(x))}
                # A notice names the entry it takes back, which its reader could once see.
                hidden -= {t for t, notice in plain.notice.items() if plain.sees(who, notice)}
                self.assertEqual(hidden, set())
                if not plain.sees(who, n):
                    with self.assertRaises(NotFound):
                        s.open(n)
        m.close()

    def unasked(self, cards, plain, carried):
        """Cards nobody asked for show words only when that adds nothing to the job's limits."""
        for e in cards:
            self.assertEqual(e.text.startswith("(limited"), not plain.labels[e.number] <= carried)

    def compare(self, m, owner, plain, seen_states):
        with m._tx():
            for i, n in m.db.execute("select id, number from entry").fetchall():
                state = m._state("owner", i)[0]
                self.assertEqual((state, m._labels(i)), (plain.state(n), plain.labels[n]))
                seen_states[state] = seen_states.get(state, 0) + 1


if __name__ == "__main__":
    unittest.main()
