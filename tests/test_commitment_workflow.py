"""Exercise a single commitments list across independent assignments and an app restart."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.web import create_app


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "commitments"
INTAKE_REQUEST = "I’m Andrew. Pick up my commitments and the things I’m waiting on from these planning notes."
UPDATE_REQUEST = "Update my commitments from this follow-up."
AGENDA = "Finalize the session agenda"
SLIDE = "Deliver the sizing slide"
APPROVAL = "Approve the delivered sizing slide"
APPROVAL_QUOTE = "Andrew agreed to approve the delivered sizing slide."
DEPENDENCY = "The agenda cannot be finalized until that approval."


def stage(handle, filename, line, *, title=None, owner=None, status=None, due_date=None, item=None, source_excerpt=""):
    return call(handle, "stage_commitment", title=title, owner=owner, status=status, due_date=due_date,
                item_id=item["id"] if item else None, expected_revision=item["revision"] if item else None,
                source_file=filename, source_line=line, source_excerpt=source_excerpt)


class CommitmentModel:
    """Scripted decisions run through the application's actual model/tool loop."""

    def respond(self, history, tools, instructions, *, max_tool_calls):
        assignment = current_input(history)
        outputs = tool_outputs(history)
        for handle, receipt in outputs.items():
            if receipt.get("error"):
                raise AssertionError(f"{handle}: {receipt}")
        files = assignment["uploaded_files"]
        if "list" not in outputs:
            reads = [call("list", "read_commitments", offset=0)]
            if files:
                filename, = files
                reads.append(call("note", "read_file", file_id=filename, start_line=1, line_count=4))
            return complete(*reads)

        snapshot = outputs["list"]
        items = {item["title"]: item for item in snapshot["items"]}
        if not files:
            if APPROVAL in items:
                change_titles = {change["title"] for change in snapshot["changes"]}
                if change_titles != {SLIDE, APPROVAL}:
                    raise AssertionError(f"Missing handoff in the review: {snapshot}")
                approval = items[APPROVAL]
                agenda = items[AGENDA]
                return complete(answer(
                    f"Approve the sizing slide first. {approval['source_context']} "
                    f"[Slide approval]({approval['item_url']}). "
                    f"The [agenda]({agenda['item_url']}) is due {agenda['due_date']}."
                ))
            return complete(answer(f"Finalize the session agenda. The sizing slide is with {items[SLIDE]['owner']}."))

        filename, = files
        lines = [line["text"] for line in outputs["note"]["lines"]]
        if assignment["request"] == INTAKE_REQUEST:
            if "agenda" not in outputs:
                assert "Andrew" in lines[1] and "Morgan" in lines[2] and "idea only" in lines[3]
                # Intentionally restage the original values on repeat intake. Persistence must
                # preserve the manual edit even if the model tries to add the same items again.
                return complete(
                    stage("agenda", filename, 2, title=AGENDA, owner="Andrew", status="open", due_date="2026-12-09"),
                    stage("slide", filename, 3, title=SLIDE, owner="Morgan", status="waiting", due_date="2026-12-08"),
                )
            return complete(answer("Recorded the agenda and sizing commitments."))
        if assignment["request"] != UPDATE_REQUEST:
            raise AssertionError(f"Unexpected request: {assignment['request']}")
        if "delivered" not in outputs:
            assert "Morgan delivered" in lines[1] and "until that approval" in lines[2]
            return complete(stage("delivered", filename, 2, item=items[SLIDE], status="done"),
                            stage("approval", filename, 3, title=APPROVAL, owner="Andrew", status="open",
                                  source_excerpt=APPROVAL_QUOTE))
        return complete(answer("Morgan delivered the slide. Andrew owns the approval."))


class CommitmentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def app(self):
        return TestClient(create_app(data_dir=self.data, model=CommitmentModel()))

    def completed(self, client, response):
        self.assertEqual(response.status_code, 303, response.text)
        task = urlsplit(response.headers["location"]).path
        deadline = time.monotonic() + 15
        while True:
            history = client.get(task + "/history").json()
            if history["status"] not in {"queued", "running"}:
                self.assertEqual(history["status"], "completed", history)
                return task
            if time.monotonic() >= deadline:
                self.fail(f"Timed out at {task}: {history}")
            time.sleep(.03)

    def submit(self, client, request, filename):
        return self.completed(client, client.post(
            "/tasks", files=[("files", (filename, (EXAMPLE / filename).read_bytes(), "text/plain"))],
            data={"request": request, "personal_context": "maintain"}, follow_redirects=False,
        ))

    def items(self):
        rows = Store(self.data).commitments_snapshot()["items"]
        by_title = {item["title"]: item for item in rows}
        self.assertEqual(len(by_title), len(rows), "Duplicate commitments in the list")
        return by_title

    def assert_source(self, client, item_id, task, filename, line):
        link = f"{task}/uploads/{filename}#L{line}"
        self.assertIn(link, client.get(f"/commitments/{item_id}").text)
        page = client.get(link)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'id="L{line}"', page.text)
        self.assertIn((EXAMPLE / filename).read_text().splitlines()[line - 1], page.text)

    def test_only_granted_reads_reach_the_model_and_only_formal_reviews_advance_the_cursor(self):
        store = Store(self.data)
        store.initialize()
        title = "Reconcile the quarterly invoice"
        store.save_commitment({"title": title})
        store.edit_guidance(item_id=None, expected_revision=None, text="Confirm a trial after approval.",
                            scope="personal", horizon="medium", commitment_ids=[1])
        store.edit_guidance(item_id=None, expected_revision=None, text="Review transportation alternatives.",
                            scope="personal", horizon="long")

        class Reader:
            def respond(self, history, tools, instructions, *, max_tool_calls):
                self.input = deepcopy(history)
                self.tools = {tool.get("name", tool["type"]) for tool in tools}
                outputs = tool_outputs(history)
                if "list" not in outputs:
                    self.first_tools = self.tools
                    reads = [call("list", "read_commitments", offset=0)]
                    for name in current_input(history)["uploaded_files"]:
                        reads.append(call("source", "read_file", file_id=name, start_line=1, line_count=1))
                    return complete(*reads)
                if "change" not in outputs and "window" not in outputs["list"]:
                    return complete(stage("change", "", 0, title="Changed", source_excerpt="changed"))
                return complete(answer("Compared the evidence."))

        model = Reader()
        with TestClient(create_app(data_dir=self.data, model=model)) as client:
            choices = ("default", "goal:1:1", "planning", "none", "without_goals", "commitments", "plan_all")
            cases = [(choice, False) for choice in choices] + [("default", True), ("goal:1:1", True)]
            for selection, document in cases:
                with self.subTest(selection=selection, document=document):
                    allowed = selection in {"commitments", "plan_all"}
                    question = "What changed in this proposal?" if document else "What changed since yesterday?"
                    data = {"request": question, "personal_context": selection}
                    files = {"files": ("bid.txt", b"Demonstration optional.")} if document else None
                    path = self.completed(client, client.post("/tasks", data=data, files=files, follow_redirects=False))
                    receipts = tool_outputs(client.get(path + "/history").json()["steps"])
                    if document:
                        self.assertEqual(receipts["source"]["lines"][0]["text"], "Demonstration optional.")
                    self.assertEqual("read_commitments" in model.first_tools, allowed)
                    self.assertNotIn("stage_commitment", model.first_tools)
                    self.assertEqual(title in json.dumps(model.input), allowed)
                    self.assertEqual("items" in receipts["list"], allowed)
                    self.assertIn("error", receipts["change"])
                    if selection == "plan_all":
                        self.assertEqual([g["coverage"] for g in receipts["list"]["goals"]], ["open", "unlinked"])
                    else:
                        self.assertNotIn("goals", receipts["list"])
                    if selection in {"goal:1:1", "planning", "commitments", "plan_all"}:
                        self.assertNotIn("web_search", model.first_tools)
                        self.assertNotIn("web_search", model.tools)
            with store._connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM commitment_reviews").fetchone()[0], 0)
            self.completed(client, client.post("/commitments/morning-brief", follow_redirects=False))
            self.assertEqual(model.tools, {"read_commitments"})
            self.assertEqual(store.commitments_snapshot()["reviewed_cursor"], 1)
            self.assertEqual(len(store.commitments_snapshot()["items"]), 1)

    def test_intake_edit_duplicate_handoff_then_attention_after_restart(self):
        notes, update = "secure-ai-factory.txt", "storage-update.txt"
        with self.app() as client:
            task = self.submit(client, INTAKE_REQUEST, notes)
            items = self.items()
            self.assertEqual(set(items), {AGENDA, SLIDE})
            agenda, slide = items[AGENDA], items[SLIDE]
            self.assertEqual((agenda["owner"], slide["owner"], slide["status"]), ("Andrew", "Morgan", "waiting"))
            self.assert_source(client, agenda["id"], task, notes, 2)
            self.assert_source(client, slide["id"], task, notes, 3)
            changed = client.post(f"/commitments/{agenda['id']}", data={
                "expected_revision": agenda["revision"], "title": AGENDA, "owner": "Andrew",
                "status": "open", "due_date": "2026-12-11",
            }, follow_redirects=False)
            self.assertEqual(changed.status_code, 303, changed.text)
            edited = self.items()
            self.assertEqual(edited[AGENDA]["due_date"], "2026-12-11")
            self.assertNotEqual(self.submit(client, INTAKE_REQUEST, notes), task)
            self.assertEqual(self.items(), edited)

            self.completed(client, client.post("/commitments/review", follow_redirects=False))
            update_task = self.submit(client, UPDATE_REQUEST, update)
            after_update = self.items()
            self.assertEqual(set(after_update), {AGENDA, SLIDE, APPROVAL})
            self.assertEqual(after_update[AGENDA], edited[AGENDA])
            self.assertEqual(after_update[SLIDE]["status"], "done")
            self.assertEqual(after_update[SLIDE]["id"], slide["id"])
            self.assertEqual(after_update[APPROVAL]["owner"], "Andrew")
            self.assert_source(client, slide["id"], update_task, update, 2)
            self.assert_source(client, after_update[APPROVAL]["id"], update_task, update, 3)

        with self.app() as restarted:
            self.assertEqual(self.items(), after_update)
            review = self.completed(restarted, restarted.post("/commitments/review", follow_redirects=False))
            history = restarted.get(review + "/history").json()
            snapshot = tool_outputs(history["turns"][-1]["steps"])["list"]
            reviewed = {row["title"]: row for row in snapshot["items"]}
            self.assertEqual(reviewed[APPROVAL]["evidence_text"], APPROVAL_QUOTE)
            self.assertIn(DEPENDENCY, reviewed[APPROVAL]["source_context"])
            self.assertIn("December 9", reviewed[AGENDA]["source_context"])
            self.assertEqual(reviewed[AGENDA]["due_date"], "2026-12-11")
            self.assertEqual(reviewed[AGENDA]["user_field_revisions"]["due_date"], edited[AGENDA]["revision"])
            brief = restarted.get(review).text
            self.assertIn("Approve the sizing slide first", brief)
            self.assertIn(DEPENDENCY, brief)
            self.assertIn("2026-12-11", brief)
            approval_page = f"/commitments/{after_update[APPROVAL]['id']}"
            anchor = f"revision-{after_update[APPROVAL]['revision']}"
            self.assertIn(f'href="{approval_page}#{anchor}"', brief)
            detail = restarted.get(approval_page).text
            self.assertIn(f'id="{anchor}"', detail)
            self.assertIn(APPROVAL, detail)
            self.assert_source(restarted, after_update[APPROVAL]["id"], update_task, update, 3)
            self.assertEqual(self.items(), after_update)


if __name__ == "__main__":
    unittest.main()
