"""Request boundaries and explicit goal choices through the HTTP worker."""

import tempfile
import time
import unittest
from pathlib import Path
from threading import Event

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.web import create_app


PERSONAL = "What should I focus on?"
DOCUMENT = "What should I focus on in this report?"
AMBIGUOUS = "Use my saved outreach goal."
FILE = {"files": ("rates.txt", b"Shipping rate is 20.")}


def receipt(turn):
    return [item for step in turn["steps"] if step["type"] == "guidance_context" for item in step["items"]]


class Recorder:
    def __init__(self):
        self.inputs = []
        self.responses = iter(())

    def respond(self, history, tools, instructions, *, max_tool_calls):
        self.inputs.append(current_input(history))
        item = next(self.responses, answer("Finished."))
        return complete(item() if callable(item) else item)

    def ids(self):
        return [item["id"] for item in self.inputs[-1].get("guidance", {}).get("items", [])]


class GoalContinuityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)
        self.store.initialize()
        for name in ("Rowan", "Delmar"):
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=f"{name} outreach.", horizon="long")
        self.model = Recorder()

    def app(self):
        return TestClient(create_app(self.root, self.model))

    def ask_context(self):
        self.model.responses = iter([call("scope", "request_user_input", input_type="personal_context",
                                          question="Would a saved goal improve the comparison?")])

    def post(self, client, request, path="/tasks", files=None, **fields):
        response = client.post(path, data={"request": request, **fields}, files=files, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        return response.headers["location"]

    def turns(self, client, path, status="completed"):
        for _ in range(250):
            history = client.get(path + "/history").json()
            if history["status"] not in ("queued", "running"):
                self.assertEqual(history["status"], status, history)
                return history["turns"]
            time.sleep(.02)
        self.fail("Worker timed out")

    def test_correction_replaces_scope_and_discards_pending_edit(self):
        retire = "Retire my saved goal #1."
        edit = call("edit", "propose_guidance", scope="personal", item_id=1, expected_revision=1,
                    action="retire", excerpt=retire)
        with self.app() as client:
            for original, replacement, initial, final in (
                (PERSONAL, DOCUMENT, [1, 2], []),
                (DOCUMENT, PERSONAL, [], [1, 2]),
                (retire, DOCUMENT, [1], []),
            ):
                with self.subTest(original=original):
                    entered, release = Event(), Event()

                    def pause():
                        entered.set()
                        self.assertTrue(release.wait(8))
                        return answer("Stale answer.")

                    self.model.responses = iter([edit, pause] if original == retire else [pause])
                    choice = "planning" if original == PERSONAL else "goal:1:1" if original == retire else "default"
                    path = self.post(client, original, files=FILE, personal_context=choice)
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertEqual(self.model.ids(), initial)
                        turn, = client.get(path + "/history").json()["turns"]
                        if original == retire:
                            self.assertIn("unsaved_proposal", tool_outputs(turn["steps"])["edit"])
                        self.post(client, replacement, path + "/correct", turn_id=turn["id"],
                                  personal_context="planning" if replacement == PERSONAL else "default")
                    finally:
                        release.set()
                    old, new = self.turns(client, path)
                    self.assertEqual(old["status"], "superseded")
                    self.assertIsNone(old["response"])
                    self.assertEqual(self.model.inputs[-1]["uploaded_files"], ["rates.txt"])
                    self.assertEqual(self.model.ids(), final)
                    self.assertEqual([i["id"] for i in receipt(new)], final)
                    self.assertEqual(len(self.store.guidance_history(1)), 1)

    def test_interrupted_correction_restarts_with_corrected_scope(self):
        task = self.store.submit(PERSONAL, {}, personal_context="planning")
        self.store.claim()
        corrected = self.store.correct_turn(task, self.store.get_run(task)["turn_id"], DOCUMENT)
        self.store.claim()
        with self.app() as client:
            path = f"/tasks/{task}"
            response = client.post(path + "/continue", data={"turn_id": corrected}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.turns(client, path)
            self.assertEqual(self.model.inputs[-1]["request"], DOCUMENT)
            self.assertEqual(self.model.ids(), [])

    def test_top_priorities_in_chat_and_in_a_document(self):
        with self.app() as client:
            for request, expected in (("What are my top priorities today?", [1, 2]),
                                      ("What are my top priorities in the attached report?", []),
                                      ("What are my supplier priorities today?", []),
                                      ("Review my Delmar goals.", []),
                                      ("Do not compare this against my Rowan outreach goal.", []),
                                      ("Compare the report against goal #1 in the proposal.", [])):
                self.turns(client, self.post(client, request))
                self.assertEqual(self.model.ids(), [])
                if expected:
                    self.turns(client, self.post(client, request, personal_context="planning"))
                    self.assertEqual(self.model.ids(), expected)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM commitment_reviews").fetchone()[0], 0)

    def test_qualifier_cannot_silently_select_the_other_account(self):
        self.store.edit_guidance(item_id=2, expected_revision=1, text="", retire=True)
        with self.app() as client:
            self.ask_context()
            path = self.post(client, "Use my saved outreach goal for Delmar.")
            turn, = self.turns(client, path, "waiting")
            self.assertEqual(self.model.ids(), [])
            self.post(client, "", path + "/answer", turn_id=turn["id"], personal_context="goal:1:1")
            self.turns(client, path)
            self.assertEqual(self.model.ids(), [1])

    def test_numbered_read_with_no_changes(self):
        request = "Use goal #2 but do not edit it."
        self.model.responses = iter([call("attempt", "propose_guidance", scope="personal", item_id=2,
                                          expected_revision=1, action="save", excerpt=request)])
        with self.app() as client:
            turn, = self.turns(client, self.post(client, request, personal_context="goal:2:1"))
            self.assertEqual(self.model.ids(), [2])
            self.assertIn("unsaved_proposal", tool_outputs(turn["steps"])["attempt"])
            self.assertEqual(len(self.store.guidance_history(2)), 1)

    def test_numbers_never_replace_explicit_goal_selection(self):
        with self.app() as client:
            for reply, expected in (("2", []), ("#2", []), ("goal #2", []), ("Proceed without goals.", []), ("", [2])):
                with self.subTest(reply=reply):
                    self.ask_context()
                    path = self.post(client, AMBIGUOUS)
                    turn, = self.turns(client, path, "waiting")
                    self.post(client, reply, path + "/answer", turn_id=turn["id"],
                              personal_context="goal:2:1" if expected else "default")
                    self.turns(client, path)
                    self.assertEqual(self.model.ids(), expected)

    def test_quantity_and_model_generated_question_do_not_authorize_selection(self):
        with self.app() as client:
            self.ask_context()
            path = self.post(client, AMBIGUOUS)
            clarification, = self.turns(client, path, "waiting")
            # Even an exact model-generated copy cannot turn a quantity into a goal choice.
            for question, reply in (("How many boxes?", "2"), (clarification["response"], "#2")):
                self.model.responses = iter([call("ask", "request_user_input", question=question)])
                path = self.post(client, "Calculate total shipping costs.")
                turn, = self.turns(client, path, "waiting")
                self.post(client, reply, path + "/answer", turn_id=turn["id"])
                self.turns(client, path)
                self.assertEqual(self.model.ids(), [])

    def test_confirmed_goal_survives_a_file_reply_and_a_quantity_after_restart(self):
        with self.app() as client:
            self.ask_context()
            path = self.post(client, AMBIGUOUS)
            turn, = self.turns(client, path, "waiting")
            self.model.responses = iter([call("file", "request_user_input", question="Attach the rates."),
                                         call("quantity", "request_user_input", input_type="quantity", question="How many units?")])
            self.post(client, "", path + "/answer", turn_id=turn["id"], personal_context="goal:2:1")
            file_turn = self.turns(client, path, "waiting")[-1]
            self.assertEqual(self.model.ids(), [2])
        with self.app() as client:
            self.post(client, "", path + "/answer", turn_id=file_turn["id"], files=FILE)
            quantity = self.turns(client, path, "waiting")[-1]
            self.assertEqual(self.model.inputs[-1]["attached_files"], ["rates.txt"])
            self.assertEqual(self.model.ids(), [2])
            self.post(client, "", path + "/answer", turn_id=quantity["id"], quantity="1")
            self.turns(client, path)
            self.assertEqual(self.model.ids(), [2])

    def test_ordinary_answers_can_keep_switch_or_withdraw_goal_scope(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use metric units.")
        use = "Use goal #1 to estimate freight costs."
        with self.app() as client:
            for request, reply, choice, expected in (
                (use, "2", "default", [3]),
                (use, "2", "goal:1:1", [1, 3]),
                (use, "Use goal #2 instead.", "goal:2:1", [2, 3]),
                (use, "Proceed without goals.", "without_goals", [3]),
                (PERSONAL, "Please proceed without goals.", "without_goals", [3]),
                (use, "Just use the quotes.", "none", []),
            ):
                with self.subTest(request=request, reply=reply):
                    self.model.responses = iter([call("ask", "request_user_input", question="How many crates?")])
                    path = self.post(client, request, personal_context="planning" if request == PERSONAL else "goal:1:1")
                    turn, = self.turns(client, path, "waiting")
                    self.assertEqual(self.model.ids(), [1, 2, 3] if request == PERSONAL else [1, 3])
                    self.post(client, reply, path + "/answer", turn_id=turn["id"], personal_context=choice)
                    _, result = self.turns(client, path)
                    self.assertEqual(self.model.ids(), expected)
                    self.assertEqual([item["id"] for item in receipt(result)], expected)

    def test_withdrawal_with_quantity_survives_file_restart_and_publication_retry(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use metric units.")

        def change_preference():
            self.store.edit_guidance(item_id=3, expected_revision=1, text="Use kilograms.")
            return answer("Stale estimate.")

        self.model.responses = iter([call("ask", "request_user_input", question="How many crates?"),
                                     call("file", "request_user_input", question="Attach freight rates."),
                                     change_preference])
        reply = "37 crates. Ignore my saved goals."
        with self.app() as client:
            path = self.post(client, "Use goal #1 to estimate freight costs.", personal_context="goal:1:1")
            turn, = self.turns(client, path, "waiting")
            self.post(client, reply, path + "/answer", turn_id=turn["id"], personal_context="without_goals")
            waiting = self.turns(client, path, "waiting")[-1]
            self.assertEqual(self.model.inputs[-1]["request"], reply)
        with self.app() as client:
            self.post(client, "", path + "/answer", turn_id=waiting["id"], files=FILE)
            failed = self.turns(client, path, "failed")[-1]
            self.assertIsNone(failed["response"])
            result = client.post(path + "/continue", data={"turn_id": failed["id"]}, follow_redirects=False)
            self.assertEqual(result.status_code, 303)
            turns = self.turns(client, path)
            self.assertEqual(self.model.inputs[-1]["uploaded_files"], ["rates.txt"])
            expected = [[(1, 1), (3, 1)], [(3, 1)], [(3, 1)], [(3, 2)]]
            for req, turn, revisions in zip(self.model.inputs, turns, expected, strict=True):
                self.assertEqual(req["guidance"]["items"], receipt(turn))
                self.assertEqual([(i["id"], i["revision"]) for i in receipt(turn)], revisions)

    def test_file_after_restart_reconfirms_replaced_goal_but_keeps_link_only_edit(self):
        pending = []
        with self.app() as client:
            for request, goal in (("Use goal #1.", 1), ("Use my Rowan outreach goal.", 1), ("Use goal #2.", 2)):
                self.model.responses = iter([call("file", "request_user_input", question="Attach the rates.")])
                path = self.post(client, request, personal_context=f"goal:{goal}:1")
                turn, = self.turns(client, path, "waiting")
                self.assertEqual(self.model.ids(), [goal])
                pending.append((path, turn, goal))
        self.store.edit_guidance(item_id=1, expected_revision=1, text="Send filings to Cobalt.")
        linked = self.store.save_commitment({"title": "Send Delmar an estimate"})
        self.store.edit_guidance(item_id=2, expected_revision=1, text="Delmar outreach.",
                                 commitment_ids=[linked["id"]])
        with self.app() as client:
            for path, turn, goal in pending:
                with self.subTest(request=turn["request"]):
                    self.model.inputs.clear()
                    self.post(client, "", path + "/answer", turn_id=turn["id"], files=FILE)
                    if goal == 1:
                        _, paused = self.turns(client, path, "waiting")
                        self.assertFalse(self.model.inputs)
                        self.assertFalse(receipt(paused))
                        self.post(client, "", path + "/answer", turn_id=paused["id"], personal_context="goal:1:2")
                    self.turns(client, path)
                    item, = self.model.inputs[-1]["guidance"]["items"]
                    self.assertEqual((item["id"], item["revision"]), (goal, 2))
                    self.assertEqual(self.model.inputs[-1]["uploaded_files"], ["rates.txt"])
