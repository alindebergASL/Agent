"""Exercise the home page through HTTP with real on-disk state and no worker."""

import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests.test_connected_workflow import Links
from work_agent.storage import Store
from work_agent.web import create_app


class TodayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "", "WORK_AGENT_DISPLAY_NAME": ""}))
        self.now = datetime(2026, 12, 14, 17, tzinfo=UTC)
        self.client = self.enterContext(TestClient(create_app(root, clock=lambda: self.now)))
        self.store = Store(root)

    def home(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        return page.text

    def running(self, request):
        task = self.store.submit(request, {})
        self.assertEqual(self.store.claim(), task)
        return task, self.store.get_run(task)["turn_id"]

    def test_opening_home_uses_pacific_time_and_never_starts_a_review(self):
        morning = self.home()
        self.assertIn('id="today"', morning)
        self.assertIn('id="briefing"', morning)
        self.assertIn("Good morning", morning)
        self.assertNotIn("Andrew", morning)
        self.now = datetime(2026, 12, 15, 3, 15, tzinfo=UTC)
        with patch.dict(os.environ, {"WORK_AGENT_DISPLAY_NAME": "Ari & Co"}):
            evening = self.home()
        self.assertIn("Good evening", evening)
        self.assertIn("Ari &amp; Co", evening)
        self.assertIn("december 14", evening.lower())
        self.assertEqual(self.store.list_tasks(), [])

    def test_links_to_current_commitments_without_changing_them(self):
        item = self.store.save_commitment({"title": "Review plan", "due_date": "2026-12-14"})
        self.store.save_commitment({"title": "Review <draft>"}, item_id=item["id"], expected_revision=1)
        waiting = self.store.save_commitment({"title": "Supply roster", "owner": "Sam", "status": "waiting"})
        before = self.store.commitments_snapshot()
        page = self.home()
        self.assertIn("Review &lt;draft&gt;", page)
        self.assertNotIn("Review plan", page)
        self.assertIn("Supply roster", page)
        paths = {urlsplit(href).path for href in Links(page).hrefs}
        for saved in (item, waiting):
            self.assertIn(f'/commitments/{saved["id"]}', paths)
        self.assertEqual(self.store.commitments_snapshot(), before)
        self.assertEqual(self.store.list_tasks(), [])

    def test_published_file_links_pin_the_latest_edit_while_another_file_is_outstanding(self):
        task, turn = self.running("Prepare the delivery records.")
        self.store.expect_files(task, ["note.md", "rows.csv"], turn_id=turn)
        self.store.stage(task, "note.md", "Original", turn_id=turn)
        file_url = f"/tasks/{task}/artifacts/"
        self.assertNotIn(file_url, self.home())
        self.store.complete(task, "Note saved.", turn_id=turn)
        self.store.save_markdown(task, "note.md", "Manual edit", expected_revision=1)
        history = self.store.run_history(task)
        page = self.home()
        self.assertIn("Outstanding", page)
        self.assertIn("rows.csv", page)
        links = [href for href in Links(page).hrefs if file_url in href]
        self.assertFalse(any("rows.csv" in href for href in links))
        pinned = [href for href in links if "?revision=" in href]
        self.assertEqual([urlsplit(href).query for href in pinned], ["revision=2"])
        self.assertTrue(pinned[0].endswith(file_url + "note.md?revision=2"))
        self.assertIn("Manual edit", self.client.get(pinned[0]).text)
        self.assertEqual(self.store.run_history(task), history)

    def test_stopping_a_source_watch_returns_the_question_to_the_user(self):
        task, turn = self.running("Wait for the freight rate.")
        watch = self.store.wait_for_evidence(task, "How much is freight?", turn_id=turn,
                                             source_tool="mcp_vendor__rates", condition="Rate published", now=self.now)
        active = self.home()
        self.assertIn("Waiting for evidence", active)
        self.assertNotIn("Waiting for your input", active)
        self.store.stop_watch(watch, now=self.now)
        stopped = self.home()
        self.assertNotIn("Waiting for evidence", stopped)
        self.assertIn("Waiting for your input", stopped)
        self.assertIn(f"/tasks/{task}", stopped)

    def test_direct_question_needs_a_user_answer(self):
        task, turn = self.running("Prepare a forecast.")
        self.store.wait_for_input(task, "Which quarter?", turn_id=turn)
        page = self.home()
        self.assertIn("Waiting for your input", page)
        self.assertIn("Which quarter?", page)
        self.assertIn(f"/tasks/{task}", page)
        self.assertNotIn("Waiting for evidence", page)

    def test_only_active_schedule_shows_an_upcoming_run(self):
        schedule = self.store.create_schedule("Write a brief.", 1, "15:25", now=self.now)
        for n in range(5):
            self.store.save_commitment({"title": f"Due soon {n}", "due_date": "2026-12-14"})
        due = datetime(2026, 12, 15, 23, 25, tzinfo=UTC)
        page = self.home()
        self.assertIn("Weekly responsibility", page)
        self.assertIn(f'data-next-run-at="{int(due.timestamp())}"', page)
        self.store.stop_schedule(schedule, now=self.now)
        self.assertNotIn("data-next-run-at=", self.home())

    def test_completed_only_still_offers_a_first_brief(self):
        self.store.save_commitment({"title": "Already delivered", "status": "done"})
        page = self.home()
        self.assertIn("Run morning brief", page)
        self.assertNotIn("Already delivered", page)

    def test_brief_expires_on_next_pacific_day_or_changed_priorities(self):
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, 0)
        self.store.complete(task, "Plan the conference first.", turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", ("2026-12-14T16:30:00.000Z", turn))
        self.assertIn("Plan the conference first.", self.home())
        self.now = datetime(2026, 12, 15, 8, tzinfo=UTC)
        self.assertNotIn("Plan the conference first.", self.home())
        self.now = datetime(2026, 12, 15, 7, 59, tzinfo=UTC)
        self.assertIn("Plan the conference first.", self.home())
        self.assertEqual(self.client.post("/memory", data={"text": "Prioritize an earlier deadline."}).status_code, 200)
        self.assertNotIn("Plan the conference first.", self.home())
        self.assertIn("Plan the conference first.", self.client.get(f"/tasks/{task}").text)
