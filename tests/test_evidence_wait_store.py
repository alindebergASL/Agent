import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

from work_agent.storage import RevisionConflict, Store


NOW = datetime(2026, 11, 30, 21, 45, tzinfo=UTC)
TOOL = "mcp_vendors__freight"


class EvidenceWaitStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()
        self.task = self.store.submit("When the A-01 freight rate arrives, finish the comparison.", {})
        self.assertEqual(self.store.claim(), self.task)
        self.turn = self.store.get_run(self.task)["turn_id"]
        self.question = "What is the freight rate for A-01?"
        self.watch = self.store.wait_for_evidence(self.task, self.question, turn_id=self.turn,
                                                  condition="An approved rate for A-01 appears", source_tool=TOOL, now=NOW)

    def begin_check(self):
        check, = self.store.enqueue_due_watches(now=NOW)
        self.assertEqual(self.store.claim(), check)
        run = self.store.get_run(check)
        wait = run["watch"]["evidence_wait"]
        self.assertEqual(wait["source_tool"], TOOL)
        self.assertEqual(wait["task_id"], self.task)
        self.assertEqual(wait["question"], self.question)
        return check, run["turn_id"]

    def stage_match(self, check, turn, **fields):
        value = {"source": "vendors", "tool": "freight", "data": {"quote": "A-01", "rate": 85}, **fields}
        ref = "1" * 32
        self.store.record_step(check, {"type": "function_call_output", "source_ref": ref,
                                       "output": json.dumps(value)}, turn_id=turn)
        link = f"/tasks/{check}/evidence/{ref}"
        self.store.stage_watch_assessment(check, turn, outcome="material", summary="Rate available.", evidence=[link],
            findings=[{"key": "a-01", "title": "Rate approved", "why": "This rate answers the question.",
                       "evidence": [link]}])
        return link

    def test_due_interval_restart_and_immutable_handoff(self):
        initial, initial_turn = self.begin_check()
        self.store.stage_watch_assessment(initial, initial_turn, outcome="unavailable", summary="Source offline",
                                          evidence=[], findings=[])
        self.store.complete(initial, "Source offline")
        self.store.initialize()
        self.assertEqual(self.store.get_task(self.task)["status"], "waiting")
        self.assertEqual(self.store.enqueue_due_watches(now=NOW + timedelta(seconds=899)), [])
        check, = self.store.enqueue_due_watches(now=NOW + timedelta(hours=3))
        self.assertEqual(self.store.enqueue_due_watches(now=NOW + timedelta(hours=3)), [])
        self.assertEqual(self.store.claim(), check)
        link = self.stage_match(check, self.store.get_run(check)["turn_id"])
        self.store.complete(check, "Approved.")
        self.assertEqual(self.store.claim(), self.task)
        answer = self.store.get_run(self.task)["evidence_answer"]
        self.assertEqual(answer["evidence"], [link])
        self.assertEqual(self.store.get_task(self.task)["turns"][-1]["evidence_watch_id"], self.watch)
        self.assertEqual(self.store.enqueue_due_watches(now=NOW + timedelta(days=2)), [])
        self.store.initialize()
        interrupted = self.store.get_task(self.task)["turns"][-1]["id"]
        self.store.continue_turn(self.task, interrupted)
        self.assertEqual(self.store.claim(), self.task)
        self.assertEqual(self.store.get_run(self.task)["evidence_answer"], answer)
        self.store.complete(self.task, "Compared")
        self.store.follow_up(self.task, "An independent request.")
        self.store.claim()
        self.assertIsNone(self.store.get_run(self.task)["evidence_answer"])

    def test_failed_evidence_answer_can_retry_and_correction_retains_link(self):
        check, turn = self.begin_check()
        link = self.stage_match(check, turn)
        self.store.complete(check, "Matched.")
        self.assertEqual(self.store.watch_attention()[0]["resumed_task_id"], self.task)
        self.store.claim()
        for _ in range(2):
            active = self.store.get_run(self.task)
            self.assertEqual(active["evidence_answer"]["evidence"], [link])
            self.store.fail(self.task, "Transient failure", turn_id=active["turn_id"])
            self.assertTrue(self.store.get_task(self.task)["can_retry_evidence_answer"])
            self.store.continue_turn(self.task, active["turn_id"])
            self.assertEqual(self.store.claim(), self.task)
        active = self.store.get_run(self.task)
        self.store.correct_turn(self.task, active["turn_id"], "Change the destination for this quote.")
        self.store.claim()
        corrected = self.store.get_run(self.task)
        self.assertTrue(corrected["evidence_answer"]["historical"])
        self.assertEqual(corrected["evidence_answer"]["evidence"], [link])
        self.assertIn(link, str(corrected["prior_messages"]))
        self.store.fail(self.task, "Failed correction")
        self.assertFalse(self.store.get_task(self.task)["can_retry_evidence_answer"])

    def test_late_check_after_manual_answer_or_stop_does_not_queue_an_answer(self):
        check, check_turn = self.begin_check()
        self.stage_match(check, check_turn)
        self.store.stop_turn(self.task, self.turn)
        with self.assertRaises(RevisionConflict):
            self.store.complete(check, "Approved.")
        self.assertEqual(self.store.get_task(self.task)["status"], "stopped")
        self.assertEqual(self.store.watch_attention(), [])
        self.assertIsNone(self.store.get_task(self.task)["evidence_wait"])

    def test_concurrent_manual_and_automatic_answer_settle_once(self):
        check, check_turn = self.begin_check()
        self.stage_match(check, check_turn)
        start = Barrier(2)

        def finish(auto):
            start.wait(timeout=5)
            try:
                if auto:
                    self.store.complete(check, "Approved.")
                else:
                    self.store.answer(self.task, self.turn, "85")
                return True
            except (ValueError, RevisionConflict):
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(finish, [True, False]))
        self.assertCountEqual(results, [True, False])
        self.assertEqual([t["kind"] for t in self.store.get_task(self.task)["turns"]], ["initial", "answer"])

    def test_archived_receipt_cannot_satisfy_wait(self):
        check, check_turn = self.begin_check()
        self.stage_match(check, check_turn, source_url="/tasks/old/evidence/old")
        with self.assertRaisesRegex(RevisionConflict, "fresh evidence"):
            self.store.complete(check, "Approved.")
        self.assertEqual(self.store.watch_attention(), [])
        self.assertEqual(self.store.get_task(self.task)["status"], "waiting")
