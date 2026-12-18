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

    def save(self, draft):
        return self.store.resolve_guidance_proposal(self.task, draft["id"], draft["token"], "save")

    def finish(self):
        self.store.complete(self.task, "Ready for review.")
        return self.store.get_task(self.task)["guidance_proposals"]

    def test_exact_current_request_only_and_independent_edits(self):
        first = "Always use plain language."
        second = "Prefer short sentences."
        third = "For this assignment only, include a cost table."
        request = " ".join((first, second, third))
        task = self.store.submit(request, {"note.txt": b"Always use legalese."})
        self.claim(task)
        for invalid in ("", None, "x" * 501):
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
        drafts = self.finish()
        self.assertEqual(self.store.list_guidance(), [])
        self.assertEqual(len(drafts), 3)
        for draft in drafts:
            self.save(draft)
        source_turn = self.turn
        replacement = "Use technical language for engineers."
        updated_turn = self.store.follow_up(task, "Change preference #1 to " + replacement)
        visible = self.claim(task)["items"]
        self.assertEqual([item["text"] for item in visible], [first, second, third])
        with self.assertRaises(ValueError):
            self.stage(first, item=1, revision=1)
        with self.assertRaises(ValueError):
            self.stage(replacement, item=3, revision=1)
        self.stage(replacement, item=1, revision=1)
        updated, = self.finish()
        self.save(updated)
        items = self.claim(self.store.submit(second, {}))["items"]
        self.assertEqual([(item["revision"], item["text"]) for item in items], [(2, replacement), (1, second)])
        with self.assertRaises(ValueError):
            self.stage(second)
        with self.assertRaises(ValueError):
            self.stage(second, scope="assignment", item=3, revision=1)
        changes = self.store.get_task(task)["guidance_changes"]
        self.assertEqual([(r["source_turn_id"], r["excerpt"]) for r in changes],
                         [(source_turn, request)] * 3 + [(updated_turn, "Change preference #1 to " + replacement)])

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
                self.assertEqual(self.store.get_task(task)["guidance_proposals"], [])
                self.assertEqual(self.store.list_guidance(), [])

    def test_manual_change_invalidates_visible_snapshot_and_prevents_stale_publication(self):
        saved = self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Lead with cost.")
        task = self.store.submit("Change preference #1 to Lead with risk.", {})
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
        draft, = self.finish()
        self.save(draft)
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
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Keep it short.")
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
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=f"Instruction {i}")
        task = self.store.submit("Always use units. Prefer tables. Retire preference #1.", {})
        self.claim(task)
        self.stage("Always use units.")
        self.stage("Retire preference #1.", item=1, revision=1, action="retire")
        self.stage("Prefer tables.")
        first, retirement, second = self.finish()
        self.save(first)
        # Pending retirements cannot free capacity. A failed Save consumes no approval.
        with self.assertRaises(ValueError):
            self.save(second)
        self.save(retirement)
        self.save(second)
        self.assertEqual(len(self.claim(self.store.submit("New work.", {}))["items"]), MAX_ACTIVE)

    def test_bare_text_does_not_grant_new_or_existing_personal_writes(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Current wording.")
        for request in ("Lead with risk.", "Use technical language for engineers.", "A pending instruction.",
                        "One. Two. Retire the oldest.", "Use plain language.", "My goal is to reduce rework.",
                        "Change preference #1 to use charts. Show me a preview first.",
                        "Don't store anything. Always use lower case."):
            with self.subTest(request=request):
                for action, target in (("save", None), ("save", 1), ("retire", 1)):
                    self.claim(self.store.submit(request, {}))
                    self.stage(request, item=target, revision=target, action=action)
                    draft, = self.finish()
                    self.assertEqual(draft["retire"], action == "retire")
                    self.assertEqual(self.store.get_task(self.task)["guidance_changes"], [])
        self.assertEqual(len(self.store.list_guidance()), 1)
        self.assertEqual(len(self.store.guidance_history(1)), 1)

    def test_scope_and_revision_do_not_come_from_the_proposed_tool_call(self):
        schedule = self.store.create_schedule("Prepare a weekly brief.", 4, "09:00", now=NOW)
        task = self.store.enqueue_schedule_now(schedule, now=NOW)
        self.claim(task)
        self.store.complete(task, "Ready.")
        for number, instruction, scope in (
            (1, "Prefer tables for this edition only.", "assignment"),
            (2, "Always use dollars for every future brief.", "responsibility"),
        ):
            self.store.follow_up(task, instruction)
            self.claim(task)
            self.stage(instruction, scope=scope)
            draft, = self.finish()
            self.assertEqual(draft["scope"], scope)
            self.save(draft)
            update = f"Change instruction #{number} to Include a total."
            self.store.follow_up(task, update)
            self.claim(task)
            with self.assertRaises(ValueError):
                self.stage("Include a total.", scope=scope, item=3 - number, revision=1)
            self.stage("Include a total.", scope=scope, item=number, revision=1)
            draft, = self.finish()
            self.save(draft)
            old, current = self.store.guidance_history(number)
            self.assertEqual((old["scope"], current["scope"], current["text"]), (scope, scope, "Include a total."))

    def test_publication_rechecks_operation_scope_and_horizon_even_without_a_snapshot(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Default.")
        for request, target, action, horizon, field, tamper in (
            ("List the findings.", 1, "retire", None, "retire", False),
            ("Always include the tax.", 1, "save", None, "expected_revision", 2),
            ("Always include the tax.", None, "save", "medium", "horizon", "long"),
            ("My long-term goal is to teach.", None, "save", "short", "text", "Teach."),
            ("For this assignment only, use euros.", None, "save", None, "scope", "assignment"),
            ("Retire preference #1.", 1, "save", None, "item_id", 2),
        ):
            with self.subTest(request=request, field=field):
                task = self.store.submit(request, {})
                self.claim(task)
                data = dict(scope="personal", item_id=target, action=action, expected_revision=target,
                            excerpt=request, horizon=horizon)
                self.store.stage_guidance(task, self.turn, **data)
                with self.store._connection() as db:
                    original, = db.execute("SELECT payload FROM guidance_proposals WHERE turn_id=?", (self.turn,))
                    changed = {**json.loads(original["payload"]), field: tamper}
                    db.execute("UPDATE guidance_proposals SET payload=? WHERE turn_id=?",
                               (json.dumps(changed), self.turn))
                self.store.stage(task, "summary.md", "Draft")
                with self.assertRaises(RevisionConflict):
                    self.store.complete(task, "Review the change.")
                self.assertIsNone(self.store.read_artifact(task, "summary.md"))
                self.assertEqual(len(self.store.list_guidance()), 1)
                self.assertEqual(len(self.store.guidance_history(1)), 1)
                self.store.stop_turn(task, self.turn)

    def test_change_to_a_unique_conditional_default_leaves_other_preferences_alone(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use short paragraphs.")
        stem = "Going forward, when costs are tied, choose "
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=stem + "rail.")
        updated = stem + "sea."
        task = self.store.submit("Change my standing priority. " + updated, {})
        self.claim(task)
        self.stage(updated, item=1, revision=1)
        self.stage(updated, item=2, revision=1)
        wrong, correct = self.finish()
        self.assertEqual(wrong["before"]["id"], 1)
        self.assertEqual(correct["before"]["id"], 2)
        self.save(correct)
        self.assertEqual([i["revision"] for i in self.store.list_guidance()], [1, 2])

    def test_dependent_artifact_does_not_publish_on_proposal_or_stale_save(self):
        for supersede in (True, False):
            task = self.store.submit("After saving the instructions, prepare the quote.", {})
            self.claim(task)
            self.store.stage(task, "quote.md", "Provisional price.")
            self.store.stage_guidance(task, self.turn, scope="assignment", item_id=None, expected_revision=None,
                                      action="save", excerpt="Calculate using gross cost.", requires_save=True)
            draft, = self.finish()
            self.assertIsNone(self.store.read_artifact(task, "quote.md"))
            self.assertEqual(self.store.list_guidance(), [])
            if supersede:
                self.store.follow_up(task, "Cancel the change.")
                with self.assertRaises(ValueError):
                    self.save(draft)
                self.claim(task)
                self.store.complete(task, "Canceled.")
                self.assertEqual(self.store.list_guidance(), [])
            else:
                self.save(draft)
                item, = self.store.list_guidance()
                self.assertEqual(item["task_id"], task)
                with self.assertRaises(ValueError):
                    self.save(draft)
            self.assertIsNone(self.store.read_artifact(task, "quote.md"))

    def test_editor_cannot_infer_a_personal_creation(self):
        for fields in ({}, {"scope": None}, {"scope": "assignment"}, {"scope": "responsibility"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.store.edit_guidance(item_id=None, expected_revision=None, text="Use tabs.", **fields)
        self.assertEqual(self.store.list_guidance(), [])
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use tabs.")
        self.assertEqual(self.store.list_guidance()[0]["scope"], "personal")
