"""Context can change between claiming a task and preparing the first model input."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.web import create_app


class ReleaseTimingTests(TestCase):
    def test_first_preference_added_after_claim_stays_private_on_a_narrower_reply(self):
        preference = "Show the internal budget calculation."
        claim = Store.claim

        def claim_then_add_preference(store):
            task = claim(store)
            if task and not store.list_guidance():
                store.edit_guidance(item_id=None, expected_revision=None, scope="personal", text=preference)
            return task

        class Reader:
            def __init__(self, waiting):
                self.waiting = waiting
                self.inputs = []

            def respond(self, history, tools, instructions, *, max_tool_calls):
                self.inputs.append(deepcopy(history))
                if len(self.inputs) == 1:
                    text = preference + " How many copies?"
                    if self.waiting:
                        return complete(call("ask", "request_user_input", question=text))
                    return complete(answer(text))
                return complete(answer("Prepared two copies."))

        with patch.object(Store, "claim", claim_then_add_preference):
            for waiting in (False, True):
                model = Reader(waiting)
                root = Path(self.enterContext(TemporaryDirectory()))
                with self.subTest(waiting=waiting), TestClient(create_app(root, model)) as client:
                    created = client.post("/tasks", data={"request": "Prepare a quote."}, follow_redirects=False)
                    path = created.headers["location"]
                    first, = self.finished(client, path, "waiting" if waiting else "completed")
                    self.assertEqual(current_input(model.inputs[0])["guidance"]["items"][0]["text"], preference)
                    response = client.post(path + ("/answer" if waiting else "/follow-up"),
                                           data={"request": "Two copies.", "personal_context": "none",
                                                 "turn_id": first["id"]}, follow_redirects=False)
                    self.assertEqual(response.status_code, 303, response.text)
                    original, _ = self.finished(client, path, "completed")
                    self.assertIn(preference, original["response"])
                    self.assertEqual(len(model.inputs), 2)
                    self.assertNotIn(preference, str(model.inputs[-1]))
                    self.assertIn("Prepare a quote.", str(model.inputs[-1]))
                    self.assertIn("Two copies.", str(model.inputs[-1]))

    def test_new_goal_during_planning_is_withheld_until_deliberate_retry(self):
        class Reader:
            def __init__(self, store):
                self.store = store
                self.inputs = []

            def respond(self, history, tools, instructions, *, max_tool_calls):
                self.inputs.append(current_input(history))
                if len(self.inputs) == 1:
                    self.store.edit_guidance(item_id=None, expected_revision=None, scope="personal",
                                             horizon="long", text="Start the trial.", commitment_ids=[1])
                if "list" not in tool_outputs(history):
                    return complete(call("list", "read_commitments", offset=0))
                return complete(answer("Covered every page."))

        for formal in (False, True):
            root = Path(self.enterContext(TemporaryDirectory()))
            store = Store(root)
            store.initialize()
            store.save_commitment({"title": "Confirm the launch window."})
            model = Reader(store)
            with self.subTest(formal=formal), TestClient(create_app(root, model)) as client:
                endpoint = "/commitments/morning-brief" if formal else "/tasks"
                data = {} if formal else {"personal_context": "plan_all", "request": "What should go first?"}
                path = client.post(endpoint, data=data, follow_redirects=False).headers["location"]
                first, = self.finished(client, path, "failed")
                self.assertEqual(len(model.inputs), 1)
                self.assertFalse(any(step["type"] == "commitment_context" for step in first["steps"]))
                self.assertEqual(store.commitments_snapshot()["reviewed_cursor"], 0)
                retried = client.post(path + "/continue", data={"turn_id": first["id"]}, follow_redirects=False)
                self.assertEqual(retried.status_code, 303, retried.text)
                failed, final = self.finished(client, path, "completed")
                self.assertEqual(failed, first)
                goal, = tool_outputs(final["steps"])["list"]["goals"]
                self.assertEqual(goal["coverage"], "open")
                self.assertEqual(store.commitments_snapshot()["reviewed_cursor"], 1 if formal else 0)

    def finished(self, client, path, expected):
        for _ in range(250):
            history = client.get(path + "/history").json()
            if history["status"] not in ("queued", "running"):
                self.assertEqual(history["status"], expected, history)
                return history["turns"]
            time.sleep(.02)
        self.fail("Worker did not finish the turn")
