"""How long the commands take as the log grows: python -m tests.speed [entries ...]"""
import random
import sys
import tempfile
import time
from pathlib import Path

from agent_memory import Memory


def main(sizes):
    rnd = random.Random(3)
    # A few common words and many rare ones, as in real text: the commonest is about 1 word in 80.
    vocabulary = rnd.choices([f"w{k}" for k in range(20000)],
                             [1 / (k + 10) for k in range(20000)], k=200_000)
    for size in sizes:
        with tempfile.TemporaryDirectory() as folder:
            m = Memory(Path(folder) / "m.db", create=True)
            m.db.execute("pragma synchronous=off")      # for filling only
            owner, labels = m.owner(), ["red", "blue", "green"]
            owner.allow("agent", ["red"])
            with m._tx():       # straight into the tables, as filling is not what is timed
                for k in range(1, size + 1):
                    i = owner._put(" ".join(rnd.choices(vocabulary, k=30)), None)
                    if rnd.random() < .33:
                        m.db.execute("insert into limits(entry, label) values(?, ?)",
                                     (i, rnd.choice(labels)))
                    links = []
                    if k > 10 and rnd.random() < .3:
                        links = [(rnd.randint(max(1, i - 2000), i - 1), "rests_on")
                                 for _ in range(rnd.randint(1, 6))]
                    if k > 10 and rnd.random() < .05:
                        links.append((rnd.randint(1, i - 1), "replaces"))
                    m.db.executemany("insert or ignore into link values(?, ?, ?)",
                                     [(i, parent, kind) for parent, kind in links])
            m.db.execute("pragma synchronous=full")
            session, took = m.session("agent"), {}

            def clock(name, action):
                start = time.perf_counter()
                result = action()
                took.setdefault(name, []).append(time.perf_counter() - start)
                return result

            for _ in range(200):
                hits = clock("find", lambda: session.find(" ".join(rnd.choices(vocabulary, k=5))))
                if hits:
                    clock("open", lambda: session.open(rnd.choice(hits).number))
                clock("add", lambda: m.session("agent").add(" ".join(rnd.choices(vocabulary, k=30))))
            clock("held", owner.held)
            show = lambda ts: f"{sorted(ts)[len(ts) // 2] * 1e3:.1f} ({max(ts) * 1e3:.1f})"
            print(f"{size:7d} entries, typical (slowest) in thousandths of a second: "
                  + ", ".join(f"{name} {show(ts)}" for name, ts in took.items()), flush=True)
            m.close()


if __name__ == "__main__":
    main([int(a) for a in sys.argv[1:]] or [10, 1000, 10_000, 100_000])
