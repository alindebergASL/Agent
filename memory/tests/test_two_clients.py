"""Andrew's worked example: two assistants, one correction, exact numbers.

Purchasing sees private quotes and the shipment plan. Logistics sees the plan only.
Both are scripts. Ten units; North is $100 a unit plus freight per shipment, South is
$103 a unit plus $20 per order.
"""
import re
import unittest

from agent_memory import Memory, NotAllowed, run


class TwoClients(unittest.TestCase):
    def setUp(self):
        self.m = Memory(":memory:")
        self.addCleanup(self.m.close)
        self.owner = self.m.owner()
        self.owner.allow("purchasing", ["plan", "quotes"])
        self.owner.allow("logistics", ["plan"])
        self.plan = self.add("Plan: 10 units in 2 shipments", "plan")
        self.north = self.add("North: 100 per unit plus 30 per shipment", "quotes")
        self.south = self.add("South: 103 per unit plus 20 per order", "quotes")
        self.decision = self.decide()
        self.handoff = self.hand_off()

    def add(self, text, label, replaces=()):
        return self.owner.add(text, replaces, labels=[label]).number

    def newest(self, s, number):
        """Follow the log from an old entry to the one that stands in for it now."""
        entry = s.open(number)[0]
        return self.newest(s, int(entry.why.split("#")[1])) if entry.state == "replaced" else entry

    def decide(self, replaces=()):
        s = self.m.session("purchasing")
        for n in replaces:
            s.open(n)
        plan, north, south = (list(map(int, re.findall(r"\d+", self.newest(s, n).text)))
                              for n in (self.plan, self.north, self.south))
        costs = {"North": plan[0] * north[0] + plan[1] * north[1], "South": plan[0] * south[0] + south[1]}
        winner = min(costs, key=costs.get)
        return s.add(f"{winner} at {costs[winner]}, against {max(costs.values())}", replaces).number

    def hand_off(self, replaces=()):
        s = self.m.session("logistics")
        for n in replaces:
            s.open(n)
        shipments = re.findall(r"\d+", self.newest(s, self.plan).text)[1]
        return s.add(f"Book {shipments} shipments", replaces).number

    def released(self, who, number):
        try:
            with self.m.session(who).release(number) as text:
                return text
        except (NotAllowed, LookupError):
            return "held"

    def logistics_view(self):
        s = self.m.session("logistics", job="watch")
        calls = [("find", {"words": w}) for w in ("North South price quote freight", "plan shipments")]
        calls += [("open", {"number": n}) for n in (self.plan, self.north, self.decision, self.handoff)]
        return [run(s, name, arguments) for name, arguments in calls]

    def test_no_change(self):
        self.assertEqual(self.released("purchasing", self.decision), "South at 1050, against 1060")
        self.assertEqual(self.released("logistics", self.handoff), "Book 2 shipments")
        seen = re.sub(r"#\d+", "", "\n".join(self.logistics_view()))
        for private in ("103", "1050", "South", "quotes"):
            self.assertNotIn(private, seen)

    def test_one_shipment_replaces_two(self):
        self.add("Plan: 10 units in 1 shipment", "plan", [self.plan])
        self.assertEqual(self.released("purchasing", self.decision), "held")
        self.assertEqual(self.released("logistics", self.handoff), "held")
        self.assertEqual(self.released("purchasing", self.decide([self.decision])),
                         "North at 1030, against 1050")
        self.assertEqual(self.released("logistics", self.hand_off([self.handoff])), "Book 1 shipments")

    def test_only_north_freight_falls(self):
        before = self.logistics_view()
        self.add("North: 100 per unit plus 12 per shipment", "quotes", [self.north])
        self.assertEqual(self.released("purchasing", self.decision), "held")
        self.assertEqual(self.released("purchasing", self.decide([self.decision])),
                         "North at 1024, against 1050")
        self.assertEqual(self.logistics_view(), before)
        self.assertEqual(self.released("logistics", self.handoff), "Book 2 shipments")

    def test_logistics_access_is_withdrawn(self):
        self.owner.allow("logistics", [])
        for _ in range(2):      # a restart and a retry are each a new session
            self.assertEqual(self.released("logistics", self.handoff), "held")
        self.assertEqual(self.released("purchasing", self.decision), "South at 1050, against 1060")

    def test_the_plan_cannot_be_verified(self):
        self.owner.withdraw(self.plan, "The plan can no longer be confirmed")
        self.assertEqual(self.released("purchasing", self.decision), "held")
        self.assertEqual(self.released("logistics", self.handoff), "held")

    def test_the_correction_lands_just_before_publication(self):
        s = self.m.session("logistics")
        self.assertEqual(s.open(self.handoff)[0].state, "current")
        self.add("Plan: 10 units in 1 shipment", "plan", [self.plan])
        self.assertEqual(self.released("logistics", self.handoff), "held")

    def test_a_private_source_in_the_middle_stays_private(self):
        self.owner.widen(self.decision, "quotes")
        s = self.m.session("logistics")
        s.open(self.decision)
        note = s.add("Tell the warehouse who the supplier is").number
        self.add("North: 100 per unit plus 12 per shipment", "quotes", [self.north])
        reply = run(self.m.session("logistics"), "open", {"number": note})
        self.assertIn("on hold", reply)
        for number in re.findall(r"#(\d+)", reply):
            self.m.session("logistics").open(int(number))      # names nothing it may not open


if __name__ == "__main__":
    unittest.main()
