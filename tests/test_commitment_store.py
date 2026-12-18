import tempfile
import unittest
from pathlib import Path

from work_agent.storage import InactiveTurn, RevisionConflict, Store


class CommitmentStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def running(self, request, files=None):
        task = self.store.submit(request, files or {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        return task, self.store.get_run(task)["turn_id"]

    def test_requested_files_continue_authorized_intake_but_typed_replies_suspend_access(self):
        request = "Track the delivery promises in the supplier notes."
        files = {"update.txt": b"Sam will send the invoice."}
        for reply in ("", "Compare the prices only."):
            with self.subTest(reply=reply):
                task, turn = self.running(request)
                self.store.wait_for_input(task, "Please attach the supplier notes.", turn_id=turn)
                answer = self.store.answer(task, turn, reply, files, file_only=not reply)
                self.assertEqual(self.store.claim(), task)
                run = self.store.get_run(task)
                if reply:
                    self.assertNotIn("commitments", run["guidance"])
                    with self.assertRaisesRegex(ValueError, "read-only"):
                        self.store.stage_commitment(task, answer, {"title": "Unexpected intake"})
                else:
                    self.assertEqual(run["guidance"]["commitments"], "maintain")
                    self.assertIn({"role": "user", "content": request}, run["prior_messages"])
                    self.store.stage_commitment(task, answer, {"title": "Send the invoice"},
                                                source_file="update.txt", source_line=1)
                self.store.complete(task, "Done.")
        saved, = self.store.commitments_snapshot()["items"]
        self.assertEqual(saved["evidence_text"], "Sam will send the invoice.")

    def test_same_selection_keeps_the_waiting_user_request_after_a_follow_up_or_correction(self):
        request = "Update the existing delivery commitments."
        for origin, answer in (("follow-up", "file"), ("correction", "quantity")):
            with self.subTest(origin=origin):
                task = self.store.submit("Summarize the purchase.", {})
                self.store.claim()
                if origin == "follow-up":
                    self.store.complete(task, "Summary.")
                    waiting = self.store.follow_up(task, request, personal_context="maintain")
                else:
                    turn = self.store.get_run(task)["turn_id"]
                    waiting = self.store.correct_turn(task, turn, request, personal_context="maintain")
                self.store.claim()
                self.store.wait_for_input(task, "For the existing rush order, what is missing?", turn_id=waiting,
                                          input_type="quantity" if answer == "quantity" else "text")
                if answer == "file":
                    self.store.answer(task, waiting, "", {"notes.txt": b"Five sets."}, file_only=True)
                else:
                    self.store.answer(task, waiting, "", quantity="5")
                self.store.claim()
                run = self.store.get_run(task)
                self.store.complete(task, "Updated.")
                self.assertEqual(run["guidance"]["commitments"], "maintain")
                self.assertIn({"role": "user", "content": request}, run["prior_messages"])
                self.assertNotIn("rush order", str(run["prior_messages"]))

    def test_replay_of_the_same_evidence_keeps_manual_edits_and_closed_items(self):
        text = b"Anna will send the slides. Sam will approve the agenda."
        task, turn = self.running("Track these.", {"notes.txt": text})
        for phrase, owner in [("send the slides", "Anna"), ("approve the agenda", "Sam")]:
            self.store.stage_commitment(task, turn, {"title": phrase, "owner": owner}, source_file="notes.txt",
                                        source_line=1, source_excerpt=phrase)
        self.assertEqual(self.store.commitments_snapshot()["items"], [])
        self.store.complete(task, "Saved.", turn_id=turn)
        first, second = self.store.commitments_snapshot()["items"]
        self.store.save_commitment({"status": "done", "title": "Final slides"}, item_id=first["id"], expected_revision=1)

        task, turn = self.running("Extract again.", {"renamed.txt": text})
        repeated = self.store.stage_commitment(task, turn, {"title": "The slide delivery"}, source_file="renamed.txt",
                                               source_line=1, source_excerpt="Anna will send the slides")
        self.assertEqual(repeated["unchanged"]["status"], "done")
        self.assertEqual(repeated["unchanged"]["revision"], 2)
        with self.assertRaisesRegex(ValueError, "several commitments"):
            self.store.stage_commitment(task, turn, {"title": "Do both"}, source_file="renamed.txt", source_line=1)
        self.store.complete(task, "Existing items.", turn_id=turn)
        self.assertEqual(self.store.commitments_snapshot()["cursor"], 3)
        self.assertEqual([r["evidence_text"] for r in self.store.commitment_history(first["id"])],
                         ["send the slides", "send the slides"])
        self.assertEqual(second["revision"], 1)

    def test_draft_conflict_rolls_back_other_items_and_queued_outputs(self):
        saved = self.store.save_commitment({"title":"Book the review"})
        task, turn = self.running("The room is booked.")
        self.store.stage_commitment(task, turn, {"status": "done"}, item_id=saved["id"], expected_revision=1,
                                    source_excerpt="room is booked")
        self.store.stage_commitment(task, turn, {"title": "Archive receipt"})
        self.store.stage(task, "note.md", "A draft.", turn_id=turn)
        self.store.save_commitment({"due_date":"2026-12-04"}, item_id=saved["id"], expected_revision=1)
        with self.assertRaises(RevisionConflict):
            self.store.complete(task, "Done.", turn_id=turn)
        self.assertIsNone(self.store.read_artifact(task, "note.md"))
        self.store.fail(task, "Concurrent edit.", turn_id=turn)
        with self.assertRaises(InactiveTurn):
            self.store.stage_commitment(task, turn, {"status": "done"}, item_id=saved["id"], expected_revision=2)
        item, = self.store.commitments_snapshot()["items"]
        self.assertEqual((item["revision"],item["status"],item["due_date"]), (2,"open","2026-12-04"))
        with self.assertRaises(RevisionConflict):
            self.store.save_commitment({"status":"done"}, item_id=item["id"], expected_revision=1)

    def test_review_reopens_original_source_lines_and_request_after_restart(self):
        dependency = "The agenda depends on this approval."
        line = "Morgan delivered the slide. " + dependency
        long_line = "x" * 1400 + " Approve the sizing slide. " + dependency + " y" * 1200
        request = "Close Morgan's item. Then call the planner."
        task, turn = self.running(request, {"handoff.txt": ("Other line.\n" + line + "\n" + long_line).encode()})
        for title, number, excerpt in [("Close slide", 2, "Morgan delivered the slide."),
                                       ("Approve slide", 3, "Approve the sizing slide.")]:
            self.store.stage_commitment(task, turn, {"title": title}, source_file="handoff.txt",
                                        source_line=number, source_excerpt=excerpt)
        self.store.stage_commitment(task, turn, {"title": "Call planner"}, source_excerpt="call the planner")
        self.store.complete(task, "Recorded.", turn_id=turn)
        self.store.initialize()
        snapshot = self.store.commitment_review_snapshot(20)
        rows = snapshot["items"] + snapshot["changes"]
        self.store.add_commitment_review_context(rows)
        for item in rows:
            if item["title"] == "Close slide":
                self.assertEqual(item["source_context"], line)
                self.assertEqual(item["evidence_text"], "Morgan delivered the slide.")
            elif item["title"] == "Approve slide":
                self.assertIn("Approve the sizing slide. " + dependency, item["source_context"])
                self.assertLessEqual(len(item["source_context"]), 1000)
            else:
                self.assertEqual(item["source_context"], request)
                self.assertEqual(item["evidence_text"], "call the planner")

    def test_user_request_evidence_and_changes_after_review_snapshot(self):
        task, turn = self.running("Put approving the agenda on my list.")
        with self.assertRaisesRegex(ValueError, "quote the current request"):
            self.store.stage_commitment(task, turn, {"title":"Make a purchase"}, source_excerpt="buy something")
        self.store.stage_commitment(task, turn, {"title":"Approve agenda"}, source_excerpt="approving the agenda")
        self.store.complete(task, "On your list.", turn_id=turn)
        saved = self.store.commitments_snapshot()["items"][0]
        self.assertEqual((saved["source_task_id"],saved["source_turn_id"],saved["evidence_text"]),
                         (task, turn, "approving the agenda"))
        for complete in (False, True):
            review = self.store.start_commitment_review()
            self.assertEqual(self.store.claim(), review)
            run = self.store.get_run(review)
            self.assertTrue(run["commitment_review"])
            with self.assertRaisesRegex(ValueError, "read-only"):
                self.store.stage_commitment(review, run["turn_id"], {"title": "Added by reviewer"})
            self.store.record_commitment_review_read(review, run["turn_id"], saved["sequence"])
            if complete:
                self.store.save_commitment({"status": "done"}, item_id=saved["id"], expected_revision=1)
                self.store.complete(review, "Agenda approval is open.", turn_id=run["turn_id"])
            else:
                self.store.stop_turn(review, run["turn_id"])
                self.assertEqual(self.store.commitments_snapshot()["reviewed_cursor"], 0)
        self.store.initialize()
        snapshot = self.store.commitments_snapshot()
        self.assertEqual(snapshot["latest_review_task_id"], review)
        self.assertEqual(snapshot["reviewed_cursor"], saved["sequence"])
        change, = snapshot["changes"]
        self.assertEqual((change["status"], change["previous"]["status"]), ("done", "open"))

    def test_bounded_review_orders_attention_and_advances_only_the_included_changes(self):
        for title, status, due in [("undated", "open", ""), ("closed", "done", "2020-01-01"),
                                   ("waiting", "waiting", "2026-12-04"), ("my work", "open", "2026-12-04")]:
            self.store.save_commitment(dict(title=title, status=status, due_date=due))
        review = self.store.start_commitment_review()
        self.store.claim()
        run = self.store.get_run(review)
        page = self.store.commitment_review_snapshot(2)
        self.assertEqual([r["title"] for r in page["items"]], ["my work", "waiting"])
        self.assertEqual([r["title"] for r in page["changes"]], ["undated", "closed"])
        self.assertEqual((page["other_open_items"], page["remaining_changes"]), (1, 2))
        self.store.record_commitment_review_read(review, run["turn_id"], page["cursor"])
        self.store.complete(review, "Reviewed two changes.", turn_id=run["turn_id"])
        next_page = self.store.commitment_review_snapshot(2)
        self.assertEqual([r["title"] for r in next_page["changes"]], ["waiting", "my work"])
        self.assertEqual(next_page["remaining_changes"], 0)
