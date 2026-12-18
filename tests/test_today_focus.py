"""Exercise Today’s current obligations without running a model."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

from tests.briefing_fixture import FIXED_NOW
from work_agent.storage import Store


class TodayFocusTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def home(self):
        return self.store.home(FIXED_NOW)

    def test_due_and_waiting_have_their_own_space_beside_three_future_dates_and_the_schedule(self):
        self.store.create_schedule("Write a brief.", 1, "15:25", now=FIXED_NOW)
        for title, due, status in (
            ("Overdue", "2026-12-14", "open"),
            ("Today", "2026-12-15", "open"),
            ("Tomorrow", "2026-12-16", "open"),
            ("Later", "2026-12-17", "open"),
            ("Third", "2026-12-18", "open"),
            ("Fourth", "2026-12-19", "open"),
            ("Finished", "2026-12-12", "done"),
            ("Partner response", "2026-12-13", "waiting"),
            ("Undated", "", "open"),
        ):
            self.store.save_commitment(dict(title=title, due_date=due, status=status))
        view = self.home()
        self.assertEqual(view["focus_item"]["title"], "Overdue")
        self.assertEqual(view["focus_day"], date(2026, 12, 14))
        self.assertEqual(view["focus_choices"], [])
        self.assertEqual(view["opened"][0]["title"], "Undated")
        self.assertEqual(view["waiting"][0]["title"], "Partner response")
        self.assertEqual([item["title"] for item in view["due_today"]], ["Today"])
        self.assertEqual([e["item"]["title"] for e in view["upcoming"] if "item" in e],
                         ["Tomorrow", "Later", "Third"])
        schedule, = [e for e in view["upcoming"] if "epoch" in e]
        self.assertEqual(schedule["day"], view["day"])

    def test_ties_stay_visible_without_becoming_a_recommendation(self):
        for title in ("Agenda", "Pilot"):
            self.store.save_commitment({"title": title})
        view = self.home()
        self.assertIsNone(view["focus_day"])
        self.assertIsNone(view["focus_item"])
        self.assertEqual([item["title"] for item in view["focus_choices"]], ["Pilot", "Agenda"])
        for item_id in (2, 1):
            self.store.save_commitment({"due_date": "2026-12-16"}, item_id=item_id, expected_revision=1)
        self.store.save_commitment({"title": "Later", "due_date": "2026-12-18"})
        view = self.home()
        self.assertIsNone(view["focus_item"])
        self.assertEqual(view["focus_day"], date(2026, 12, 16))
        self.assertEqual([item["title"] for item in view["focus_choices"]], ["Agenda", "Pilot"])

    def test_deadline_edits_and_completion_follow_the_current_revision(self):
        self.store.save_commitment({"title": "Agenda", "due_date": "2026-12-29"})
        self.store.save_commitment({"title": "Review plan", "due_date": "2026-12-23"})
        self.assertEqual(self.home()["focus_item"]["title"], "Review plan")
        for rev, fields in enumerate(({"due_date": "2026-12-22"}, {"due_date": "2026-12-15"},
                                      {"owner": "Alex"}), 1):
            self.store.save_commitment(fields, item_id=1, expected_revision=rev)
        view = self.home()
        self.assertEqual(view["focus_day"], view["day"])
        self.assertEqual(view["focus_item"]["previous_due_day"], date(2026, 12, 22))
        self.assertEqual(view["focus_item"]["revision"], 4)
        self.store.save_commitment({"due_date": ""}, item_id=1, expected_revision=4)
        self.assertEqual(self.home()["focus_item"]["title"], "Review plan")
        self.store.save_commitment({"status": "done"}, item_id=2, expected_revision=1)
        view = self.home()
        self.assertEqual(view["focus_item"]["title"], "Agenda")
        self.assertIsNone(view["focus_item"]["previous_due_day"])
        self.assertIsNone(view["focus_day"])
        self.store.save_commitment({"due_date": "2026-12-16"}, item_id=1, expected_revision=5)
        self.assertIsNone(self.home()["focus_item"]["previous_due_day"])

    def test_question_displaces_focus_but_preserves_the_deadline(self):
        self.store.save_commitment({"title": "Agenda", "due_date": "2026-12-15"})
        task = self.store.submit("Write a report.", {})
        self.assertEqual(self.store.claim(), task)
        self.store.wait_for_input(task, "For whom?", turn_id=self.store.get_run(task)["turn_id"])
        view = self.home()
        self.assertIsNone(view["focus_item"])
        self.assertEqual(view["focus_choices"], [])
        self.assertIsNone(view["focus_day"])
        self.assertEqual(view["due_today"][0]["title"], "Agenda")

    def test_saved_brief_does_not_replace_the_earlier_deadline_or_its_source(self):
        task = self.store.submit("Track the agenda.", {"meeting.txt": b"Forum\nAlex owes the agenda. Due today."},
                                 personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Agenda", "due_date": "2026-12-15"},
                                    source_file="meeting.txt", source_line=2, source_excerpt="Alex owes the agenda.")
        self.store.complete(task, "Recorded.", turn_id=turn)
        self.store.save_commitment({"title": "Pilot", "due_date": "2026-12-22"})
        brief = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), brief)
        turn = self.store.get_run(brief)["turn_id"]
        self.store.record_commitment_review_read(brief, turn, 2)
        self.store.complete(brief, "[Pilot](/commitments/2#revision-1) needs approval.", turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", (FIXED_NOW.isoformat(), turn))
        before = self.store.commitments_snapshot()
        view = self.home()
        self.assertTrue(view["fresh"])
        self.assertEqual(view["focus_item"]["title"], "Agenda")
        self.assertEqual(view["focus_item"]["source_context"], "Alex owes the agenda. Due today.")
        self.assertEqual(self.store.commitments_snapshot(), before)
