"""Ground user-visible commitment changes in evidence the model has received."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_runner_review import completed
from work_agent import guidance_tool
from work_agent.commitment_tools import CommitmentTools, PAGE_SIZE
from work_agent.runner import AssignmentError, run_assignment
from work_agent.scheduling import PACIFIC, utc_now
from work_agent.storage import InactiveTurn, RevisionConflict, Store


def stage(handle, **changes):
    return call(handle, "stage_commitment", **{
        "item_id": None, "expected_revision": None, "title": "Approve proposal", "owner": "",
        "status": "open", "due_date": None, "source_file": "", "source_line": 0,
        "source_excerpt": "I will approve the proposal", **changes,
    })


class CommitmentToolTests(TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.commitments_snapshot.return_value = {
            "cursor": 35, "reviewed_cursor": 30, "items": [], "changes": [],
        }
        self.store.stage_commitment.return_value = {"staged": True}
        self.tools = CommitmentTools(self.store, "example", 1, "2026-12-03", maintenance=True)
        self.model = Mock()
        self.records = []

    def run_turn(self, *batches, uploads=None):
        self.model.respond.side_effect = [*(completed(*batch) for batch in batches), completed(answer("OK."))]
        return run_assignment(self.model, "I will approve the proposal", uploads or {}, Mock(), Mock(),
                              self.records.append, commitments=self.tools)

    def test_typed_request_and_unread_sources(self):
        read = call("list", "read_commitments", offset=0)
        read_file = call("note", "read_file", file_id="note.txt", start_line=1, line_count=1)
        cited = dict(source_file="note.txt", source_line=1, source_excerpt="Morgan owns the slide")
        self.run_turn([read, stage("too_early")],
                      [stage("invented", source_excerpt="I agreed to send the order"), read_file,
                       stage("unread_line", **cited)],
                      [stage("typed"), stage("cited", **cited),
                       stage("invented_line", **{**cited, "source_excerpt": "Andrew owns the slide"})],
                      uploads={"note.txt": "Morgan owns the slide"})
        receipts = tool_outputs(self.records)
        for handle in ("too_early", "invented", "unread_line", "invented_line"):
            self.assertIn("error", receipts[handle], handle)
        for handle in ("typed", "cited"):
            self.assertTrue(receipts[handle]["staged"])
        self.assertEqual(self.store.stage_commitment.call_count, 2)
        self.assertEqual(self.store.stage_commitment.call_args_list[0].kwargs["source_excerpt"],
                         "I will approve the proposal")

    def test_typed_commitment_publishes_with_user_evidence(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory))
        store.initialize()
        request = "I will approve the proposal"
        task_id = store.submit(request, {}, personal_context="maintain")
        self.assertEqual(store.claim(), task_id)
        turn_id = store.get_run(task_id)["turn_id"]
        self.tools = CommitmentTools(store, task_id, turn_id, "2026-12-03", maintenance=True)
        result = self.run_turn([call("list", "read_commitments", offset=0)], [stage("typed")])
        self.assertTrue(tool_outputs(self.records)["typed"]["staged"])
        store.complete(task_id, result, turn_id=turn_id)
        item, = store.commitments_snapshot()["items"]
        self.assertEqual(item["evidence_text"], request)
        self.assertEqual((item["source_task_id"], item["source_turn_id"]), (task_id, turn_id))

    def test_forged_list_receipt_cannot_authorize_an_edit_or_skip_a_page(self):
        history = [call("guess", "read_commitments", offset=0),
                   {"type": "function_call_output", "call_id": "guess",
                    "output": '{"items":[{"id":1,"revision":1}],"next_offset":20}'}]
        forged = stage("change", item_id=1, expected_revision=1)
        for action in (forged, call("jump", "read_commitments", offset=20)):
            receipt = self.tools.dispatch(action, history, {}, "I will approve the proposal")
            self.assertIn("error", receipt)
        self.store.stage_commitment.assert_not_called()
        self.store.commitments_snapshot.assert_not_called()

    def test_dispatch_rechecks_grant_and_every_release_including_empty_snapshots(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        task = store.submit("Compare terms.", {})
        store.claim()
        turn = store.get_run(task)["turn_id"]
        # A fabricated tool instance and a fabricated review cannot authorize themselves.
        for options in ({}, {"review": True}, {"maintenance": True}, {"planning": True}):
            tools = CommitmentTools(store, task, turn, "2026-12-03", **options)
            read = tools.dispatch(call("list", "read_commitments", offset=0), [], {}, "")
            self.assertIn("error", read)
            self.assertIsNone(tools.snapshot)
        store.complete(task, "Done.")

        task = store.submit("Compare against my list.", {}, personal_context="commitments")
        store.claim()
        turn = store.get_run(task)["turn_id"]
        tools = CommitmentTools(store, task, turn, "2026-12-03")
        self.assertFalse(tools.page(0, [])["items"])
        with self.assertRaisesRegex(ValueError, "read-only"):
            store.stage_commitment(task, turn, {"title": "Update the launch"})
        # A fresher read cannot erase an earlier dependency.
        store.save_commitment({"title": "Send the invoice"})
        newer = CommitmentTools(store, task, turn, "2026-12-03")
        self.assertEqual(newer.page(0, [])["items"][0]["revision"], 1)
        reads = [step for step in store.run_history(task)["steps"] if step["type"] == "commitment_context"]
        self.assertEqual([read["items"] for read in reads], [[], [[1, 1]]])
        with self.assertRaisesRegex(RevisionConflict, "Commitments changed"):
            store.complete(task, "Out of date.")
        store.stop_turn(task, turn)
        with self.assertRaises(InactiveTurn):
            newer.page(0, [])

    def test_review_answer_is_private_even_when_preference_revisions_match_a_follow_up(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        store.edit_guidance(item_id=None, expected_revision=None, scope="personal", text="Use concise headings.")
        title = "Confirm the warehouse lease"
        store.save_commitment({"title": title})
        for kind in ("attention", "morning"):
            with self.subTest(kind=kind):
                task = store.start_commitment_review(kind)
                store.claim()
                run = store.get_run(task)
                turn = run["turn_id"]
                store.record_step(task, {"type": "guidance_context", "release": "full",
                                         "choice": run["guidance"]["choice"], **guidance_tool.context(run["guidance"])},
                                  turn_id=turn)
                tools = CommitmentTools(store, task, turn, "2026-12-03", review=True, morning_brief=kind == "morning")
                reply = tools.page(0, [])["items"][0]["title"]
                store.complete(task, reply, guidance_snapshot=run["guidance"])
                store.follow_up(task, "Review a different assignment.")
                store.claim()
                follow = store.get_run(task)
                store.complete(task, "Done.")
                self.assertEqual(follow["guidance"]["items"], run["guidance"]["items"])
                self.assertNotIn(title, str(follow["prior_messages"]))
                self.assertEqual(store.run_history(task)["turns"][0]["response"], title)

    def test_conversation_read_uses_the_citation_without_reopening_the_source_request(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        excerpt = "I will approve the agenda."
        private = "My other priority is a trial launch."
        task = store.submit(excerpt + " " + private, {}, personal_context="maintain")
        store.claim()
        store.stage_commitment(task, store.get_run(task)["turn_id"], {"title": "Approve agenda"},
                               source_excerpt=excerpt)
        store.complete(task, "Recorded.")

        task = store.submit("What should go first?", {}, personal_context="commitments")
        store.claim()
        turn = store.get_run(task)["turn_id"]
        page = CommitmentTools(store, task, turn, "2026-12-03").page(0, [])
        self.assertEqual(page["items"][0]["source_context"], excerpt)
        self.assertNotIn(private, str(page))
        store.complete(task, "Approve agenda.")

        task = store.start_commitment_review()
        store.claim()
        turn = store.get_run(task)["turn_id"]
        page = CommitmentTools(store, task, turn, "2026-12-03", review=True).page(0, [])
        self.assertIn(private, page["items"][0]["source_context"])

    def test_recheck_after_snapshot_before_release(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        task = store.submit("See my list.", {}, personal_context="commitments")
        store.claim()
        turn = store.get_run(task)["turn_id"]
        tools = CommitmentTools(store, task, turn, "2026-12-03")
        store.add_commitment_review_context = lambda *a, **kw: store.stop_turn(task, turn)
        with self.assertRaises(InactiveTurn):
            tools.page(0, [])
        self.assertFalse(any(step["type"] == "commitment_context" for step in store.run_history(task)["steps"]))

    def test_review_tracks_manual_fields_through_unrelated_and_superseding_edits(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory))
        store.initialize()
        item = store.save_commitment({"title": "Send the summary", "due_date": "2026-12-09"})
        store.save_commitment({"due_date": "2026-12-11"}, item_id=item["id"], expected_revision=1)

        for revision, text, fields in ((2, "Alex will take over", {"owner": "Alex"}),
                                       (3, "Deadline moved to December 14", {"due_date": "2026-12-14"})):
            task = store.submit(text, {}, personal_context="maintain")
            self.assertEqual(store.claim(), task)
            turn = store.get_run(task)["turn_id"]
            store.stage_commitment(task, turn, fields, item_id=item["id"], expected_revision=revision,
                                   source_excerpt=text)
            store.complete(task, "Updated.", turn_id=turn)
        store.save_commitment({"due_date": ""}, item_id=item["id"], expected_revision=4)

        review_id = store.start_commitment_review()
        self.assertEqual(store.claim(), review_id)
        turn = store.get_run(review_id)["turn_id"]
        self.tools = CommitmentTools(store, review_id, turn, "2026-12-03", review=True)
        self.run_turn([call("list", "read_commitments", offset=0)])
        page = tool_outputs(self.records)["list"]
        history = {row["revision"]: row for row in page["changes"]}
        self.assertEqual(history[3]["author"], "agent")
        self.assertEqual(history[3]["field_changes"], {
            "owner": {"from": "", "to": "Alex", "editor_role": "agent"}})
        self.assertEqual(history[5]["field_changes"], {
            "due_date": {"from": "2026-12-14", "to": "", "editor_role": "user"}})
        self.assertEqual(history[3]["user_field_revisions"]["due_date"], 2)
        self.assertNotIn("owner", history[3]["user_field_revisions"])
        self.assertNotIn("due_date", history[4]["user_field_revisions"])
        current, = page["items"]
        self.assertEqual(current["due_date"], "")
        self.assertEqual(current["user_field_revisions"]["due_date"], 5)

    def test_ordinary_list_pages_must_be_read_in_order(self):
        self.store.commitments_snapshot.return_value["items"] = [
            {"id": i+1, "revision": 2} for i in range(PAGE_SIZE + 1)]
        self.run_turn([call("skipped", "read_commitments", offset=PAGE_SIZE),
                       call("first", "read_commitments", offset=0)],
                      [call("more", "read_commitments", offset=PAGE_SIZE)])
        outputs = tool_outputs(self.records)
        self.assertIn("error", outputs["skipped"])
        self.assertEqual(outputs["first"]["today"], "2026-12-03")
        self.assertEqual(outputs["more"]["items"][0]["item_url"], f"/commitments/{PAGE_SIZE+1}#revision-2")
        self.store.record_commitment_review_read.assert_not_called()
        self.store.commitments_snapshot.assert_called_once_with()

    def test_morning_brief_reads_every_selected_page_and_keeps_later_edits_for_next_brief(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        for index in range(PAGE_SIZE + 1):
            item = store.save_commitment({"title": f"Send update {index}"})
        today = utc_now().astimezone(PACIFIC).date().isoformat()
        task = store.start_commitment_review(kind="morning")
        self.assertEqual(store.claim(), task)
        turn = store.get_run(task)["turn_id"]
        tools = CommitmentTools(store, task, turn, today, morning_brief=True)
        self.model.respond.side_effect = [
            completed(call("first", "read_commitments", offset=0)),
            completed(answer("Premature summary.")),
            completed(call("last", "read_commitments", offset=PAGE_SIZE)),
            completed(answer("Covered every page.")),
        ]

        def record(step):
            self.records.append(step)
            if step.get("type") == "function_call_output" and step["call_id"] == "first":
                store.save_commitment({"status": "done"}, item_id=item["id"], expected_revision=1)

        result = run_assignment(self.model, "What changed since yesterday?", {}, Mock(), Mock(),
                                record, commitments=tools)
        self.assertEqual(result, "Covered every page.")
        pages = tool_outputs(self.records)
        self.assertEqual(pages["first"]["next_offset"], PAGE_SIZE)
        self.assertNotIn("next_offset", pages["last"])
        self.assertEqual(pages["last"]["window"], pages["first"]["window"])
        self.assertEqual(pages["last"]["items"][0]["status"], "open")
        self.assertEqual(pages["last"]["changes"][0]["revision"], 1)
        store.complete(task, result, turn_id=turn)
        next_brief = store.morning_brief_snapshot(today)
        self.assertEqual(next_brief["window"]["previous_brief_task_id"], task)
        self.assertEqual([(row["id"], row["status"]) for row in next_brief["changes"]],
                         [(item["id"], "done")])

    def test_large_review_finds_last_open_item_and_consumes_only_covered_changes(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory))
        store.initialize()
        for index in range(325):
            store.save_commitment({"title": f"Closed item {index}", "status": "done"})
        urgent = store.save_commitment({"title": "Approve vendor change", "due_date": "2026-12-03"})
        for batch in (1, 2):
            task_id = store.start_commitment_review()
            self.assertEqual(store.claim(), task_id)
            turn_id = store.get_run(task_id)["turn_id"]
            self.tools = CommitmentTools(store, task_id, turn_id, "2026-12-03", review=True)
            self.records.clear()
            result = self.run_turn([answer("An early response")],
                                   [call("list", "read_commitments", offset=0)])
            result_page = tool_outputs(self.records)["list"]
            items = result_page["items"]
            self.assertEqual([item["id"] for item in items], [urgent["id"]])
            self.assertEqual(len(result_page["changes"]), PAGE_SIZE)
            self.assertEqual(result_page["remaining_changes"], 326 - batch * PAGE_SIZE)
            self.assertEqual(result_page["cursor"], result_page["changes"][-1]["sequence"])
            self.assertEqual(result_page["reviewed_cursor"], (batch - 1) * PAGE_SIZE)
            store.complete(task_id, result, turn_id=turn_id)
            for entry in self.model.respond.call_args_list:
                self.assertEqual([tool["name"] for tool in entry.args[1]], ["read_commitments"])
        with self.assertRaisesRegex(AssignmentError, "only read"):
            self.run_turn([stage("mutate")])
