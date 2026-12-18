"""Public research and private reasoning share a loop, never an external tool grant."""

from contextlib import nullcontext
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_private_replay import Capture
from tests.test_saved_methods import complete, current_input
from work_agent.guidance import FILE_ANSWER
from work_agent.storage import RevisionConflict, Store
from work_agent.web import create_app


class ContextBoundaries(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root)
        self.store.initialize()
        self.marker = uuid4().hex
        self.goal = self.add("Only enter the trial after clearance " + self.marker, "medium")
        self.catalog = Mock(tools=[{"type": "function", "name": "mcp_report"}], warnings=[])
        self.catalog.call.return_value = {"data": {"rate": 5}}
        self.enterContext(patch.dict(os.environ, WORK_AGENT_MCP_CONFIG="fixture"))
        sources = self.enterContext(patch("work_agent.web.ConnectedSources.from_file")).return_value
        sources.open.return_value = nullcontext(self.catalog)

    def add(self, text, horizon=None):
        return self.store.edit_guidance(item_id=None, expected_revision=None, scope="personal",
                                        text=text, horizon=horizon)

    def wait(self, client, path, status="completed"):
        for _ in range(250):
            task = client.get(path + "/history").json()
            if task["status"] not in ("queued", "running"):
                self.assertEqual(task["status"], status, task["error"])
                return task
            time.sleep(.02)
        self.fail("Worker did not complete")

    def permissions(self, sent, *, public):
        history, tools, _ = sent
        self.assertEqual(any(t["type"] == "web_search" for t in tools), public)
        self.assertEqual(any(t.get("name") == "mcp_report" for t in tools), public)
        if public:
            self.assertNotIn(self.marker, json.dumps(sent))
        return tool_outputs(history)

    def test_research_then_goal_with_mixed_calls_and_clean_continuation(self):
        self.add("Use the private house style " + self.marker)
        model = Capture(
            complete(call("read", "mcp_report")),
            complete(call("choice", "request_user_input", input_type="personal_context",
                          question="The public rate is five. Should I consider a goal?")),
            complete(call("leak", "mcp_report"), call("todos", "read_commitments", offset=0)),
            complete(answer("Plan for the rate of five, subject to clearance.")))
        with TestClient(create_app(self.root, model)) as client:
            path = client.post("/tasks", data={"request": "Check the current rate, then advise.",
                               "personal_context": "research"}, follow_redirects=False).headers["location"]
            first, = self.wait(client, path, "waiting")["turns"]
            client.post(path + "/answer", data={"turn_id": first["id"], "personal_context": "goal:1:1"})
            self.wait(client, path)
        first, second, third, fourth = model.sent
        self.permissions(first, public=True)
        self.assertEqual(self.permissions(second, public=True)["read"]["data"]["rate"], 5)
        self.permissions(third, public=False)
        self.assertIn("public rate is five", str(third))
        self.assertIn(self.marker, str(third))
        self.assertNotIn("function_call_output", str(third[0]))
        for result in self.permissions(fourth, public=False).values():
            self.assertIn("error", result)
        self.catalog.call.assert_called_once()

    def test_schedule_research_precedes_private_defaults_and_preserves_both_receipts(self):
        now = datetime(2026, 12, 9, 19, tzinfo=UTC)
        self.add("Use the short format " + self.marker)
        schedule = self.store.create_schedule("Report weekly rates.", 1, "09:00", now=now)
        task = self.store.enqueue_schedule_now(schedule, now=now)
        model = Capture(complete(call("external", "mcp_report"), call("guess", "read_commitments", offset=0)),
                        complete(answer("The published rate is five.")),
                        complete(call("private", "mcp_report")), complete(answer("Rate 5.")))
        with TestClient(create_app(self.root, model, clock=lambda: now)) as client:
            result = self.wait(client, "/tasks/" + task)
        first, second, third, fourth = model.sent
        self.permissions(first, public=True)
        self.assertIn("error", self.permissions(second, public=True)["guess"])
        self.permissions(third, public=False)
        self.assertIn("published rate is five", str(third))
        self.assertIn(self.marker, str(third))
        self.assertIn("error", self.permissions(fourth, public=False)["private"])
        self.catalog.call.assert_called_once()
        releases = [s for s in result["steps"] if s["type"] == "guidance_context"]
        self.assertEqual([s["release"] for s in releases], ["work", "full"])
        self.assertEqual([len(s["items"]) for s in releases], [0, 1])

    def test_document_number_and_typed_file_receipt_never_grant_access(self):
        model = Capture(complete(call("ask", "request_user_input", question="Which rate?")),
                        complete(answer("Review section 1.")))
        with TestClient(create_app(self.root, model)) as client:
            path = client.post("/tasks", data={"request": "Check the assumptions in my goal #1 on page two."},
                               files={"files": ("proposal.txt", b"Goal #1: supplier discount")},
                               follow_redirects=False).headers["location"]
            turn, = self.wait(client, path, "waiting")["turns"]
            for extra in ({"personal_context": "inherit"}, {"quantity": "9"},
                          {"personal_context": "goal:1:89"}):
                response = client.post(path + "/answer", data={"turn_id": turn["id"],
                                       "request": FILE_ANSWER, **extra})
                self.assertEqual(response.status_code, 409)
            client.post(path + "/answer", data={"turn_id": turn["id"], "request": FILE_ANSWER})
            self.wait(client, path)
        self.assertEqual(len(model.sent), 2)
        for sent in model.sent:
            self.permissions(sent, public=True)
            self.assertNotIn("read_commitments", [t.get("name") for t in sent[1]])
            self.assertFalse(current_input(sent[0]).get("guidance", {}).get("items"))

    def test_empty_scope_and_complete_sets_remain_dependencies(self):
        for choice, horizon, conflict in (("default", None, True), ("planning", "long", True),
                                          ("goal:1:1", "short", False), ("none", None, False)):
            with self.subTest(choice=choice):
                task = self.store.submit("Choose a next step.", {}, personal_context=choice)
                self.store.claim()
                run = self.store.get_run(task)
                frame = run["guidance"]
                self.store.record_step(task, {"type": "guidance_context", "release": "full",
                                      "choice": choice, "items": frame["items"]}, turn_id=run["turn_id"])
                self.add("New instruction " + uuid4().hex, horizon)
                if conflict:
                    # Even a refreshed snapshot must not replace what was released.
                    with self.assertRaises(RevisionConflict):
                        self.store.complete(task, "Late", guidance_snapshot=self.store.get_run(task)["guidance"])
                    self.store.stop_turn(task, run["turn_id"])
                else:
                    self.store.complete(task, "Published", guidance_snapshot=frame)

    def test_retry_preserves_the_type_of_input_that_started_the_attempt(self):
        for kind in ("file", "quantity", "personal_context"):
            with self.subTest(kind=kind):
                task = self.store.submit("Look at prices.", {})
                self.store.claim()
                turn = self.store.get_run(task)["turn_id"]
                self.store.wait_for_input(task, "More evidence?", turn_id=turn,
                                          input_type="text" if kind == "file" else kind)
                if kind == "file":
                    reply = self.store.answer(task, turn, "", {"q.txt": b"12"}, file_only=True)
                elif kind == "quantity":
                    reply = self.store.answer(task, turn, "", quantity="12")
                else:
                    reply = self.store.answer(task, turn, "", personal_context="default")
                self.store.claim()
                self.store.initialize()
                retry = self.store.continue_turn(task, reply)
                self.store.claim()
                frame = self.store.get_run(task)["guidance"]
                self.assertFalse(frame["can_stage"])
                if kind == "personal_context":
                    self.assertFalse(frame["can_request"])
                self.store.stop_turn(task, retry)

    def test_independent_proposal_survives_successful_automatic_delivery_only(self):
        task = self.store.submit("Prepare two reports. Remember to use tons.", {})
        self.store.claim()
        turn = self.store.get_run(task)["turn_id"]
        self.store.expect_files(task, ["one.md", "two.md"], turn_id=turn)
        self.store.stage(task, "one.md", "First report.")
        self.store.stage_guidance(task, turn, scope="personal", item_id=None, expected_revision=None,
                                  action="save", excerpt="Use tons.")
        self.store.complete(task, "The second report is outstanding.")
        self.assertEqual(self.store.get_task(task)["guidance_proposals"], [])
        self.store.claim()
        self.store.stage(task, "two.md", "Second report.")
        self.store.complete(task, "Both reports are ready.")
        proposal, = self.store.get_task(task)["guidance_proposals"]
        self.assertEqual(proposal["turn_id"], turn)
        self.store.follow_up(task, "Start a fresh calculation.")
        self.assertEqual(self.store.get_task(task)["guidance_proposals"], [])

    def test_default_preferences_retain_safe_local_discovery_without_shared_writes(self):
        source = self.store.submit("Harbor tariff.", {})
        self.store.claim()
        self.store.stage(source, "tariffs.md", "Harbor tariff list.")
        self.store.complete(source, "Complete.")
        self.add("Use compact tables.")
        model = Capture(complete(call("local", "search_saved_work", query="tariff")),
                        complete(answer("Found the tariff list.")))
        with TestClient(create_app(self.root, model)) as client:
            path = client.post("/tasks", data={"request": "Find the tariff list."},
                               follow_redirects=False).headers["location"]
            self.wait(client, path)
        self.permissions(model.sent[0], public=False)
        self.assertIn("tariffs.md", str(model.sent[1]))
        tools = {t.get("name") for t in model.sent[0][1]}
        self.assertIn("read_project_note", tools)
        self.assertNotIn("stage_project_note", tools)
        self.assertNotIn("stage_recovery_method", tools)
