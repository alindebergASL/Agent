"""Submit the original waiting turn using the forms actually rendered on Today."""

from html.parser import HTMLParser
from pathlib import Path
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from tests.test_input_web import FREIGHT, QUOTE, REQUEST, FreightModel
from work_agent.storage import Store
from work_agent.web import create_app


class ReplyForms(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.forms = {}
        self.ids = []
        self.current = None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "id" in values:
            self.ids.append(values["id"])
        if tag == "form" and values.get("action", "").endswith("/answer"):
            self.current = values
            self.forms[values["action"]] = values
        if self.current is not None and tag in ("input", "textarea"):
            self.current[values["name"]] = values
        if self.current is not None and tag == "select" and values["name"] == "personal_context":
            self.current.setdefault("pickers", []).append({})
        if self.current is not None and tag == "option":
            self.current["pickers"][-1][values["value"]] = values
        if self.current is not None and tag == "button" and values.get("type") == "submit":
            self.current["submits"] = self.current.get("submits", 0) + 1

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


class TodayReplyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(create_app(root, FreightModel())))
        self.store = Store(root)

    def wait_for(self, url, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            history = self.client.get(url + "/history").json()
            if history["status"] == status:
                return history
            if history["status"] == "failed":
                self.fail(history["error"])
            time.sleep(.025)
        self.fail(f"Expected {status} for {url}")

    def ask(self, name, **fields):
        submitted = self.client.post("/tasks", data={"request": f"{name} {REQUEST}", **fields},
                                     files={"files": ("quote.csv", QUOTE)}, follow_redirects=False)
        self.assertEqual(submitted.status_code, 303)
        url = submitted.headers["location"]
        return url, self.wait_for(url, "waiting")

    def test_each_reply_shows_its_own_scope_before_send(self):
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None,
                                 text="Review shipping costs before signing.", horizon="medium")
        tasks = {scope: self.ask(name, personal_context=scope)[0] for scope, name in (
            ("goal:1:1", "East"), ("without_goals", "Central"), ("none", "West"))}
        today = ReplyForms(self.client.get("/").text)
        for scope, url in tasks.items():
            for page in (today, ReplyForms(self.client.get(url).text)):
                form = page.forms[url + "/answer"]
                self.assertEqual(form["submits"], 1)
                choices, = form["pickers"]
                self.assertIn("goal:1:1", choices)
                selected = [value for value, attrs in choices.items() if "selected" in attrs]
                if scope == "goal:1:1":
                    self.assertEqual(selected, ["default"])
                    self.assertIn("disabled", choices["inherit"])
                else:
                    self.assertEqual(selected, [scope])
                    self.assertNotIn("inherit", choices)

    def test_file_only_reply_reaches_the_older_question_once(self):
        older, before = self.ask("North")
        newer, untouched = self.ask("South")
        page = self.client.get("/").text
        replies = ReplyForms(page)
        self.assertEqual(len(replies.ids), len(set(replies.ids)))
        self.assertEqual(set(replies.forms), {older + "/answer", newer + "/answer"})
        for url, initial in ((older, before), (newer, untouched)):
            form = replies.forms[url + "/answer"]
            self.assertEqual(form["method"], "post")
            self.assertEqual(form["enctype"], "multipart/form-data")
            self.assertEqual(form["turn_id"]["value"], str(initial["turns"][-1]["id"]))
            self.assertNotIn("required", form["request"])
            self.assertIn("multiple", form["files"])
            self.assertIn(form["files"]["aria-describedby"], replies.ids)
            self.assertNotEqual(form["files"]["id"], "files")
        reply = replies.forms[older + "/answer"]
        fields = {"turn_id": reply["turn_id"]["value"], "request": ""}
        bad = self.client.post(reply["action"], data={**fields, "personal_context": "none"},
                               files={"files": ("freight.csv", b"\xff")})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('role="alert"', bad.text)
        retry, = ReplyForms(bad.text).forms[reply["action"]]["pickers"]
        self.assertIn("selected", retry["none"])
        self.assertLess(bad.text.index(">Send answer</button>"), bad.text.index(">Stop</button>"))
        self.assertEqual(self.client.get(older + "/history").json(), before)

        sent = self.client.post(reply["action"], data=fields, files={"files": ("freight.csv", FREIGHT)},
                                follow_redirects=False)
        self.assertEqual(sent.status_code, 303)
        self.assertEqual(sent.headers["location"], older)
        final = self.wait_for(older, "completed")
        self.assertEqual([turn["kind"] for turn in final["turns"]], ["initial", "answer"])
        self.assertEqual(final["turns"][-1]["attached_files"], ["freight.csv"])
        self.assertEqual(self.client.get(older + "/artifacts/cost.md?download=1").content,
                         b"Delivered cost: $1060.00.\n")
        stale = self.client.post(reply["action"], data=fields, files={"files": ("other.csv", FREIGHT)})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(older + "/history").json(), final)
        self.assertEqual(self.client.get(newer + "/history").json(), untouched)
        self.assertEqual(len(self.store.list_tasks()), 2)
        self.assertEqual(set(ReplyForms(self.client.get("/").text).forms), {newer + "/answer"})

    def test_an_older_form_cannot_answer_a_new_question_on_the_same_assignment(self):
        url, first = self.ask("North")
        action = url + "/answer"
        old = ReplyForms(self.client.get("/").text).forms[action]["turn_id"]["value"]
        sent = self.client.post(action, data={"turn_id": old, "request": "Which source do you need?"},
                                follow_redirects=False)
        self.assertEqual(sent.status_code, 303)
        second = self.wait_for(url, "waiting")
        self.assertEqual(len(second["turns"]), len(first["turns"]) + 1)
        new = ReplyForms(self.client.get("/").text).forms[action]["turn_id"]["value"]
        self.assertNotEqual(new, old)
        self.assertEqual(new, str(second["turns"][-1]["id"]))
        stale = self.client.post(action, data={"turn_id": old, "request": "Old <draft>"},
                                 files={"files": ("freight.csv", FREIGHT)})
        self.assertEqual(stale.status_code, 409)
        self.assertNotIn("Old &lt;draft&gt;", stale.text)
        self.assertEqual(self.client.get(url + "/history").json(), second)
