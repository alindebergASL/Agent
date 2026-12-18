"""Changes on Today come only from the exact saved briefing read."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.briefing_fixture import FIXED_NOW
from tests.quote_fixture import call
from work_agent.commitment_tools import CommitmentTools
from work_agent.commitments import BRIEF_CHANGE_LIMIT
from work_agent.storage import Store
from work_agent.web import create_app


class TodayChangeTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def review(self, kind="morning", *, repeat=False, preserve_dates=False):
        task = self.store.start_commitment_review(kind)
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        # Anchor the synthetic records to the fixture's first review window.
        if not preserve_dates:
            with self.store._connection() as db:
                db.execute("UPDATE commitment_revisions SET updated_at='2026-12-15T18:00:00.000Z'")
        tool = CommitmentTools(self.store, task, turn, "2026-12-15", review=True, morning_brief=kind == "morning")
        pages = []
        offset = 0
        while True:
            key = f"read-{offset}"
            self.store.record_step(task, {"type": "response", "response": {
                "output": [call(key, "read_commitments", offset=offset)]}})
            page = tool.page(offset, pages)
            result = dict(type="function_call_output", call_id=key, output=json.dumps(page))
            self.store.record_step(task, result)
            if repeat:
                self.store.record_step(task, result)
            pages.append(page)
            if "next_offset" not in page:
                break
            offset = page["next_offset"]
        self.store.complete(task, "See the full briefing.", turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", (FIXED_NOW.isoformat(), turn))
        return task

    def home(self):
        return self.store.home(FIXED_NOW)

    def test_only_recorded_changes_after_attention_survive_restart_and_later_edits(self):
        self.store.save_commitment({"title": "Approve the plan", "owner": "Alex"})
        self.review("attention")
        self.store.save_commitment({"status": "done"}, item_id=1, expected_revision=1)
        brief = self.review()
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "", "WORK_AGENT_MCP_CONFIG": ""}))
        client = self.enterContext(TestClient(create_app(self.store.root, clock=lambda: FIXED_NOW)))
        before = self.store.run_history(brief)
        view = self.home()
        self.assertEqual(view["brief_change_count"], 1)
        self.assertEqual(view["brief_changes"], [dict(id=1, revision=2, title="Approve the plan",
                                                     summary="Marked done · Unconfirmed", unconfirmed=True)])
        current, history = client.get("/").text.split('id="history"', 1)
        self.assertIn("What changed", current)
        self.assertIn("/commitments/1?from=today#revision-2", current)
        self.assertIn("Marked done · Unconfirmed", current)
        self.assertIn("Approve the plan · Marked done · Unconfirmed", history)
        self.store.save_commitment({"status": "open", "title": "Revised title"}, item_id=1, expected_revision=2)
        stale = self.home()
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["brief_changes"], [])
        self.assertIsNone(stale["brief_change_count"])
        current, history = client.get("/").text.split('id="history"', 1)
        self.assertNotIn("Marked done · Unconfirmed", current)
        self.assertIn("Approve the plan · Marked done · Unconfirmed", history)
        self.assertEqual(stale["tasks"][0]["brief_summary"], "Approve the plan · Marked done · Unconfirmed")
        self.assertEqual(self.store.run_history(brief), before)
        self.review("attention")
        self.review()
        self.assertEqual(self.home()["brief_change_count"], 0)

    def test_empty_first_window_does_not_summarize_old_work_or_unknown_receipts(self):
        self.store.save_commitment({"title": "Old obligation"})
        with self.store._connection() as db:
            db.execute("UPDATE commitment_revisions SET updated_at='2020-01-01T00:00:00.000Z'")
        self.review(preserve_dates=True)
        view = self.home()
        self.assertEqual(view["brief_change_count"], 0)
        self.assertEqual(view["tasks"][0]["brief_summary"], "No commitment changes")
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, 1)
        for output in ("legacy output", '{"cursor":1,"changes":["legacy"]}', '{"cursor":1}'):
            self.store.record_step(task, dict(type="function_call_output", call_id="old", output=output))
        self.store.complete(task, "Older briefing")
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", (FIXED_NOW.isoformat(), turn))
        view = self.home()
        self.assertTrue(view["fresh"])
        self.assertIsNone(view["brief_change_count"])
        self.assertIsNone(view["tasks"][0]["brief_summary"])

    def test_multi_page_changes_keep_latest_per_item_and_never_promote_a_partial_review(self):
        for i in range(BRIEF_CHANGE_LIMIT):
            self.store.save_commitment({"title": f"Step {i}"})
        self.store.save_commitment({"title": "Proposal", "due_date": "2026-12-23"})
        self.review()
        view = self.home()
        self.assertFalse(view["fresh"])
        self.assertEqual(view["brief_changes"], [])
        self.assertIn("Partial review", view["tasks"][0]["brief_summary"])
        self.store.save_commitment({"due_date": "2026-12-16"}, item_id=BRIEF_CHANGE_LIMIT + 1, expected_revision=1)
        self.review(repeat=True)
        view = self.home()
        self.assertEqual(view["brief_change_count"], 1)
        change, = view["brief_changes"]
        self.assertEqual((change["title"], change["revision"]), ("Proposal", 2))
        self.assertEqual(change["summary"], "Deadline moved from Dec 23, 2026 to Dec 16, 2026")

    def test_repeated_reads_do_not_duplicate_visible_rows_or_confuse_source_and_manual_completion(self):
        for i in range(22):
            self.store.save_commitment({"title": f"Item {i}"})
        task = self.store.submit("Morgan sent the roster.", {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Deliver roster", "status": "done"})
        self.store.complete(task, "Recorded.")
        self.review(repeat=True)
        view = self.home()
        self.assertEqual(view["brief_change_count"], 23)
        self.assertEqual([c["id"] for c in view["brief_changes"]], [23, 22, 21])
        self.assertEqual(view["brief_changes"][0]["summary"], "Done · Source linked")
        self.assertFalse(view["brief_changes"][0]["unconfirmed"])

    def test_manual_status_revision_survives_renaming_and_newer_additions_but_not_a_reopen(self):
        self.store.save_commitment({"title": "Approve the proposal"})
        self.review()
        self.store.save_commitment({"status": "done"}, item_id=1, expected_revision=1)
        self.store.save_commitment({"owner": "Alex", "title": "Proposal"}, item_id=1, expected_revision=2)
        for i in range(5):
            self.store.save_commitment({"title": f"Other step {i}"})
        self.review()
        view = self.home()
        self.assertEqual(view["brief_change_count"], 6)
        first, *others = view["brief_changes"]
        self.assertEqual(first, dict(id=1, revision=2, title="Approve the proposal",
                                     summary="Marked done · Unconfirmed", unconfirmed=True))
        self.assertEqual([c["id"] for c in others], [6, 5])
        self.store.save_commitment({"owner": "Sam"}, item_id=1, expected_revision=3)
        self.review()
        self.assertEqual(self.home()["brief_changes"][0]["summary"], "Assigned to Sam")
        for revision, status in enumerate(("open", "done", "open"), 4):
            self.store.save_commitment({"status": status}, item_id=1, expected_revision=revision)
        self.review()
        change, = self.home()["brief_changes"]
        self.assertEqual((change["summary"], change["revision"], change["unconfirmed"]), ("Reopened", 7, False))
