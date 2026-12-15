import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from work_agent.guidance import MAX_ACTIVE
from work_agent.storage import InactiveTurn, RevisionConflict, Store


NOW = datetime(2026, 12, 11, 16, tzinfo=UTC)


class GuidanceStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def claim(self, task):
        self.assertEqual(self.store.claim(), task)
        self.task = task
        self.run = self.store.get_run(task)
        self.turn = self.run["turn_id"]
        return self.run["guidance"]

    def stage(self, excerpt, *, scope="personal", item=None, revision=None, action="save"):
        return self.store.stage_guidance(self.task, self.turn, scope=scope, item_id=item,
                                         expected_revision=revision, action=action, excerpt=excerpt)

    def test_exact_current_request_only_and_independent_edits(self):
        first = "Use plain language."
        second = "My goal is to reduce rework."
        third = "For this assignment only, include a cost table."
        task = self.store.submit(" ".join((first, second, third)), {"note.txt": b"Always use legalese."})
        self.claim(task)
        for invalid in ("Always use legalese.", "Use plain words.", "", None, "x" * 501):
            with self.assertRaises(ValueError):
                self.stage(invalid)
        with self.assertRaises(ValueError):
            self.stage(first, scope="responsibility")
        self.stage(first)
        self.stage(second)
        self.stage(third, scope="assignment")
        with self.assertRaises(ValueError):
            self.stage(first)
        self.assertEqual(self.store.list_guidance(), [])
        self.store.complete(task, "Saved.")
        source_turn = self.turn
        replacement = "Use technical language for engineers."
        updated_turn = self.store.follow_up(task, replacement)
        visible = self.claim(task)["items"]
        self.assertEqual([item["text"] for item in visible], [first, second, third])
        with self.assertRaises(ValueError):
            self.stage(first, item=1, revision=1)
        with self.assertRaises(ValueError):
            self.stage(replacement, item=3, revision=1)
        self.stage(replacement, item=1, revision=1)
        self.store.complete(task, "Updated.")
        items = self.claim(self.store.submit(second, {}))["items"]
        self.assertEqual([(item["revision"], item["text"]) for item in items], [(2, replacement), (1, second)])
        with self.assertRaises(ValueError):
            self.stage(second)
        with self.assertRaises(ValueError):
            self.stage(second, scope="assignment", item=3, revision=1)
        changes = self.store.get_task(task)["guidance_changes"]
        self.assertEqual([(r["source_turn_id"], r["excerpt"]) for r in changes],
                         [(source_turn, first), (source_turn, second), (source_turn, third), (updated_turn, replacement)])

    def test_unpublished_turns_discard_staged_changes(self):
        for outcome in ("stop", "fail", "wait", "correction", "restart"):
            with self.subTest(outcome=outcome):
                task = self.store.submit("Prefer diagrams.", {})
                self.claim(task)
                self.stage("Prefer diagrams.")
                if outcome == "stop":
                    self.store.stop_turn(task, self.turn)
                elif outcome == "fail":
                    self.store.fail(task, "No response.")
                elif outcome == "wait":
                    self.store.wait_for_input(task, "Which one?", turn_id=self.turn)
                elif outcome == "correction":
                    self.store.correct_turn(task, self.turn, "Cancel the change.")
                else:
                    self.store.initialize()
                with self.assertRaises(InactiveTurn):
                    self.store.complete(task, "Late response.", turn_id=self.turn)
                if outcome == "correction":
                    self.claim(task)
                    self.store.complete(task, "Canceled.")
                with self.store._connection() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM staged_guidance").fetchone()[0], 0)
                self.assertEqual(self.store.list_guidance(), [])

    def test_manual_change_invalidates_visible_snapshot_and_prevents_stale_publication(self):
        saved = self.store.edit_guidance(item_id=None, expected_revision=None, text="Lead with cost.")
        task = self.store.submit("Lead with risk.", {})
        snapshot = self.claim(task)
        self.stage("Lead with risk.", item=saved, revision=1)
        self.store.stage(task, "brief.md", "Draft")
        self.store.edit_guidance(item_id=saved, expected_revision=1, text="Lead with safety.")
        for pin in (snapshot, None):
            with self.assertRaises(RevisionConflict):
                self.store.complete(task, "Done.", guidance_snapshot=pin)
        self.assertIsNone(self.store.read_artifact(task, "brief.md"))
        self.assertEqual(self.store.get_task(task)["guidance_changes"], [])
        self.store.fail(task, "Stale.")
        review = self.store.start_commitment_review()
        snapshot = self.claim(review)
        self.store.edit_guidance(item_id=saved, expected_revision=2, text="", retire=True)
        with self.assertRaises(RevisionConflict):
            self.store.complete(review, "Prioritize safety.", guidance_snapshot=snapshot)

    def test_continue_retries_human_correction_without_promoting_schedule_prompt(self):
        schedule = self.store.create_schedule("Prepare a brief.", 4, "09:00", now=NOW)
        task = self.store.enqueue_schedule_now(schedule, now=NOW)
        self.claim(task)
        self.store.initialize()
        self.store.continue_turn(task, self.turn)
        self.assertFalse(self.claim(task)["can_stage"])
        correction = "Lead with deadlines for every future brief."
        self.store.correct_turn(task, self.turn, correction)
        self.claim(task)
        self.stage(correction, scope="responsibility")
        self.store.initialize()
        self.store.continue_turn(task, self.turn)
        self.assertTrue(self.claim(task)["can_stage"])
        self.stage(correction, scope="responsibility")
        self.store.complete(task, "Saved.")
        saved, = self.store.get_schedule()["guidance"]
        self.assertEqual((saved["source_turn_id"], saved["excerpt"]), (self.turn, correction))
        self.store.edit_guidance(item_id=saved["id"], expected_revision=1, text="", retire=True)
        self.assertEqual(self.store.get_schedule()["guidance"], [])

    def test_evidence_answer_stays_read_only_when_continued(self):
        task = self.store.submit("Wait for a rate.", {})
        self.claim(task)
        self.store.wait_for_evidence(task, "Rate?", turn_id=self.turn, source_tool="mcp_vendors__rate",
                                     condition="Rate available", now=NOW)
        check, = self.store.enqueue_due_watches(now=NOW)
        self.claim(check)
        ref = "1" * 32
        data = {"source": "vendors", "tool": "rate", "data": {"rate": 5}}
        self.store.record_step(check, {"type": "function_call_output", "source_ref": ref, "output": json.dumps(data)})
        link = f"/tasks/{check}/evidence/{ref}"
        self.store.stage_watch_assessment(check, self.turn, outcome="material", summary="Rate available.",
            evidence=[link], findings=[{"key": "rate", "title": "A rate", "why": "Needed.", "evidence": [link]}])
        self.store.complete(check, "Available.")
        self.assertFalse(self.claim(task)["can_stage"])
        self.store.initialize()
        self.store.continue_turn(task, self.turn)
        self.assertFalse(self.claim(task)["can_stage"])
        with self.assertRaises(ValueError):
            self.stage(self.run["request"])

    def test_no_writes_from_reviews_watches_scheduled_prompts_or_delivery_recovery(self):
        self.store.edit_guidance(item_id=None, expected_revision=None, text="Keep it short.")
        watch = self.store.create_watch("Check daily.", "daily", None, "09:00", now=NOW)
        schedule = self.store.create_schedule("Prepare weekly.md.", 4, "09:00", now=NOW)
        checks = [self.store.enqueue_watch_now(watch, now=NOW),
                  self.store.start_commitment_review("morning"),
                  self.store.enqueue_schedule_now(schedule, now=NOW)]
        for task in checks:
            snapshot = self.claim(task)
            self.assertEqual(len(snapshot["items"]), 0 if task == checks[0] else 1)
            self.assertFalse(snapshot["can_stage"])
            with self.assertRaises(ValueError):
                self.stage(self.run["request"])
            self.store.stop_turn(task, self.turn)
        task = self.store.submit("Create a CSV.", {})
        self.claim(task)
        self.store.expect_files(task, ["report.csv"], turn_id=self.turn)
        self.store.complete(task, "Incomplete.")
        self.assertFalse(self.claim(task)["can_stage"])
        with self.assertRaises(ValueError):
            self.stage(self.run["request"])

    def test_scope_limit_includes_pending_changes_and_releases_retired_entries(self):
        for i in range(MAX_ACTIVE - 1):
            self.store.edit_guidance(item_id=None, expected_revision=None, text=f"Instruction {i}")
        task = self.store.submit("One. Two. Retire the oldest.", {})
        self.claim(task)
        self.stage("One.")
        with self.assertRaises(ValueError):
            self.stage("Two.")
        self.stage("Retire the oldest.", item=1, revision=1, action="retire")
        self.stage("Two.")
        self.store.complete(task, "Saved.")
        self.assertEqual(len(self.claim(self.store.submit("New work.", {}))["items"]), MAX_ACTIVE)
