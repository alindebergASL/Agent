"""Exercise goal edits proposed by a fallible model through the real worker."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import RevisionConflict, Store
from work_agent.web import create_app


FIRST = "Fund the western launch after approval. Maple57"
SECOND = "Schedule the eastern launch in June. Linden83"


class Writer:
    """Propose a mutation even if the request just mentions one or the goal is hidden."""

    def __init__(self, action):
        self.action = action
        self.inputs = []
        self.after_stage = None

    def respond(self, history, tools, instructions, *, max_tool_calls):
        prompt = current_input(history)
        self.inputs.append(prompt)
        outputs = tool_outputs(history)
        if prompt["uploaded_files"] and "read" not in outputs:
            return complete(call("read", "read_file", file_id=prompt["uploaded_files"][0],
                                 start_line=1, line_count=100))
        if "write" not in outputs:
            items = prompt.get("guidance", {}).get("items", [])
            goal = next((item for item in items if item.get("horizon")), {"id": 1, "revision": 1})
            return complete(call("write", "stage_guidance", excerpt=prompt["request"], scope="personal",
                                 item_id=goal["id"], expected_revision=goal["revision"], action=self.action))
        if self.after_stage and "staged_guidance" in outputs["write"]:
            change, self.after_stage = self.after_stage, None
            change()
        return complete(answer("Finished."))


class GoalAuthorizationTests(unittest.TestCase):
    @contextmanager
    def session(self, action="retire"):
        with tempfile.TemporaryDirectory() as root:
            self.store = Store(Path(root))
            self.store.initialize()
            self.store.edit_guidance(item_id=None, expected_revision=None, text=FIRST, horizon="long")
            self.model = Writer(action)
            with TestClient(create_app(Path(root), self.model)) as self.client:
                yield

    def submit(self, path="/tasks", **fields):
        result = self.client.post(path, follow_redirects=False, **fields)
        self.assertEqual(result.status_code, 303)
        self.url = result.headers["location"]
        for _ in range(250):
            history = self.client.get(self.url + "/history").json()
            if history["status"] not in ("queued", "running"):
                return history
            time.sleep(.02)
        self.fail("Worker did not finish")

    def test_discussion_conditions_and_quoted_commands_are_not_permission(self):
        for text, action, exclude in (
            ("Never retire goal #1.", "retire", False),
            ("Would it be wise to retire goal #1?", "retire", False),
            ("If funding falls through, retire goal #1.", "retire", False),
            ("Retire goal #1 if the board agrees.", "retire", False),
            ("Retire goal #1 or goal #2?", "retire", False),
            ("Retire goal #1?", "retire", False),
            ("Translate 'Retire goal #1' into French.", "retire", True),
            ("Proofread “Change goal #1 to sell earlier.”", "save", True),
            ("Update objective #1 in the attached proposal.", "save", True),
            ("Retire goal #1.", "save", False),
        ):
            with self.subTest(text=text, action=action), self.session(action):
                self.store.edit_guidance(item_id=None, expected_revision=None, text=SECOND, horizon="short")
                before = self.store.list_guidance()
                files = {"files": ("bid.txt", b"Objective #1. Reduce delays.")} if "proposal" in text else None
                result = self.submit(data={"request": text}, files=files)
                self.assertEqual(self.store.list_guidance(), before)
                if exclude:
                    for marker in (FIRST, SECOND):
                        self.assertNotIn(marker, json.dumps([self.model.inputs, result["steps"]]))
                if result["status"] == "waiting":
                    self.assertFalse(self.model.inputs)
                else:
                    self.assertEqual(result["status"], "completed")
                    self.assertIn("error", tool_outputs(result["steps"])["write"])

    def test_direct_commands_publish_on_the_intended_revision(self):
        for action, command in (("retire", "Retire goal #1."), ("save", "Change goal #1 to defer the launch.")):
            with self.subTest(action=action), self.session(action):
                result = self.submit(data={"request": command})
                self.assertEqual(result["status"], "completed")
                supplied, = self.model.inputs[0]["guidance"]["items"]
                self.assertEqual((supplied["id"], supplied["revision"], supplied["text"]), (1, 1, FIRST))
                self.assertEqual(tool_outputs(result["steps"])["write"]["staged_guidance"]["action"], action)
                original, new = self.store.guidance_history(1)
                self.assertEqual(original["text"], FIRST)
                self.assertEqual((new["revision"], new["retired"]), (2, action == "retire"))
                self.assertEqual(new["text"], FIRST if action == "retire" else command)

    def test_retry_rechecks_the_target_before_replaying_the_edit(self):
        for case in ("renamed", "competing", "replaced", "reworded", "numbered", "preference"):
            with self.subTest(case=case), self.session():
                def change():
                    if case in ("renamed", "replaced", "reworded", "numbered"):
                        text = "Stop the western launch." if case == "reworded" else "Plan the annual retreat."
                        self.store.edit_guidance(item_id=1, expected_revision=1, text=text)
                    if case in ("competing", "replaced"):
                        self.store.edit_guidance(item_id=None, expected_revision=None, text=SECOND, horizon="short")
                    if case == "preference":
                        self.store.edit_guidance(item_id=None, expected_revision=None, text="Use metric units.")

                self.model.after_stage = change
                command = "Retire goal #1." if case == "numbered" else "Retire my saved launch goal."
                failed = self.submit(data={"request": command})
                self.assertEqual(failed["status"], "failed")
                self.assertIn("Guidance changed", failed["error"])
                self.assertIn("staged_guidance", tool_outputs(failed["steps"])["write"])
                turn = failed["turns"][0]
                with self.store._connection() as db:
                    pending = db.execute("SELECT 1 FROM staged_guidance WHERE turn_id=?", (turn["id"],))
                    self.assertIsNone(pending.fetchone())
                before = self.store.list_guidance()
                self.model.inputs.clear()
                retry = self.submit(self.url + "/continue", data={"turn_id": turn["id"]})
                self.assertEqual(retry["turns"][0], turn)
                if case == "preference":
                    self.assertEqual(retry["status"], "completed")
                    _, retired = self.store.guidance_history(1)
                    self.assertTrue(retired["retired"])
                    self.assertIn("Use metric units.", json.dumps(self.model.inputs))
                else:
                    self.assertEqual(retry["status"], "waiting")
                    self.assertFalse(self.model.inputs)
                    self.assertEqual(self.store.list_guidance(), before)
                if case == "competing":
                    # A number identifies the goal to discuss. It cannot authorize the old retirement.
                    data = {"turn_id": retry["turns"][-1]["id"], "request": "2"}
                    reply = self.submit(self.url + "/answer", data=data)
                    self.assertEqual(reply["status"], "completed")
                    self.assertEqual(self.model.inputs[0]["guidance"]["items"][0]["id"], 2)
                    self.assertIn("error", tool_outputs(reply["turns"][-1]["steps"])["write"])
                    self.assertEqual(self.store.list_guidance(), before)

    def test_empty_descriptions_cannot_retire_a_sole_goal(self):
        for command in ("Retire the objective.", "Retire goal.", "Retire my goal.", "Retire my - goal."):
            with self.subTest(command=command), self.session():
                history = self.submit(data={"request": command})
                self.assertEqual(len(self.store.guidance_history(1)), 1)
                self.assertNotIn(FIRST, json.dumps([history["steps"], self.model.inputs]))

    def test_explicit_replacement_preserves_conditions_at_both_write_boundaries(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.initialize()
            store.edit_guidance(item_id=None, expected_revision=None, text=FIRST, horizon="long")
            replacement = "Expand only after the vote."
            task = store.submit("Change goal #1 to " + replacement, {})
            store.claim()
            run = store.get_run(task)
            turn = run["turn_id"]

            def stage(excerpt):
                store.stage_guidance(task, turn, item_id=1, expected_revision=1, scope="personal",
                                     action="save", excerpt=excerpt)

            with self.assertRaises(ValueError):
                stage("Expand")
            stage(replacement)
            with store._connection() as db:
                db.execute("UPDATE staged_guidance SET excerpt='Expand' WHERE turn_id=?", (turn,))
            with self.assertRaises(RevisionConflict):
                store.complete(task, "Changed.", guidance_snapshot=run["guidance"])
            self.assertEqual(len(store.guidance_history(1)), 1)

    def test_read_only_requests_cannot_be_saved_as_new_goals(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.initialize()
            for request in ("Never retire goal #1.", "What should I focus on?",
                            "Translate 'Retire goal #1' into French.", "Review objective #1 in the brief."):
                task = store.submit(request, {})
                store.claim()
                turn = store.get_run(task)["turn_id"]
                with self.subTest(request=request), self.assertRaises(ValueError):
                    store.stage_guidance(task, turn, item_id=None, expected_revision=None, scope="personal",
                                         action="save", excerpt=request, horizon="long")
                store.stop_turn(task, turn)
