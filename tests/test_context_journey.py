"""A mixed document task across an optional read, quantity, withdrawal and second file."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_goal_continuity import receipt
from tests.test_saved_methods import complete, current_input
from work_agent.storage import Store
from work_agent.web import create_app


REQUEST = "Check the lamp quote for Studio C against my priorities. Show the unit price."
GOAL = "Prioritize a repairable light fixture for the gallery."
DEFAULT = "Show currency codes alongside amounts."
UNRELATED = "Book the printmaking workshop."
FOLLOW_UP = "Use only the documents now. Include the freight charge."


class QuoteReviewer:
    def __init__(self):
        self.inputs = []

    def respond(self, history, tools, instructions, *, max_tool_calls):
        self.inputs.append(json.dumps([history, tools, instructions]))
        current = current_input(history)
        if current["request"] == REQUEST:
            return complete(call("scope", "request_user_input", input_type="personal_context",
                                 question="Use a saved priority to assess the lamps?"))
        if current["request"] == FOLLOW_UP:
            return complete(call("file", "request_user_input", input_type="text",
                                 question="Can you attach the freight sheet?"))
        goal = next((r["text"] for r in current["guidance"]["items"] if r.get("horizon")), None)
        users = [m["content"] for m in history if m.get("role") == "user"]
        if goal and not any("Quantity:" in text for text in users):
            return complete(call("units", "request_user_input", input_type="quantity",
                                 question=f"{goal} How many lamps?"))

        outputs = tool_outputs(history)
        if not outputs:
            return complete(*(call(name, "read_file", file_id=name, start_line=1, line_count=2)
                              for name in current["uploaded_files"]))
        quote, support = outputs["lamps.txt"]["lines"]
        price = int(quote["text"].split()[-1])
        if goal:
            return complete(answer(f"{goal} {support['text']} fits this priority. Unit price USD {price}."))
        if "freight.txt" not in outputs:
            return complete(answer(f"Unit price USD {price}."))
        quantity, = (int(text.removeprefix("Quantity: ")) for text in users if text.startswith("Quantity: "))
        freight = int(outputs["freight.txt"]["lines"][0]["text"].split()[-1])
        return complete(answer(f"Delivered cost USD {price * quantity + freight}."))


class ContextJourneyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root)
        self.store.initialize()
        for text, horizon in ((GOAL, "long"), (UNRELATED, "short"), (DEFAULT, None)):
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None,
                                     text=text, horizon=horizon)
        self.model = QuoteReviewer()
        self.client = self.enterContext(TestClient(create_app(root, self.model)))
        self.path = "/tasks"
        self.counts = []

    def send(self, action, status, expected, files=None, **data):
        start = len(self.model.inputs)
        response = self.client.post(self.path + action, data=data, files=files, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.path = response.headers["location"]
        for _ in range(250):
            turns = self.client.get(self.path + "/history").json()["turns"]
            if turns[-1]["status"] not in ("queued", "running"):
                break
            time.sleep(.02)
        latest = turns[-1]
        self.assertEqual(latest["status"], status, latest.get("error"))
        self.assertEqual([r["text"] for r in receipt(latest)], expected)
        inputs = self.model.inputs[start:]
        self.counts.append(len(inputs))
        for supplied in inputs:
            for item in (GOAL, UNRELATED, DEFAULT):
                self.assertEqual(item in supplied, item in expected)
            self.assertIn(REQUEST, supplied)
            self.assertIn("lamps.txt", supplied)
            if len(turns) >= 3:
                self.assertIn("Quantity: 12", supplied)
            if len(turns) >= 4:
                self.assertIn(FOLLOW_UP, supplied)
        return latest

    def begin(self):
        quote = b"Lamp unit price USD 35\nAvailability of spare parts"
        return self.send("", "waiting", [DEFAULT], files={"files": ("lamps.txt", quote)}, request=REQUEST)

    def test_five_turns_keep_cost_facts_and_drop_both_private_echoes(self):
        first = self.begin()
        second = self.send("/answer", "waiting", [GOAL, DEFAULT], turn_id=first["id"], personal_context="goal:1:1")
        third = self.send("/answer", "completed", [GOAL, DEFAULT], turn_id=second["id"],
                          quantity="12", personal_context="inherit")
        self.assertIn("Availability of spare parts fits this priority", third["response"])
        fourth = self.send("/follow-up", "waiting", [], turn_id=third["id"], request=FOLLOW_UP,
                           personal_context="none")
        last = self.send("/answer", "completed", [], turn_id=fourth["id"],
                         files={"files": ("freight.txt", b"Freight per order USD 16")})
        self.assertEqual(self.counts, [1, 1, 2, 1, 2])
        self.assertEqual(last["response"], "Delivered cost USD 436.")
        self.assertEqual(set(tool_outputs(last["steps"])), {"lamps.txt", "freight.txt"})
        turns = self.client.get(self.path + "/history").json()["turns"]
        for prior in turns[1:3]:
            self.assertIn(GOAL, prior["response"])

    def test_decline_still_finishes_the_document_review(self):
        first = self.begin()
        last = self.send("/answer", "completed", [DEFAULT], turn_id=first["id"], personal_context="default")
        self.assertEqual(self.counts, [1, 2])
        self.assertEqual(last["response"], "Unit price USD 35.")

    def tearDown(self):
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM commitment_reviews").fetchone()[0], 0)
        self.assertEqual([r["revision"] for r in self.store.list_guidance()], [1, 1, 1])
