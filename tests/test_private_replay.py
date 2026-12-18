"""Permission changes apply to the full request, including derived workspace records."""

import json
import os
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from tests.pdf_fixture import make_pdf
from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.watch_subjects import observer
from work_agent.web import create_app
from work_agent.workbench import WorkbenchResult


class Capture:
    def __init__(self, *batches):
        self.sent = []
        self.responses = iter(batches)

    def respond(self, history, tools, instructions, *, max_tool_calls):
        self.sent.append(deepcopy((history, tools, instructions)))
        return next(self.responses)


class PrivateReplayTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.data)
        self.store.initialize()
        self.private = uuid4().hex
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None,
                                 text="Launch after clearance " + self.private, horizon="long")

    def send(self, client, request, path="/tasks", *, files=None, status="completed", **fields):
        response = client.post(path, data={"request": request, **fields}, files=files, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        return self.wait(client, response.headers["location"], status)

    def wait(self, client, path, status="completed"):
        for _ in range(250):
            history = client.get(path + "/history").json()
            if history["status"] not in ("queued", "running"):
                self.assertEqual(history["status"], status, history.get("error"))
                return path
            time.sleep(.02)
        self.fail("The worker did not finish.")

    def test_file_reply_keeps_the_manifest_but_a_narrower_answer_only_binds_new_outputs(self):
        private_name = self.private + ".md"
        for choice, request, target in (("inherit", "", private_name), ("none", "Save fresh.md.", "fresh.md")):
            model = Capture(
                complete(call("files", "declare_deliverables", names=[private_name])),
                complete(call("ask", "request_user_input", question="Attach the invoice.")),
                complete(call("save", "write_artifact", name=target, content="OK.")), complete(answer("Saved.")))
            with self.subTest(choice=choice), TestClient(create_app(self.data, model)) as client:
                path = self.send(client, "Make a report.", personal_context="goal:1:1", status="waiting")
                turn, = client.get(path + "/history").json()["turns"]
                self.send(client, request, path + "/answer", files={"files": ("invoice.txt", b"Total 12")},
                          turn_id=turn["id"], personal_context=choice)
                history = client.get(path + "/history").json()
                self.assertIn(private_name, json.dumps(history["turns"][0]))
                self.assertEqual(history["deliveries"], [{"name": target, "saved": True}])
                self.assertEqual(current_input(model.sent[2][0])["answer_deliveries"]["outstanding"], [target])
                if choice == "none":
                    self.assertNotIn(self.private, json.dumps(model.sent[2:]))

    def test_preference_retired_after_queue_cannot_resurface_via_inherited_names(self):
        for recovery in (False, True):
            preference = self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None,
                                                   text="Use the internal code " + self.private)
            task = self.store.submit("Make the report.", {})
            self.assertEqual(self.store.claim(), task)
            run = self.store.get_run(task)
            self.store.record_step(task, {"type": "guidance_context", "items": run["guidance"]["items"]})
            self.store.expect_files(task, [self.private + ".md"], turn_id=run["turn_id"])
            if recovery:
                self.store.complete(task, "Still working.")
            else:
                self.store.wait_for_input(task, "What next?", turn_id=run["turn_id"])
                self.store.answer(task, run["turn_id"], "Save fresh.md.")
            self.assertEqual(self.store.claim(), task)
            if recovery:
                interrupted = self.store.run_history(task)["turns"][-1]["id"]
                self.store.initialize()
                self.assertNotEqual(self.store.run_history(task)["turns"][-1]["id"], interrupted)
                self.assertEqual(self.store.claim(), task)
            self.store.edit_guidance(item_id=preference, expected_revision=1, text="", retire=True)
            if recovery:
                self.assertIsNone(self.store.get_run(task))
                self.assertEqual(self.store.get_task(task)["status"], "waiting")
            else:
                active = self.store.get_run(task)
                self.assertEqual(active["answer_deliveries"]["outstanding"], ["fresh.md"])
                self.assertNotIn(self.private, json.dumps(active))
                self.store.stop_turn(task, active["turn_id"])

    def test_unverified_pin_cannot_be_read_by_guessing_its_pdf_reference(self):
        source = self.store.submit("Archive.", {"archive.pdf": make_pdf(["Statement " + self.private])})
        self.store.claim()
        turn = self.store.get_run(source)["turn_id"]
        self.store.complete(source, "Filed.")
        task = self.store.submit("Check the statement.", {"current.pdf": make_pdf(["Statement received."])},
                                 prior_revision=(source, "archive.pdf", None))
        pin = self.store.get_task(task)["prior_artifacts"][0]["reference_id"]
        with self.store._connection() as db:
            db.execute("DELETE FROM turn_context WHERE turn_id=?", (turn,))
        model = Capture(complete(
            call("guess", "search_pdf_pages", source=pin, query="Statement", offset=0),
            call("locate", "locate_pdf_page", source=pin, page=1),
            call("read", "read_prior_artifact", reference_id=pin, start_line=1, line_count=1),
            call("allowed", "search_pdf_pages", source="current.pdf", query="Statement", offset=0)),
            complete(answer("Ready.")))
        with TestClient(create_app(self.data, model)) as client:
            self.wait(client, f"/tasks/{task}")
        self.assertNotIn("archive.pdf", json.dumps(model.sent))
        self.assertNotIn(self.private, json.dumps(model.sent))
        receipts = tool_outputs(model.sent[-1][0])
        for key in ("guess", "locate", "read"):
            self.assertIn("error", receipts[key])
        self.assertEqual(receipts["allowed"]["matches"][0]["page"], 1)
        self.assertIn(self.private, self.store.read_prior_text(task, pin).decode())

    def test_watched_labels_and_claims_require_public_provenance_before_search(self):
        now = datetime(2026, 11, 25, 17, tzinfo=UTC)
        source = self.store.submit("Save terms.", {"rates.txt": b"Total 12."}, personal_context="goal:1:1")
        self.store.claim()
        turn = self.store.get_run(source)["turn_id"]
        self.store.stage(source, self.private + ".md", self.private)
        self.store.stage_project_note(source, turn, self.private, 0,
                                      [{"text": self.private, "sources": ["../uploads/rates.txt#L1"]}])
        self.store.complete(source, "Saved.")
        model = Capture()
        with TestClient(create_app(self.data, model, clock=lambda: now)) as client:
            for fields in ({"source_task": source, "source_name": self.private + ".md", "source_revision": 1},
                           {"note_id": 1}):
                if "note_id" in fields:
                    with self.store._connection() as db:
                        db.execute("DELETE FROM turn_context WHERE turn_id=?", (turn,))
                watch = self.store.create_watch("Check for changes.", "daily", None, "15:00", now=now, subject=fields)
                subject = self.store.get_watch(watch)["subject"]
                self.assertIn(self.private, subject["label"])
                with self.assertRaises(ValueError):
                    observer(self.store, subject)(1, 1)
                check = self.store.enqueue_watch_now(watch, now=now)
                self.wait(client, f"/tasks/{check}", "failed")
                self.assertIn("cannot be shared", self.store.get_task(check)["error"])
        self.assertEqual(model.sent, [])

    def test_narrowed_turn_keeps_upload_but_cannot_reopen_private_content_or_filename(self):
        model = Capture(complete(
            {"type": "reasoning", "encrypted_content": self.private},
            call("save", "write_artifact", name="draft.md", content=self.private),
            call("extra", "write_artifact", name=self.private + ".md", content="Notes.")),
            complete(answer("Drafted with " + self.private)),
            complete(call("reopen", "read_saved_artifact", name="draft.md", start_line=1, line_count=1)),
            complete(answer("Read the draft.")))
        with TestClient(create_app(self.data, model)) as client:
            path = self.send(client, "Evaluate these terms.", files={"files": ("terms.txt", b"Price 7")},
                             personal_context="goal:1:1")
            self.assertIn(self.private, json.dumps(model.sent[0]))
            self.assertEqual(client.get(path + "/artifacts/draft.md?download=1").text, self.private)
            self.send(client, "Check the draft.", path + "/follow-up", personal_context="goal:1:1")
            self.assertEqual(tool_outputs(model.sent[-1][0])["reopen"]["lines"][0]["text"], self.private)

        def inspect(label, source, name):
            return call(label, "run_python", inputs=[{"name": name, "source": source}],
                        code="print('inspected')", output_name="")

        model = Capture(complete(
            call("guess", "read_saved_artifact", name="draft.md", start_line=1, line_count=1),
            call("replace", "write_artifact", name="draft.md", content="Overwrite."),
            {**call("range", "read_line_range", source={"artifact": "draft.md"},
                    line_number=1, start_char=0, char_count=20),
             "caller": {"type": "program", "caller_id": "inspect"}},
            inspect("hidden", "saved", "draft.md"), inspect("allowed", "upload", "terms.txt"),
            call("read", "read_file", file_id="terms.txt", start_line=1, line_count=1)),
            complete(answer("At 7 each, 12 units cost 84.")))
        with patch.dict(os.environ, WORK_AGENT_WORKBENCH="1"), patch(
                "work_agent.web.workbench.execute", return_value=WorkbenchResult("inspected", "", None)) as execute:
            with TestClient(create_app(self.data, model)) as client:
                self.send(client, "Compare 12 units.", path + "/follow-up", personal_context="none")
                self.assertIn(self.private, client.get(path + "/history").text)
                self.assertEqual(client.get(path + "/artifacts/draft.md?download=1").text, self.private)
        self.assertNotIn(self.private, json.dumps(model.sent))
        self.assertNotIn("saved_artifacts", current_input(model.sent[0][0]))
        receipts = tool_outputs(model.sent[-1][0])
        for key in ("guess", "range", "hidden", "replace"):
            self.assertIn("error", receipts[key])
        self.assertEqual(receipts["read"]["lines"][0]["text"], "Price 7")
        self.assertTrue(receipts["allowed"]["ok"])
        execute.assert_called_once_with("print('inspected')", {"terms.txt": b"Price 7"}, None)

    def test_legacy_work_without_provenance_keeps_history_but_is_not_recalled_or_discovered(self):
        # Simulate a pre-upgrade assignment with an agent-authored note, method and file.
        source = self.store.submit("Compare tariffs for Oak Warehouse.", {"rates.txt": b"Freight 12."})
        self.store.claim()
        turn = self.store.get_run(source)["turn_id"]
        self.store.stage_project_note(source, turn, "Oak Warehouse", 0, [
            {"text": self.private, "sources": ["../uploads/rates.txt#L1"]}])
        self.store.stage(source, "tariffs.md", "Tariffs " + self.private)
        self.store.complete(source, self.private)
        self.store.save_method(source, "Tariffs " + self.private, "Oak Warehouse", "Compare tariffs.", "Invoice")
        pinned = self.store.submit("Read the earlier report.", {}, prior_revision=(source, "tariffs.md", 1))
        with self.store._connection() as db:
            db.execute("DELETE FROM turn_context WHERE turn_id=?", (turn,))
        self.store.initialize()
        self.assertEqual(self.store.claim(), pinned)
        self.assertEqual(self.store.get_run(pinned)["prior_artifacts"], [])
        self.assertEqual(self.store.run_history(pinned)["prior_artifacts"][0]["name"], "tariffs.md")
        self.store.complete(pinned, "Source unavailable.")
        visible = self.store.submit("Other tariff report.", {})
        self.assertEqual(self.store.claim(), visible)
        self.store.stage(visible, "public.md", "Tariffs are unchanged.")
        self.store.complete(visible, "Saved.")
        model = Capture(complete(
            call("search", "search_saved_work", query="tariffs"),
            call("notes", "search_project_notes", query="Oak Warehouse"),
            call("open", "read_project_note", scope="Oak Warehouse"),
            call("method", "read_method", method_id=1)),
            complete(answer("Reviewed the available file.")))
        with TestClient(create_app(self.data, model)) as client:
            self.send(client, "Compare Oak Warehouse tariffs.")
            self.assertIn(self.private, client.get("/notes/1").text)
            self.assertIn(self.private, client.get("/methods").text)
            rejected = client.post(f"/tasks/{source}/artifacts/tariffs.md/revisions/1/new-assignment",
                                   data={"request": "Read it."}, follow_redirects=False)
            self.assertEqual(rejected.status_code, 400)
        self.assertNotIn(self.private, json.dumps(model.sent))
        receipts = tool_outputs(model.sent[-1][0])
        self.assertEqual([r["name"] for r in receipts["search"]["candidates"]], ["public.md"])
        self.assertEqual(receipts["notes"]["notes"], [])
        self.assertIn("error", receipts["open"])
        self.assertIn("error", receipts["method"])

    def test_weekly_pin_stops_before_private_revision_and_its_manual_edits(self):
        now = datetime(2026, 11, 25, 17, tzinfo=UTC)
        schedule = self.store.create_schedule("Track price changes.", 4, "09:00", now=now)
        start = self.store.enqueue_schedule_now(schedule, now=now)
        self.assertEqual(self.store.claim(), start)
        self.store.stage(start, "brief.md", "No change in price.")
        self.store.complete(start, "Report saved.")
        self.store.save_markdown(start, "brief.md", "Reviewed baseline.", 1)
        self.store.follow_up(start, "Update my brief.", personal_context="goal:1:1")
        self.assertEqual(self.store.claim(), start)
        self.store.stage(start, "brief.md", self.private)
        self.store.complete(start, "Updated.")
        self.store.save_markdown(start, "brief.md", self.private + " Edited.", 3)
        following = self.store.enqueue_schedule_now(schedule, now=now)
        self.assertEqual(self.store.claim(), following)
        pin, = self.store.get_run(following)["prior_artifacts"]
        self.assertEqual(pin["revision"], 2)
        self.assertEqual(self.store.read_prior_text(following, pin["reference_id"]), b"Reviewed baseline.")
        with self.assertRaises(ValueError):
            self.store.pin_saved_work(following, start, "brief.md", 4)
        self.assertIn(self.private, self.store.read_artifact(start, "brief.md").decode())

    def test_reverse_evidence_paths_do_not_restore_a_private_source_after_its_scope_was_removed(self):
        original = self.store.submit("File the signed order.", {"order.txt": b"Seal all cartons."})
        self.store.claim()
        self.store.stage(original, "receipt.md", "[Original](../uploads/order.txt#L1)")
        self.store.complete(original, "Filed.")
        review = self.store.submit("Check the new terms.", {"update.txt": b"Priority cartons only."},
                                   prior_revision=(original, "order.txt", None))
        self.store.claim()
        run = self.store.get_run(review)
        pin, = run["prior_artifacts"]
        earlier = f"../prior-artifacts/{pin['reference_id']}#L1"
        self.store.stage(review, self.private + ".md", f"[Earlier]({earlier})")
        self.store.stage_project_note(review, run["turn_id"], "Dispatch", 0,
                                      [{"text": self.private, "sources": [earlier]}])
        self.store.stage_evidence_change(review, run["turn_id"], "../uploads/update.txt#L1", earlier,
                                         "qualifies", "Dispatch", self.private)
        self.store.complete(review, "Checked.")
        with self.store._connection() as db:
            db.execute("DELETE FROM turn_context WHERE turn_id=?", (run["turn_id"],))
        history = self.store.evidence_uses(original, "order.txt", None)
        self.assertIn(self.private, json.dumps(history))
        self.assertEqual(len(history["citing_revisions"]), 2)
        visible = self.store.find_evidence_uses(original, {"upload": "order.txt"})
        self.assertNotIn(self.private, json.dumps(visible))
        self.assertEqual([r["name"] for r in visible["citing_revisions"]], ["receipt.md"])
        self.assertFalse(visible["note_claims"] or visible["related_assignments"] or visible["evidence_changes"])
