import tempfile
import unittest
from pathlib import Path

from work_agent.storage import InactiveTurn, Store


class DeliveryStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()
        self.task = self.store.submit("Save a note and the receiving CSV.", {})
        self.turn = self.claim()

    def claim(self):
        self.assertEqual(self.store.claim(), self.task)
        return self.store.get_run(self.task)["turn_id"]

    def begin_delivery(self):
        self.store.expect_files(self.task, ["note.md", "receiving.csv"], turn_id=self.turn)
        self.store.stage(self.task, "note.md", "Original.", turn_id=self.turn)
        self.store.complete(self.task, "Saved the note.", turn_id=self.turn)
        self.assertEqual(self.store.get_task(self.task)["status"], "queued")
        return self.claim()

    def test_recovery_pins_user_edit_and_bounds_restarts(self):
        recovery = self.begin_delivery()
        self.store.save_markdown(self.task, "note.md", "User edit.", 1)
        self.store.stage(self.task, "receiving.csv", "Unpublished")
        self.store.initialize()
        self.assertIsNone(self.store.read_artifact(self.task, "receiving.csv"))
        restarted = self.claim()
        self.assertGreater(restarted, recovery)
        self.assertEqual(self.store.read_run_artifact(self.task, restarted, "note.md"), b"User edit.")
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.store.stage(self.task, "note.md", "Unwanted replacement.")
        self.store.initialize()
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.get_task(self.task)["status"], "interrupted")
        self.store.continue_turn(self.task, restarted)
        self.claim()
        self.store.stage(self.task, "receiving.csv", "qty\n43")
        self.store.complete(self.task, "Done.")
        self.assertEqual(self.store.get_task(self.task)["status"], "completed")
        self.assertEqual(self.store.read_artifact(self.task, "note.md"), b"User edit.")
        self.assertEqual(self.store.read_artifact(self.task, "receiving.csv"), b"qty\n43")
        self.assertTrue(all(item["saved"] for item in self.store.list_tasks()[0]["deliveries"]))

    def test_older_file_cannot_satisfy_a_new_request_and_no_progress_stays_paused(self):
        self.store.stage(self.task, "receiving.csv", "old")
        self.store.complete(self.task, "Saved.")
        self.store.follow_up(self.task, "Update the CSV and save the note.")
        update = self.claim()
        self.store.expect_files(self.task, ["receiving.csv", "note.md"], turn_id=update)
        self.store.stage(self.task, "note.md", "New note.")
        self.store.complete(self.task, "Saved a note.")
        self.claim()
        self.assertEqual(self.store.get_run(self.task)["delivery_recovery"],
                         {"saved": ["note.md"], "outstanding": ["receiving.csv"]})
        self.store.complete(self.task, "I could not finish.")
        self.store.initialize()
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.get_task(self.task)["status"], "interrupted")

    def test_failed_recovery_can_continue_without_restarting_saved_work(self):
        turn = self.begin_delivery()
        self.store.fail(self.task, "Provider unavailable.", turn_id=turn)
        self.store.initialize()
        self.assertIsNone(self.store.claim())
        self.store.continue_turn(self.task, turn)
        self.claim()
        self.assertEqual(self.store.get_run(self.task)["delivery_recovery"],
                         {"saved": ["note.md"], "outstanding": ["receiving.csv"]})
        self.assertEqual(len(self.store.artifact_revisions(self.task, "note.md")), 1)

    def test_stop_and_correction_supersede_work(self):
        recovery = self.begin_delivery()
        self.store.stop_turn(self.task, recovery)
        self.store.initialize()
        self.assertIsNone(self.store.claim())
        self.store.follow_up(self.task, "Just explain the result.")
        turn = self.claim()
        self.store.expect_files(self.task, ["extra.md"], turn_id=turn)
        self.store.correct_turn(self.task, turn, "Disregard the extra output; just explain.")
        with self.assertRaises(InactiveTurn):
            self.store.complete(self.task, "Stale result.", turn_id=turn)
        self.claim()
        self.store.complete(self.task, "Explained.")
        self.assertEqual(self.store.get_task(self.task)["deliveries"], [])
        self.assertEqual(self.store.get_task(self.task)["status"], "completed")

    def test_blocked_work_keeps_its_obligations_without_starting_recovery(self):
        self.store.expect_files(self.task, ["receiving.csv"], turn_id=self.turn)
        self.store.wait_for_input(self.task, "Which receiving location?", turn_id=self.turn)
        self.store.initialize()
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.get_task(self.task)["status"], "waiting")
        self.store.answer(self.task, self.turn, "North")
        self.claim()
        self.store.complete(self.task, "Returning to the original work.")
        self.claim()
        self.assertEqual(self.store.get_run(self.task)["delivery_recovery"]["outstanding"], ["receiving.csv"])

    def test_answer_cannot_introduce_an_alias_by_declaration_or_direct_write(self):
        self.store.expect_files(self.task, ["receiving.csv"], turn_id=self.turn)
        self.store.wait_for_input(self.task, "Which location?", turn_id=self.turn)
        self.store.answer(self.task, self.turn, "North")
        turn = self.claim()
        with self.assertRaises(ValueError):
            self.store.expect_files(self.task, ["receiving.csv", "deliveries.csv"], turn_id=turn)
        for stage in (lambda: self.store.stage(self.task, "deliveries.csv", "qty\n43", turn_id=turn),
                      lambda: self.store.stage_workbench_output(self.task, "deliveries.csv", b"qty\n43", turn_id=turn)):
            with self.assertRaises(ValueError):
                stage()
        self.store.stage(self.task, "receiving.csv", "qty\n43", turn_id=turn)
        self.store.complete(self.task, "Done.", turn_id=turn)
        self.assertEqual(self.store.get_task(self.task)["deliveries"], [{"name": "receiving.csv", "saved": True}])
        self.assertIsNone(self.store.claim())

    def test_answer_can_explicitly_add_an_output_to_existing_obligations(self):
        self.store.expect_files(self.task, ["receiving.csv"], turn_id=self.turn)
        self.store.wait_for_input(self.task, "Which location?", turn_id=self.turn)
        self.store.answer(self.task, self.turn, "North. Also save location.md. Save ignored.xlsx.")
        turn = self.claim()
        expected = {"saved": [], "outstanding": ["location.md", "receiving.csv"]}
        self.assertEqual(self.store.get_run(self.task)["answer_deliveries"], expected)
        self.store.initialize()
        self.store.continue_turn(self.task, turn)
        turn = self.claim()
        self.assertEqual(self.store.get_run(self.task)["answer_deliveries"], expected)
        self.assertIsNone(self.store.get_run(self.task)["delivery_recovery"])
        with self.assertRaises(ValueError):
            self.store.expect_files(self.task, ["extra.md"], turn_id=turn)
        self.store.stage(self.task, "receiving.csv", "qty\n43", turn_id=turn)
        self.store.stage(self.task, "location.md", "North", turn_id=turn)
        self.store.complete(self.task, "Done.", turn_id=turn)
        self.assertIsNone(self.store.claim())

    def test_answer_without_an_inherited_manifest_can_declare_outputs(self):
        self.store.wait_for_input(self.task, "What format should I use?", turn_id=self.turn)
        self.store.answer(self.task, self.turn, "A receiving spreadsheet and a note.")
        turn = self.claim()
        self.store.expect_files(self.task, ["receiving.xlsx", "summary.md"], turn_id=turn)
        self.assertEqual([f["name"] for f in self.store.get_task(self.task)["deliveries"]],
                         ["receiving.xlsx", "summary.md"])
