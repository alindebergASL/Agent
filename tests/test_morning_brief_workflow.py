"""Two projects, a handoff and a decision between two on-demand morning briefs."""

from pathlib import Path
import tempfile
import time
import unittest
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests import test_commitment_workflow as intake
from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.web import create_app


PILOT = "Send the campus pilot access roster"
PILOT_PLAN = "Circulate the campus pilot access plan"
ROSTER = "campus-pilot.txt"
BRIEF = "/commitments/morning-brief"


class MorningBriefModel(intake.CommitmentModel):
    """Exercise real reads and publication; priorities and prose are scripted."""

    def respond(self, history, tools, instructions, *, max_tool_calls):
        request = current_input(history)
        files = request["uploaded_files"]
        if files and files != [ROSTER]:
            return super().respond(history, tools, instructions, max_tool_calls=max_tool_calls)

        outputs = tool_outputs(history)
        for receipt in outputs.values():
            if "error" in receipt:
                raise AssertionError(receipt)
        if files:
            if "source" not in outputs:
                return complete(call("source", "read_file", file_id=ROSTER, start_line=1, line_count=3),
                                call("list", "read_commitments", offset=0))
            if "roster" not in outputs:
                _, roster_line, plan_line = outputs["source"]["lines"]
                assert "Riley" in roster_line["text"] and "after Riley" in plan_line["text"]
                return complete(
                    intake.stage("roster", ROSTER, roster_line["number"], title=PILOT, owner="Riley", status="waiting"),
                    intake.stage("plan", ROSTER, plan_line["number"], title=PILOT_PLAN, owner="Andrew", status="open"),
                )
            return complete(answer("Recorded Riley’s roster."))

        assert [tool["name"] for tool in tools] == ["read_commitments"]
        if "list" not in outputs:
            return complete(call("list", "read_commitments", offset=0))
        snapshot = outputs["list"]
        items = {row["title"]: row for row in snapshot["items"]}
        agenda, pilot, plan = items[intake.AGENDA], items[PILOT], items[PILOT_PLAN]
        approval = items[intake.APPROVAL]
        if approval["status"] == "done":
            priority = f"[Finalize the agenda]({agenda['item_url']}). [Approval is complete]({approval['item_url']})."
        else:
            priority = f"[Approve the slide]({approval['item_url']}). {approval['source_context']}"
        changes = []
        for row in snapshot["changes"]:
            previous = row["previous"]
            if previous is None:
                continue
            if previous["due_date"] != row["due_date"]:
                changes.append(f"The [{row['title']}]({row['item_url']}) deadline moved "
                               f"from {previous['due_date']} to {row['due_date']}.")
            if previous["status"] != row["status"]:
                changes.append(f"{row['owner']}’s [{row['title']}]({row['item_url']}) "
                               f"went from {previous['status']} to {row['status']}.")
        change_note = " ".join(changes) or "No changes since your last brief."
        return complete(answer(
            f"{priority} The [agenda deadline]({agenda['item_url']}) is {agenda['due_date']}. "
            f"The [pilot access plan]({plan['item_url']}) is waiting on {pilot['owner']} "
            f"for the [campus pilot roster]({pilot['item_url']}). {change_note}"
        ))


class MorningBriefWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.data)

    def app(self):
        return TestClient(create_app(data_dir=self.data, model=MorningBriefModel()))

    def run_task(self, client, endpoint, **kwargs):
        created = client.post(endpoint, follow_redirects=False, **kwargs)
        self.assertEqual(created.status_code, 303, created.text)
        path = urlsplit(created.headers["location"]).path
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            history = client.get(path + "/history").json()
            if history["status"] not in {"queued", "running"}:
                self.assertEqual(history["status"], "completed", history)
                return path, tool_outputs(history["turns"][-1]["steps"])
            time.sleep(.03)
        self.fail(f"Timed out at {path}")

    def upload(self, client, request, filename):
        return self.run_task(client, "/tasks", data={"request": request}, files=[
            ("files", (filename, (intake.EXAMPLE / filename).read_bytes(), "text/plain")),
        ])[0]

    def histories(self):
        return {row["title"]: self.store.commitment_history(row["id"])
                for row in self.store.commitments_snapshot()["items"]}

    def assert_pilot_blocked(self, items):
        self.assertEqual((items[PILOT]["owner"], items[PILOT]["status"]), ("Riley", "waiting"))
        self.assertEqual((items[PILOT_PLAN]["owner"], items[PILOT_PLAN]["status"]), ("Andrew", "open"))
        self.assertIn("after Riley sends the roster", items[PILOT_PLAN]["source_context"])

    def assert_link(self, client, brief, row, task, filename, line):
        detail, anchor = row["item_url"].split("#")
        self.assertIn(f'href="{row["item_url"]}"', brief)
        page = client.get(detail)
        self.assertEqual(page.status_code, 200)
        revision = page.text.split(f'id="{anchor}"', 1)[1].split("</article>", 1)[0]
        source = f"{task}/uploads/{filename}#L{line}"
        self.assertIn(source, revision)
        upload = client.get(source)
        self.assertEqual(upload.status_code, 200)
        source_row = upload.text.split(f'id="L{line}"', 1)[1].split("</li>", 1)[0]
        self.assertIn((intake.EXAMPLE / filename).read_text().splitlines()[line - 1], source_row)

    def test_cross_project_brief_after_handoff_then_approval_and_restart(self):
        notes, handoff = "secure-ai-factory.txt", "storage-update.txt"
        with self.app() as client:
            original = self.upload(client, intake.INTAKE_REQUEST, notes)
            agenda = self.histories()[intake.AGENDA][-1]
            edit = {field: agenda[field] for field in ("title", "owner", "status")}
            edited = client.post(f"/commitments/{agenda['id']}", data={
                **edit, "due_date": "2026-12-11", "expected_revision": agenda["revision"],
            }, follow_redirects=False)
            self.assertEqual(edited.status_code, 303)
            campus = self.upload(client, intake.INTAKE_REQUEST, ROSTER)
            delivery = self.upload(client, intake.UPDATE_REQUEST, handoff)
            before = self.histories()
            listing = client.get("/commitments").text
            self.assertIn(BRIEF, listing)
            self.assertIn("What changed since yesterday?", listing)
            home = client.get("/").text
            self.assertIn(f'action="http://testserver{BRIEF}"', home)
            self.assertIn(intake.DEPENDENCY, home)
            self.assertIn(f"{delivery}/uploads/{handoff}#L3", home)
            self.assertIn("2026-12-11", home)
            self.assertIn(PILOT, home)
            first, outputs = self.run_task(client, BRIEF)
            saved = client.get("/").text
            self.assertIn("Today’s saved brief", saved)
            self.assertIn("Approve the slide</a>", saved)
            snapshot = outputs["list"]
            self.assertIsNone(snapshot["window"]["previous_brief_task_id"])
            changes = snapshot["changes"]
            self.assertEqual([(r["previous"]["due_date"], r["due_date"]) for r in changes
                              if r["title"] == intake.AGENDA and r["previous"]], [("2026-12-09", "2026-12-11")])
            self.assertEqual([(r["previous"]["status"], r["status"]) for r in changes
                              if r["title"] == intake.SLIDE and r["previous"]], [("waiting", "done")])
            items = {r["title"]: r for r in snapshot["items"]}
            approval = items[intake.APPROVAL]
            self.assertIn(intake.DEPENDENCY, approval["source_context"])
            self.assertEqual(approval["status"], "open")
            self.assertEqual(items[intake.AGENDA]["user_field_revisions"]["due_date"], 2)
            self.assert_pilot_blocked(items)
            brief = client.get(first).text
            self.assertIn("from 2026-12-09 to 2026-12-11", brief)
            self.assertIn("Morgan’s", brief)
            self.assertIn("went from waiting to done", brief)
            self.assert_link(client, brief, items[intake.SLIDE], delivery, handoff, 2)
            self.assert_link(client, brief, approval, delivery, handoff, 3)
            self.assert_link(client, brief, items[intake.AGENDA], original, notes, 2)
            self.assert_link(client, brief, items[PILOT], campus, ROSTER, 2)
            self.assert_link(client, brief, items[PILOT_PLAN], campus, ROSTER, 3)
            self.assertEqual(self.histories(), before)

            marked = client.post(f"/commitments/{approval['id']}/complete",
                                 data={"expected_revision": approval["revision"]}, follow_redirects=False)
            self.assertEqual(marked.status_code, 303)
            updated = client.get("/").text
            self.assertNotIn("Today’s saved brief", updated)
            self.assertIn(f'{first}">Last morning brief</a>', updated)
            after_decision = self.histories()
            self.assertEqual(after_decision[intake.APPROVAL][-1]["author"], "user")

        with self.app() as restarted:
            self.assertIn(f'{first}">Last morning brief</a>', restarted.get("/commitments").text)
            self.assertEqual(restarted.get(first).status_code, 200)
            second, outputs = self.run_task(restarted, "/tasks", data={"request": "What changed since yesterday?"})
            snapshot = outputs["list"]
            self.assertEqual(snapshot["window"]["previous_brief_task_id"], first.rsplit("/", 1)[1])
            changed, = snapshot["changes"]
            self.assertEqual((changed["id"], changed["revision"], changed["previous"]["status"], changed["status"]),
                             (approval["id"], 2, "open", "done"))
            self.assertIn(intake.DEPENDENCY, changed["source_context"])
            self.assertFalse(any(r["id"] == approval["id"] and r["status"] == "open" for r in snapshot["items"]))
            items = {r["title"]: r for r in snapshot["items"]}
            self.assertEqual((items[intake.AGENDA]["status"], items[intake.AGENDA]["due_date"]),
                             ("open", "2026-12-11"))
            self.assert_pilot_blocked(items)
            brief = restarted.get(second).text
            self.assertIn("Finalize the agenda", brief)
            self.assertNotIn("Approve the slide</a>", brief)
            self.assert_link(restarted, brief, changed, delivery, handoff, 3)
            self.assert_link(restarted, brief, items[intake.AGENDA], original, notes, 2)
            self.assert_link(restarted, brief, items[PILOT], campus, ROSTER, 2)
            self.assert_link(restarted, brief, items[PILOT_PLAN], campus, ROSTER, 3)
            self.assertEqual(self.histories(), after_decision)
            self.assertIn(f'{second}">Last morning brief</a>', restarted.get("/commitments").text)

            third, repeated = self.run_task(restarted, BRIEF)
            unchanged_brief = restarted.get(third).text
            self.assertIn("No changes since your last brief.", unchanged_brief)
            self.assertIn("Finalize the agenda", unchanged_brief)
            self.assertNotIn("went from open to done", unchanged_brief)
            self.assertEqual(self.histories(), after_decision)
            self.assertEqual(repeated["list"]["changes"], [])
            self.assertEqual(repeated["list"]["window"]["previous_brief_task_id"], second.rsplit("/", 1)[1])


if __name__ == "__main__":
    unittest.main()
